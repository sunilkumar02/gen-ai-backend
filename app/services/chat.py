import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any
from uuid import UUID, uuid4

import anyio
from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.config.prompt.system_prompt import SYSTEM_PROMPT
from app.models import Message, Thread
from app.router.errors import log_event
from app.services.threads import create_thread, owned_thread, require_user


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def fallback_title(content: str) -> str:
    return " ".join(content.split())[:80]


@dataclass
class QueueEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    references: int = 0


class ThreadQueue:
    """FIFO within the single application worker. Entries expire when unused."""

    def __init__(self):
        self.entries: dict[UUID, QueueEntry] = {}

    @asynccontextmanager
    async def hold(self, thread_id: UUID, queued):
        entry = self.entries.setdefault(thread_id, QueueEntry())
        entry.references += 1
        acquired = False
        try:
            if entry.lock.locked():
                await queued()
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            entry.references -= 1
            if not entry.references:
                self.entries.pop(thread_id, None)


@dataclass
class Turn:
    user_id: UUID
    model: str
    thread_id: UUID | None = None
    user_message_id: UUID | None = None
    assistant_message_id: UUID | None = None
    title: str = ""
    content: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    started: bool = False
    finalized: bool = False


@dataclass
class GenerationFailure:
    error: Exception


class ChatService:
    def __init__(self, sessions, model_factory, *, heartbeat_seconds=15, title_timeout=10, checkpoint_seconds=1):
        self.sessions = sessions
        self.model_factory = model_factory
        self.queue = ThreadQueue()
        self.heartbeat_seconds = heartbeat_seconds
        self.title_timeout = title_timeout
        self.checkpoint_seconds = checkpoint_seconds

    async def validate(self, user_id: UUID, thread_id: UUID | None):
        async with self.sessions() as db:
            await require_user(db, user_id)
            if thread_id is not None:
                await owned_thread(db, thread_id, user_id)

    async def begin_turn(self, turn: Turn, body, *, initial_status="streaming", on_new_thread=None):
        async with self.sessions() as db:
            await require_user(db, turn.user_id)
            if turn.thread_id is None:
                thread = await create_thread(db, turn.user_id, turn.title)
                if on_new_thread is not None:
                    await on_new_thread(thread.id)
            else:
                thread = await owned_thread(db, turn.thread_id, turn.user_id)
            history = list(await db.scalars(select(Message).where(
                Message.thread_id == thread.id,
                or_(Message.role == "user", Message.status == "complete"),
            ).order_by(Message.position)))
            position = (await db.scalar(select(func.max(Message.position)).where(Message.thread_id == thread.id)) or 0) + 1
            user_id, assistant_id = uuid4(), uuid4()
            db.add_all([
                Message(id=user_id, thread_id=thread.id, position=position, role="user",
                        content=body.content, model=turn.model, message_metadata=body.metadata, status="complete"),
                Message(id=assistant_id, thread_id=thread.id, position=position + 1, role="assistant",
                        content=turn.content, model=turn.model, message_metadata=dict(turn.metadata), status=initial_status),
            ])
            thread.updated_at = datetime.now(timezone.utc)
            def committed():
                turn.thread_id, turn.title = thread.id, thread.title or ""
                turn.user_message_id, turn.assistant_message_id = user_id, assistant_id
                turn.started = True

            # Resolve an in-flight commit before disconnect cleanup decides
            # whether it needs to create a fallback thread.
            commit = asyncio.create_task(db.commit())
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    await commit
                    committed()
                raise
            committed()
            return [("human" if item.role == "user" else "ai", item.content) for item in history]

    async def persist(self, turn: Turn, status: str):
        # Capture immutable snapshots before yielding to the database.
        content, metadata = turn.content, dict(turn.metadata)
        async with self.sessions() as db:
            message = await db.get(Message, turn.assistant_message_id)
            if message is None:
                raise HTTPException(status_code=404, detail="Thread not found")
            message.content, message.message_metadata, message.status = content, metadata, status
            now = datetime.now(timezone.utc)
            message.updated_at = now
            thread = await db.get(Thread, turn.thread_id)
            if thread is None:
                raise HTTPException(status_code=404, detail="Thread not found")
            thread.updated_at = now
            await db.commit()

    async def _produce(self, backend, prompt, turn: Turn, chunks: asyncio.Queue):
        try:
            async for chunk in backend.stream(prompt):
                turn.content += chunk.text
                turn.metadata.update(chunk.metadata)
                await chunks.put(chunk.text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await chunks.put(GenerationFailure(exc))
        else:
            await chunks.put(None)

    async def _title(self, backend, content, request_id):
        try:
            title = await asyncio.wait_for(backend.title(content), self.title_timeout)
            return " ".join(title.split())[:80] or fallback_title(content)
        except Exception as exc:
            log_event(logging.WARNING, "chat_title_fallback", request_id=request_id, exception_type=type(exc).__name__)
            return fallback_title(content)

    async def _run(self, body, turn, backend, request_id, output):
        tasks = []
        interrupted = False

        async def queued():
            await output.put(sse("queued", {"requestId": request_id, "threadId": str(turn.thread_id)}))

        async with AsyncExitStack() as stack:
            try:
                if turn.thread_id is not None:
                    await stack.enter_async_context(self.queue.hold(turn.thread_id, queued))
                await self.validate(turn.user_id, turn.thread_id)
                chunks = asyncio.Queue(maxsize=32)
                system = ("system", SYSTEM_PROMPT + "\nFormat your response as Markdown. Preserve code blocks and readable formatting.")
                if turn.thread_id is None:
                    # Both tasks are scheduled before awaiting either result.
                    turn.started = True
                    producer = asyncio.create_task(self._produce(backend, [system, ("human", body.content)], turn, chunks))
                    title_task = asyncio.create_task(self._title(backend, body.content, request_id))
                    tasks.extend([producer, title_task])
                    turn.title = await title_task
                    # Lock the new thread before its transaction is visible.
                    await self.begin_turn(
                        turn, body,
                        on_new_thread=lambda thread_id: stack.enter_async_context(self.queue.hold(thread_id, queued)),
                    )
                else:
                    history = await self.begin_turn(turn, body)
                    turn.started = True
                    producer = asyncio.create_task(self._produce(backend, [system, *history, ("human", body.content)], turn, chunks))
                    tasks.append(producer)
                await output.put(sse("start", {
                    "requestId": request_id, "threadId": str(turn.thread_id), "title": turn.title,
                    "userMessageId": str(turn.user_message_id), "assistantMessageId": str(turn.assistant_message_id),
                }))
                checkpoint = time.monotonic()
                while True:
                    chunk = await chunks.get()
                    if isinstance(chunk, GenerationFailure):
                        raise chunk.error
                    if chunk is None:
                        break
                    if chunk:
                        await output.put(sse("delta", {"messageId": str(turn.assistant_message_id), "content": chunk}))
                    if time.monotonic() - checkpoint >= self.checkpoint_seconds:
                        await self.persist(turn, "streaming")
                        checkpoint = time.monotonic()
                await self.persist(turn, "complete")
                turn.finalized = True
                await output.put(sse("done", {
                    "threadId": str(turn.thread_id), "messageId": str(turn.assistant_message_id), "metadata": turn.metadata,
                }))
                log_event(logging.INFO, "chat_complete", request_id=request_id, thread_id=str(turn.thread_id))
            except asyncio.CancelledError:
                interrupted = True
                raise
            finally:
                # Runs before releasing the thread lock, including on disconnect.
                with anyio.move_on_after(10, shield=True) as cleanup:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    if turn.started and not turn.finalized:
                        status = "interrupted" if interrupted else "failed"
                        turn.metadata["status"] = status
                        try:
                            if turn.assistant_message_id is None:
                                turn.title = turn.title or fallback_title(body.content)
                                await self.begin_turn(turn, body, initial_status=status)
                            else:
                                await self.persist(turn, status)
                            log_event(logging.WARNING, "chat_" + status, request_id=request_id, thread_id=str(turn.thread_id))
                        except Exception as exc:
                            log_event(logging.ERROR, "chat_cleanup_error", request_id=request_id, exception_type=type(exc).__name__)
                if cleanup.cancel_called:
                    log_event(logging.ERROR, "chat_cleanup_timeout", request_id=request_id)

    async def events(self, body, user_id, model_name, backend, request_id):
        output = asyncio.Queue(maxsize=32)
        turn = Turn(user_id=user_id, model=model_name, thread_id=body.threadId, metadata={"model": model_name})

        async def worker():
            try:
                await self._run(body, turn, backend, request_id, output)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = "MODEL_CONTEXT_LIMIT" if getattr(exc, "code", None) == "context_length_exceeded" else "CHAT_ERROR"
                log_event(logging.ERROR, "chat_error", request_id=request_id, code=code, exception_type=type(exc).__name__)
                await output.put(sse("error", {
                    "code": code,
                    "message": "Conversation exceeds the model context limit" if code == "MODEL_CONTEXT_LIMIT" else "Chat generation failed",
                    "requestId": request_id,
                    "threadId": str(turn.thread_id) if turn.thread_id else None,
                    "messageId": str(turn.assistant_message_id) if turn.assistant_message_id else None,
                }))
            await output.put(None)

        task = asyncio.create_task(worker())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(output.get(), self.heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if event is None:
                    break
                yield event
        finally:
            with anyio.move_on_after(12, shield=True):
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            close = getattr(backend, "aclose", None)
            if close is not None:
                with anyio.move_on_after(5, shield=True):
                    try:
                        await close()
                    except Exception as exc:
                        log_event(logging.WARNING, "chat_client_close_error", request_id=request_id, exception_type=type(exc).__name__)
