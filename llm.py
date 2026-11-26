"""Gemini writes the agent's replies, streamed, so the first words are spoken while the rest is
still being written. Reasoning is kept minimal: on a phone line, speed matters more than depth."""

from __future__ import annotations

import logging
from typing import AsyncIterator

from google import genai
from google.genai import types

from config import Config

log = logging.getLogger("llm")


def user(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part(text=text)])


def model(text: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=text)])


class LLM:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        # No SDK retries: when a request fails (429, 503) or stalls, the bridge asks the fallback
        # model at once instead of waiting on the same overloaded one.
        self.client = genai.Client(api_key=cfg.gemini_api_key, http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1)))
        self.thinking = (types.ThinkingConfig(thinking_level=cfg.llm_thinking)
                         if cfg.llm_thinking in ("minimal", "low", "medium", "high") else None)

    async def warm(self) -> None:
        """Open the HTTPS connection during the greeting, so the first reply does not pay for it."""
        await self.client.aio.models.get(model=self.cfg.llm_model)

    async def reply(self, contents: list[types.Content], system: str,
                    model_name: str | None = None) -> AsyncIterator[str]:
        config = types.GenerateContentConfig(system_instruction=system,
                                             max_output_tokens=self.cfg.max_reply_tokens,
                                             thinking_config=self.thinking)
        stream = await self.client.aio.models.generate_content_stream(
            model=model_name or self.cfg.llm_model, contents=contents, config=config)
        async for chunk in stream:
            if chunk.text:
                yield chunk.text
