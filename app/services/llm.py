from dataclasses import dataclass, field
import os
from typing import Any
import asyncio

from fastapi import HTTPException


@dataclass
class Chunk:
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


class OpenAIBackend:
    def __init__(self, model_name: str):
        key = os.getenv("OPENAI_API_KEY")
        if not key:
            raise HTTPException(status_code=503, detail="Chat service is not configured. Set OPENAI_API_KEY and restart the backend.")
        # Import lazily: application startup and mocked tests need no model client.
        from langchain_openai import ChatOpenAI

        self.client = ChatOpenAI(
            model=model_name, api_key=key, timeout=120, max_retries=0,
            stream_usage=True,
        )

    async def title(self, content: str) -> str:
        response = await self.client.ainvoke([
            ("system", "Generate a plain-text conversation title from the user's first message. Return only the title, at most 80 characters, without quotation marks."),
            ("human", content),
        ])
        return response.content if isinstance(response.content, str) else ""

    async def stream(self, messages):
        async for item in self.client.astream(messages):
            content = item.content
            if not isinstance(content, str):
                content = "".join(
                    block.get("text", "") for block in content
                    if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
                )
            metadata = {}
            if item.usage_metadata:
                metadata["usage"] = item.usage_metadata
            if item.response_metadata.get("finish_reason"):
                metadata["finish_reason"] = item.response_metadata["finish_reason"]
            yield Chunk(content, metadata)

    async def aclose(self):
        await self.client.root_async_client.close()
        await asyncio.to_thread(self.client.root_client.close)
