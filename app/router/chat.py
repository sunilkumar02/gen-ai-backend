from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from starlette.responses import StreamingResponse

from app.config.config import OPENAI_MODEL
from app.db.database import SessionLocal
from app.schema.chat import ChatRequest
from app.services.chat import ChatService
from app.services.llm import OpenAIBackend

router = APIRouter(tags=["Chat"])
service = ChatService(SessionLocal, OpenAIBackend)


def get_chat_service() -> ChatService:
    return service


@router.post("/chat", response_class=StreamingResponse, responses={
    200: {"description": "SSE events: queued, start, delta, done, error", "content": {"text/event-stream": {}}}
})
async def chat(
    body: ChatRequest, request: Request,
    userid: Annotated[UUID, Header()],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
):
    await chat_service.validate(userid, body.threadId)
    model_name = body.model or OPENAI_MODEL
    backend = chat_service.model_factory(model_name)
    return StreamingResponse(
        chat_service.events(body, userid, model_name, backend, request.state.request_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
