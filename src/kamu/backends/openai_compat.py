"""OpenAI-compatible chat completions backend (streaming), plus the llama-swap adapter."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import httpx

from kamu.backends.base import (
    Event,
    Finished,
    ModelError,
    ModelState,
    Reasoning,
    Text,
    ToolCall,
    ToolCallDelta,
    Unsupported,
)
from kamu.backends.think import ThinkFilter
from kamu.config.secrets import Secret

log = logging.getLogger("kamu.backend")

MAX_TOOL_CALLS_PER_TURN = 16
MAX_ARGS_CHARS = 64_000


class OpenAIBackend:
    supports_lifecycle = False

    def __init__(
        self,
        base_url: str,
        model_id: str,
        *,
        api_key: Secret | None = None,
        connect_timeout: float = 10,
        request_params: dict[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_id = model_id
        self.request_params = dict(request_params or {})
        headers = {"Authorization": f"Bearer {api_key.reveal()}"} if api_key else {}
        self.client = httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(connect=connect_timeout, read=None, write=30, pool=30),
            transport=transport,
            trust_env=False,  # never pick up proxies from the environment
        )
        self.last_tokens_per_second: float | None = None

    @property
    def chat_url(self) -> str:
        base = self.base_url
        return f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"

    async def aclose(self) -> None:
        await self.client.aclose()

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[Event]:
        body: dict[str, Any] = {**self.request_params, "model": self.model_id, "messages": messages, "stream": True}
        if tools:
            body["tools"] = tools
        think = ThinkFilter()
        calls: dict[int, ToolCallDelta] = {}
        finish: str | None = None
        tps: float | None = None
        try:
            async with self.client.stream("POST", self.chat_url, json=body) as r:
                if r.status_code != 200:
                    raw = await r.aread()
                    if _context_full(raw):
                        raise ModelError("context_full", "the request is larger than the model's context")
                    raise ModelError("http_error", f"status {r.status_code}")
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        log.warning("model sent a malformed stream chunk")
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if "error" in obj:
                        if _context_full(json.dumps(obj).encode()):
                            raise ModelError("context_full", "the request is larger than the model's context")
                        raise ModelError("model_error", "error in stream")
                    timings = obj.get("timings")
                    if isinstance(timings, dict) and isinstance(timings.get("predicted_per_second"), (int, float)):
                        tps = float(timings["predicted_per_second"])
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or {}
                        rc = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(rc, str) and rc:
                            yield Reasoning(rc)
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            vis, rea = think.feed(content)
                            if rea:
                                yield Reasoning(rea)
                            if vis:
                                yield Text(vis)
                        for tc in delta.get("tool_calls") or []:
                            _accumulate(calls, tc)
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
        except httpx.HTTPError as e:
            raise ModelError("unavailable", type(e).__name__) from None
        vis, rea = think.flush()
        if rea:
            yield Reasoning(rea)
        if vis:
            yield Text(vis)
        if tps is not None:
            self.last_tokens_per_second = tps
        yield Finished(
            tool_calls=[
                ToolCall(id=c.id or f"call_{i}", name=c.name or "", arguments=c.arguments)
                for i, c in sorted(calls.items())
            ],
            finish_reason=finish,
            tokens_per_second=tps,
        )

    async def state(self) -> ModelState:
        try:
            r = await self.client.get(f"{self.base_url.removesuffix('/v1')}/v1/models", timeout=3)
        except httpx.HTTPError:
            return "unknown"
        return "ready" if r.status_code == 200 else "unknown"

    async def load(self) -> None:
        raise Unsupported("this backend can't load models on request")

    async def unload(self) -> None:
        raise Unsupported("this backend can't unload models")


def _accumulate(calls: dict[int, ToolCallDelta], tc: Any) -> None:
    if not isinstance(tc, dict):
        return
    idx = tc.get("index", len(calls))
    if not isinstance(idx, int) or idx < 0 or idx >= MAX_TOOL_CALLS_PER_TURN:
        return
    cur = calls.setdefault(idx, ToolCallDelta(index=idx))
    if isinstance(tc.get("id"), str):
        cur.id = tc["id"]
    fn = tc.get("function") or {}
    if isinstance(fn.get("name"), str) and fn["name"]:
        cur.name = (cur.name or "") + fn["name"] if cur.name and not cur.arguments else fn["name"]
    if isinstance(fn.get("arguments"), str) and len(cur.arguments) < MAX_ARGS_CHARS:
        cur.arguments += fn["arguments"]


class LlamaSwapBackend(OpenAIBackend):
    """OpenAI-compatible, plus llama-swap's lifecycle API for status and unload."""

    supports_lifecycle = True

    @property
    def root(self) -> str:
        return self.base_url.removesuffix("/v1")

    async def state(self) -> ModelState:
        try:
            r = await self.client.get(f"{self.root}/running", timeout=3)
            data = r.json()
        except (httpx.HTTPError, ValueError):
            return "unknown"
        if r.status_code != 200 or not isinstance(data, dict):
            return "unknown"
        for m in data.get("running") or []:
            if isinstance(m, dict) and m.get("model") == self.model_id:
                st = m.get("state")
                if st == "ready":
                    return "ready"
                if st == "starting":
                    return "waking"
                return "asleep"
        return "asleep"

    async def load(self) -> None:
        # A request through /upstream/<model> starts the model if it isn't running.
        try:
            r = await self.client.get(
                f"{self.root}/upstream/{quote(self.model_id, safe='')}/health",
                timeout=httpx.Timeout(10, read=900),
            )
        except httpx.HTTPError as e:
            raise ModelError("unavailable", type(e).__name__) from None
        if r.status_code != 200:
            raise ModelError("http_error", f"status {r.status_code}")

    async def unload(self) -> None:
        try:
            r = await self.client.post(f"{self.root}/api/models/unload/{quote(self.model_id, safe='')}", timeout=60)
        except httpx.HTTPError as e:
            raise ModelError("unavailable", type(e).__name__) from None
        if r.status_code not in (200, 204):
            raise ModelError("http_error", f"status {r.status_code}")


def _context_full(body: bytes) -> bool:
    """llama-server's (and llama-swap's) answer to a prompt that doesn't fit the context."""
    try:
        err = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return b"exceed" in body and b"context" in body
    if not isinstance(err, dict):
        return False
    kind = str(err.get("type") or "")
    message = str(err.get("message") or "").lower()
    return kind == "exceed_context_size_error" or (
        "context" in message and ("exceed" in message or "too long" in message)
    )
