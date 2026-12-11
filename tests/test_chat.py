import asyncio
import json
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

for key, value in {"DB_USER": "test", "DB_PASSWORD": "test", "DB_HOST": "localhost", "DB_PORT": "5432", "DB_NAME": "test"}.items():
    os.environ.setdefault(key, value)

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.database import get_db
from app.models import Message, Thread, User
from app.router.chat import get_chat_service, router as chat_router
from app.router.errors import ERROR_RESPONSES, configure_api
from app.router.thread import router as thread_router
from app.schema.chat import ChatRequest
from app.services.chat import ChatService
from app.services.llm import Chunk


def parse_events(text):
    events = []
    for frame in text.split("\n\n"):
        if not frame or frame.startswith(":"):
            continue
        lines = frame.splitlines()
        name = next(line[7:] for line in lines if line.startswith("event: "))
        data = json.loads(next(line[6:] for line in lines if line.startswith("data: ")))
        events.append((name, data))
    return events


class FakeBackend:
    def __init__(self):
        self.title_started = asyncio.Event()
        self.stream_started = asyncio.Event()
        self.first_chunk = asyncio.Event()
        self.finished = False
        self.title_gate = None
        self.stream_gate = None
        self.title_error = False
        self.stream_error = None
        self.title_calls = 0
        self.prompts = []
        self.chunks = ["# Answer\n", "\n```python\n", "print('hello')\n", "```\n"]

    async def title(self, content):
        self.title_calls += 1
        self.title_started.set()
        # A sequential title-then-answer implementation would deadlock here.
        await self.stream_started.wait()
        if self.title_gate:
            await self.title_gate.wait()
        if self.title_error:
            raise RuntimeError("private title provider error")
        return "Test conversation"

    async def stream(self, messages):
        self.prompts.append(list(messages))
        self.stream_started.set()
        for index, text in enumerate(self.chunks):
            yield Chunk(text)
            if index == 0:
                self.first_chunk.set()
                if self.stream_gate:
                    await self.stream_gate.wait()
                if self.stream_error:
                    raise self.stream_error
            await asyncio.sleep(0)
        self.finished = True
        yield Chunk("", {"finish_reason": "stop", "usage": {"input_tokens": 4, "output_tokens": 8, "total_tokens": 12}})


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")

        @event.listens_for(self.engine.sync_engine, "connect")
        def foreign_keys(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.sessions() as db:
            user, other = User(email="chat@example.com"), User(email="other@example.com")
            db.add_all([user, other])
            await db.commit()
            self.user_id, self.other_id = user.id, other.id
        self.backend = FakeBackend()
        self.models = []

        def factory(name):
            self.models.append(name)
            return self.backend

        self.service = ChatService(self.sessions, factory, heartbeat_seconds=.02)
        app = FastAPI(responses=ERROR_RESPONSES)
        self.app = app
        configure_api(app)
        app.include_router(chat_router)
        app.include_router(thread_router)
        app.dependency_overrides[get_chat_service] = lambda: self.service

        async def database():
            async with self.sessions() as db:
                yield db

        app.dependency_overrides[get_db] = database
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def post(self, payload, **kwargs):
        return await self.client.post("/chat", json=payload, headers={"userid": str(self.user_id)}, **kwargs)

    async def records(self, thread_id):
        async with self.sessions() as db:
            return list(await db.scalars(select(Message).where(Message.thread_id == UUID(str(thread_id))).order_by(Message.position)))

    async def existing_thread(self):
        async with self.sessions() as db:
            thread = Thread(user_id=self.user_id, title="Existing")
            db.add(thread)
            await db.commit()
            return thread.id

    async def test_first_chat_parallel_generation_markdown_and_metadata(self):
        metadata = {"source": "web", "nested": [False, 0, None]}
        response = await asyncio.wait_for(self.post({"content": "Explain Python", "madel": "test-model", "metadata": metadata}), 2)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(response.headers["X-Accel-Buffering"], "no")
        events = parse_events(response.text)
        self.assertEqual(events[0][0], "start")
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[0][1]["requestId"], response.headers["X-Request-ID"])
        text = "".join(data["content"] for name, data in events if name == "delta")
        self.assertEqual(text, "".join(self.backend.chunks))
        thread_id = events[0][1]["threadId"]
        messages = await self.records(thread_id)
        self.assertEqual([message.position for message in messages], [1, 2])
        self.assertEqual([message.role for message in messages], ["user", "assistant"])
        self.assertEqual(messages[0].message_metadata, metadata)
        self.assertEqual(messages[1].content, text)
        self.assertEqual(messages[1].status, "complete")
        self.assertEqual(messages[1].message_metadata["usage"]["total_tokens"], 12)
        self.assertEqual(self.models, ["test-model"])
        self.assertEqual(self.backend.title_calls, 1)
        self.assertEqual([item[0] for item in self.backend.prompts[0]], ["system", "human"])

    async def test_next_turn_uses_saved_history_once_and_message_pagination(self):
        first = parse_events((await self.post({"content": "First prompt", "metadata": False})).text)
        thread_id = first[0][1]["threadId"]
        second = await self.post({"threadId": thread_id, "content": "Second prompt"})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.backend.title_calls, 1)
        prompt = self.backend.prompts[-1]
        self.assertEqual([role for role, _ in prompt], ["system", "human", "ai", "human"])
        self.assertEqual(prompt[1][1], "First prompt")
        self.assertEqual(prompt[2][1], "".join(self.backend.chunks))
        self.assertEqual(prompt[-1][1], "Second prompt")
        response = await self.client.get(f"/thread/{thread_id}/messages?offset=1&limit=2", headers={"userid": str(self.user_id)})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["position"] for item in response.json()], [2, 3])
        self.assertIn("metadata", response.json()[0])
        self.assertNotIn("message_metadata", response.json()[0])
        self.assertIs((await self.records(thread_id))[0].message_metadata, False)

    async def test_title_failure_and_timeout_fallback(self):
        for mode in ("failure", "timeout"):
            backend = FakeBackend()
            backend.title_error = mode == "failure"
            if mode == "timeout":
                backend.title_gate = asyncio.Event()
            self.backend = backend
            self.service.title_timeout = .01
            content = "  A prompt\nwith whitespace " + "x" * 90
            response = await self.post({"content": content})
            events = parse_events(response.text)
            self.assertEqual(events[0][1]["title"], " ".join(content.split())[:80])
            self.assertEqual(events[-1][0], "done")

    async def test_incremental_delivery_before_generation_finishes(self):
        self.backend.stream_gate = asyncio.Event()
        body = ChatRequest(content="Stream incrementally")
        iterator = self.service.events(body, self.user_id, "test", self.backend, str(uuid4()))
        try:
            self.assertEqual(parse_events(await anext(iterator))[0][0], "start")
            self.assertEqual(parse_events(await anext(iterator))[0][0], "delta")
            self.assertFalse(self.backend.finished)
            self.backend.stream_gate.set()
            rest = [event async for event in iterator]
            self.assertEqual(parse_events("".join(rest))[-1][0], "done")
        finally:
            await iterator.aclose()

    async def test_requests_queue_and_see_previous_completed_response(self):
        thread_id = await self.existing_thread()
        first_backend, second_backend = FakeBackend(), FakeBackend()
        first_backend.stream_gate = asyncio.Event()
        first = self.service.events(ChatRequest(threadId=thread_id, content="One"), self.user_id, "test", first_backend, str(uuid4()))
        second = self.service.events(ChatRequest(threadId=thread_id, content="Two"), self.user_id, "test", second_backend, str(uuid4()))
        try:
            await anext(first)  # start
            await anext(first)  # first delta
            self.assertEqual(parse_events(await anext(second))[0][0], "queued")
            self.assertFalse(second_backend.stream_started.is_set())
            first_backend.stream_gate.set()
            await self.collect(first)
            await self.collect(second)
            self.assertEqual([role for role, _ in second_backend.prompts[0]], ["system", "human", "ai", "human"])
            messages = await self.records(thread_id)
            self.assertEqual([item.content for item in messages if item.role == "user"], ["One", "Two"])
            self.assertEqual(self.service.queue.entries, {})
        finally:
            await first.aclose()
            await second.aclose()

    async def collect(self, iterator):
        return [event async for event in iterator]

    async def test_disconnect_before_title_persists_fallback_and_partial(self):
        self.backend.title_gate = asyncio.Event()
        self.backend.stream_gate = asyncio.Event()
        iterator = self.service.events(ChatRequest(content="Disconnected first prompt"), self.user_id, "test", self.backend, str(uuid4()))
        self.assertEqual(await anext(iterator), ": ping\n\n")
        await self.backend.first_chunk.wait()
        await iterator.aclose()
        async with self.sessions() as db:
            thread = await db.scalar(select(Thread))
            self.assertEqual(thread.title, "Disconnected first prompt")
        messages = await self.records(thread.id)
        self.assertEqual(messages[0].content, "Disconnected first prompt")
        self.assertEqual(messages[1].status, "interrupted")
        self.assertEqual(messages[1].content, self.backend.chunks[0])

    async def test_failed_partial_is_saved_but_excluded_from_next_history(self):
        self.backend.stream_error = RuntimeError("private model detail")
        with self.assertLogs("app.api", level="INFO") as captured:
            response = await self.post({"content": "Failing prompt"})
        self.assertNotIn("private model detail", "\n".join(captured.output))
        self.assertNotIn("Failing prompt", "\n".join(captured.output))
        self.assertNotIn("private model detail", response.text)
        events = parse_events(response.text)
        self.assertEqual(events[-1][0], "error")
        thread_id = events[0][1]["threadId"]
        self.assertEqual(events[-1][1]["threadId"], thread_id)
        messages = await self.records(thread_id)
        self.assertEqual(messages[1].status, "failed")
        self.assertEqual(messages[1].content, self.backend.chunks[0])
        self.backend.stream_error = None
        await self.post({"threadId": thread_id, "content": "Continue"})
        self.assertEqual([role for role, _ in self.backend.prompts[-1]], ["system", "human", "human"])

    async def test_queued_disconnect_does_not_save_a_turn(self):
        thread_id = await self.existing_thread()
        backend = FakeBackend()
        backend.stream_gate = asyncio.Event()
        first = self.service.events(ChatRequest(threadId=thread_id, content="Active"), self.user_id, "test", backend, str(uuid4()))
        waiting = self.service.events(ChatRequest(threadId=thread_id, content="Cancelled"), self.user_id, "test", FakeBackend(), str(uuid4()))
        try:
            await anext(first)
            await anext(first)
            self.assertEqual(parse_events(await anext(waiting))[0][0], "queued")
            await waiting.aclose()
            backend.stream_gate.set()
            await self.collect(first)
            self.assertEqual(len(await self.records(thread_id)), 2)
            self.assertEqual(self.service.queue.entries, {})
        finally:
            await first.aclose()
            await waiting.aclose()

    async def test_validation_and_ownership_before_calling_model(self):
        thread_id = await self.existing_thread()
        for payload in ({"content": " "}, {"content": "x", "model": "a", "madel": "b"}, {"content": "x", "threadId": "bad"}):
            self.assertEqual((await self.post(payload)).status_code, 422)
        self.assertEqual((await self.client.post("/chat", json={"content": "Hi"})).status_code, 422)
        response = await self.client.post("/chat", content='{"content":"Hi","metadata":{"number":NaN}}', headers={
            "userid": str(self.user_id), "Content-Type": "application/json",
        })
        self.assertEqual(response.status_code, 422)
        response = await self.client.post("/chat", json={"threadId": str(thread_id), "content": "Hi"}, headers={"userid": str(self.other_id)})
        self.assertEqual(response.status_code, 404)
        self.assertEqual((await self.client.get(f"/thread/{thread_id}/messages", headers={"userid": str(self.other_id)})).status_code, 404)
        self.assertEqual((await self.client.get(f"/thread/{thread_id}/messages?limit=101", headers={"userid": str(self.user_id)})).status_code, 422)
        self.assertEqual(self.models, [])

    async def test_messages_cascade_when_thread_or_user_is_deleted(self):
        first = parse_events((await self.post({"content": "Cascade"})).text)[0][1]
        async with self.sessions() as db:
            await db.delete(await db.get(Thread, UUID(first["threadId"])))
            await db.commit()
        self.assertEqual(await self.records(first["threadId"]), [])
        second = parse_events((await self.post({"content": "Cascade again"})).text)[0][1]
        async with self.sessions() as db:
            await db.delete(await db.get(User, self.user_id))
            await db.commit()
        self.assertEqual(await self.records(second["threadId"]), [])

    async def test_real_asgi_disconnect_saves_partial_and_releases_queue(self):
        self.backend.stream_gate = asyncio.Event()
        disconnected = asyncio.Event()
        sent = []
        delivered = False
        payload = json.dumps({"content": "Disconnect via ASGI"}).encode()

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and b"event: delta" in message.get("body", b""):
                disconnected.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/chat",
            "raw_path": b"/chat", "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"application/json"), (b"userid", str(self.user_id).encode())],
            "server": ("test", 80), "client": ("test", 1234),
        }
        await asyncio.wait_for(self.app(scope, receive, send), 2)
        frames = "".join(message.get("body", b"").decode() for message in sent if message["type"] == "http.response.body")
        first = parse_events(frames)[0][1]
        messages = await self.records(first["threadId"])
        self.assertEqual(messages[1].status, "interrupted")
        self.assertEqual(messages[1].content, self.backend.chunks[0])
        self.assertEqual(self.service.queue.entries, {})

    async def test_missing_key_is_503_before_stream_and_cors_allows_userid(self):
        from app.services.llm import OpenAIBackend
        self.service.model_factory = OpenAIBackend
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            response = await self.post({"content": "Hi"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "SERVICE_UNAVAILABLE")
        response = await self.client.options("/chat", headers={
            "Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,userid",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("userid", response.headers["Access-Control-Allow-Headers"])

    async def test_context_limit_error_is_sanitized_and_keeps_failed_turn(self):
        error = RuntimeError("private context error")
        error.code = "context_length_exceeded"
        self.backend.stream_error = error
        response = await self.post({"content": "Oversized history"})
        events = parse_events(response.text)
        self.assertEqual(events[-1][1]["code"], "MODEL_CONTEXT_LIMIT")
        self.assertNotIn("private context error", response.text)
        self.assertEqual((await self.records(events[0][1]["threadId"]))[1].status, "failed")

    async def test_disconnect_during_commit_does_not_duplicate_first_thread(self):
        committed, release = asyncio.Event(), asyncio.Event()

        class SlowCommitSession(AsyncSession):
            async def commit(self):
                await super().commit()
                committed.set()
                await release.wait()

        self.service.sessions = async_sessionmaker(self.engine, class_=SlowCommitSession, expire_on_commit=False)
        iterator = self.service.events(ChatRequest(content="Disconnect while saving"), self.user_id, "test", self.backend, str(uuid4()))
        self.assertEqual(await anext(iterator), ": ping\n\n")
        await committed.wait()
        close = asyncio.create_task(iterator.aclose())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(close, 2)
        async with self.sessions() as db:
            threads = list(await db.scalars(select(Thread)))
        self.assertEqual(len(threads), 1)
        messages = await self.records(threads[0].id)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1].status, "interrupted")
