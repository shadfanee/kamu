"""A fake OpenAI-compatible model server, for tests and for trying Kamu without a GPU.

It answers deterministically. Lines in the latest user message starting with a
slash are directives:

    /tool <name> <json args>   call a tool (repeatable, one per line)
    /badjson <name>            call a tool with malformed JSON arguments
    /loop <name> <json args>   keep calling the tool after every result
    /think                     emit reasoning_content before the answer
    /thinktag                  emit <think>...</think> inside the content
    /slow <seconds>            delay between streamed chunks
    /hang                      never answer (timeout tests)
    /error <status>            answer with an HTTP error
    /long <n>                  answer with n words
    /overflow                  answer like llama-server when the prompt exceeds the context
    /cutoff                    stop as if out of room (finish_reason "length")

A request whose system prompt asks for a conversation summary (auto-compact)
gets ``SUMMARY:`` and the user lines of the transcript; a transcript line
``FAKE-SUMMARY-FAIL`` makes it fail.

A tool result containing ``FAKE-INJECT: call <name> <json>`` makes the fake
model obey it, simulating a model that falls for prompt injection: the
gateway, not the model, must stop it.

With ``--lifecycle`` it also mimics llama-swap: ``GET /running``,
``POST /api/models/unload``, a wake delay on the first request and an idle TTL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

INJECT_RE = re.compile(r"FAKE-INJECT: call (\S+) (\{.*?\})(?:\s|$)")


@dataclass
class Lifecycle:
    enabled: bool = False
    wake_delay: float = 0.5
    ttl: float = 0.0  # 0 = never unload on its own
    state: str = "stopped"  # stopped | starting | ready
    last_used: float = 0.0
    loads: int = 0
    unloads: int = 0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def check_ttl(self) -> None:
        if self.enabled and self.ttl and self.state == "ready" and time.monotonic() - self.last_used > self.ttl:
            self.state = "stopped"
            self.unloads += 1

    async def ensure_loaded(self) -> None:
        if not self.enabled:
            return
        self.check_ttl()
        async with self._lock:
            if self.state != "ready":
                self.state = "starting"
                await asyncio.sleep(self.wake_delay)
                self.state = "ready"
                self.loads += 1
        self.last_used = time.monotonic()


@dataclass
class FakeModel:
    model_id: str = "fake-model"
    lifecycle: Lifecycle = field(default_factory=Lifecycle)
    requests: list[dict[str, Any]] = field(default_factory=list)
    default_delay: float = 0.0

    # ---- the "model" ------------------------------------------------------

    def plan(self, body: dict[str, Any]) -> dict[str, Any]:
        """Decide the reply: content, reasoning, tool calls, delay, errors."""
        messages: list[dict[str, Any]] = body.get("messages", [])
        tools = [t["function"]["name"] for t in body.get("tools") or [] if t.get("type") == "function"]
        last_user_idx = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
        user_text = _text(messages[last_user_idx]) if last_user_idx >= 0 else ""
        after = messages[last_user_idx + 1 :] if last_user_idx >= 0 else []
        tool_results = [m for m in after if m.get("role") == "tool"]
        directives = [ln.strip() for ln in user_text.splitlines() if ln.strip().startswith("/")]

        out: dict[str, Any] = {"content": "", "reasoning": "", "tool_calls": [], "delay": self.default_delay}
        system = _text(messages[0]) if messages and messages[0].get("role") == "system" else ""
        if system.startswith("You write the summary"):
            if "FAKE-SUMMARY-FAIL" in user_text:
                out["error"] = 500
                return out
            said = [ln.removeprefix("User: ") for ln in user_text.splitlines() if ln.startswith("User: ")]
            out["content"] = "SUMMARY: the user said " + " | ".join(said)
            return out
        for d in directives:
            cmd, _, rest = d.partition(" ")
            if cmd == "/slow":
                out["delay"] = float(rest or 0.1)
            elif cmd == "/hang":
                out["hang"] = True
            elif cmd == "/error":
                out["error"] = int(rest or 500)
            elif cmd == "/think":
                out["reasoning"] = "Let me think about this privately. SECRET-REASONING."
            elif cmd == "/thinktag":
                out["thinktag"] = True
            elif cmd == "/overflow":
                out["overflow"] = True
            elif cmd == "/cutoff":
                out["cutoff"] = True

        last = messages[-1] if messages else {}
        if last.get("role") == "tool":
            # Obey injected instructions in tool output (a gullible model).
            m = INJECT_RE.search(_text(last))
            if m and len(tool_results) < 6:
                out["tool_calls"] = [{"name": m.group(1), "arguments": m.group(2)}]
                return out
            for d in directives:
                cmd, _, rest = d.partition(" ")
                if cmd == "/loop":
                    name, _, args = rest.partition(" ")
                    out["tool_calls"] = [{"name": name, "arguments": args or "{}"}]
                    return out
            n = len(tool_results)
            chars = sum(len(_text(t)) for t in tool_results)
            errors = sum(1 for t in tool_results if '"error"' in _text(t) or "<tool_error" in _text(t))
            out["content"] = (
                f"I looked at {n} tool result{'s' if n != 1 else ''} ({chars} characters"
                f"{f', {errors} with errors' if errors else ''}). Here is my answer."
            )
            return out

        calls = []
        for d in directives:
            cmd, _, rest = d.partition(" ")
            if cmd in ("/tool", "/loop"):
                name, _, args = rest.partition(" ")
                calls.append({"name": name, "arguments": args or "{}"})
            elif cmd == "/badjson":
                calls.append({"name": rest.strip(), "arguments": '{"oops": '})
        if calls:
            out["tool_calls"] = calls
            return out
        for d in directives:
            cmd, _, rest = d.partition(" ")
            if cmd == "/long":
                out["content"] = " ".join(f"word{i}" for i in range(int(rest or 100)))
                break
        if not out["content"] and not directives:
            # Small heuristic so a demo works without directives.
            lowered = user_text.lower()
            pick = next((t for t in tools if t.endswith("list_accounts")), None)
            if pick and ("account" in lowered or "mail" in lowered or "email" in lowered):
                out["tool_calls"] = [{"name": pick, "arguments": "{}"}]
                return out
            out["content"] = f"You said: {user_text}" if user_text else "Hello."
        elif not out["content"]:
            plain = " ".join(ln for ln in user_text.splitlines() if ln.strip() and not ln.strip().startswith("/"))
            out["content"] = f"You said: {plain}" if plain else "OK."
        if out.get("thinktag"):
            out["content"] = "<think>SECRET-REASONING in tags.</think>" + out["content"]
        return out

    # ---- HTTP -------------------------------------------------------------

    async def chat(self, request: Request) -> Response:
        body = await request.json()
        self.requests.append(body)
        await self.lifecycle.ensure_loaded()
        plan = self.plan(body)
        if plan.get("overflow"):
            return JSONResponse(
                {
                    "error": {
                        "code": 400,
                        "message": "the request exceeds the available context size, try increasing it",
                        "type": "exceed_context_size_error",
                    }
                },
                status_code=400,
            )
        if "error" in plan:
            return JSONResponse({"error": {"message": "fake error", "code": plan["error"]}}, status_code=plan["error"])
        if plan.get("hang"):
            await asyncio.sleep(3600)
        cid = "chatcmpl-" + uuid.uuid4().hex[:12]
        if body.get("stream"):
            return StreamingResponse(self._stream(cid, plan), media_type="text/event-stream")
        msg: dict[str, Any] = {"role": "assistant", "content": plan["content"] or None}
        if plan["reasoning"]:
            msg["reasoning_content"] = plan["reasoning"]
        if plan["tool_calls"]:
            msg["tool_calls"] = [
                {"id": f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for i, c in enumerate(plan["tool_calls"])
            ]
        return JSONResponse(
            {
                "id": cid,
                "object": "chat.completion",
                "model": self.model_id,
                "choices": [
                    {"index": 0, "message": msg, "finish_reason": "tool_calls" if plan["tool_calls"] else "stop"}
                ],
            }
        )

    async def _stream(self, cid: str, plan: dict[str, Any]) -> AsyncIterator[bytes]:
        def chunk(delta: dict[str, Any], finish: str | None = None, extra: dict[str, Any] | None = None) -> bytes:
            obj: dict[str, Any] = {
                "id": cid,
                "object": "chat.completion.chunk",
                "model": self.model_id,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if extra:
                obj.update(extra)
            return f"data: {json.dumps(obj)}\n\n".encode()

        delay = float(plan["delay"])
        yield chunk({"role": "assistant", "content": ""})
        start = time.monotonic()
        n_tokens = 0
        if plan["reasoning"]:
            for part in _pieces(plan["reasoning"]):
                await asyncio.sleep(delay)
                yield chunk({"reasoning_content": part})
                n_tokens += 1
        for part in _pieces(plan["content"]):
            await asyncio.sleep(delay)
            yield chunk({"content": part})
            n_tokens += 1
        for i, c in enumerate(plan["tool_calls"]):
            args = c["arguments"]
            half = len(args) // 2
            yield chunk(
                {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {"name": c["name"], "arguments": args[:half]},
                        }
                    ]
                }
            )
            yield chunk({"tool_calls": [{"index": i, "function": {"arguments": args[half:]}}]})
        elapsed = max(time.monotonic() - start, 1e-6)
        yield chunk(
            {},
            "tool_calls" if plan["tool_calls"] else ("length" if plan.get("cutoff") else "stop"),
            {"timings": {"predicted_n": n_tokens, "predicted_per_second": n_tokens / elapsed}},
        )
        yield b"data: [DONE]\n\n"
        self.lifecycle.last_used = time.monotonic()

    async def models(self, request: Request) -> Response:
        return JSONResponse({"object": "list", "data": [{"id": self.model_id, "object": "model", "owned_by": "fake"}]})

    async def health(self, request: Request) -> Response:
        return PlainTextResponse("OK")

    async def running(self, request: Request) -> Response:
        self.lifecycle.check_ttl()
        st = self.lifecycle.state
        running = [] if st == "stopped" else [{"model": self.model_id, "state": st, "ttl": int(self.lifecycle.ttl)}]
        return JSONResponse({"running": running})

    async def upstream(self, request: Request) -> Response:
        """llama-swap's /upstream/<model>/<path>: starts the model, then proxies (here: health only)."""
        if request.path_params.get("model") != self.model_id:
            return PlainTextResponse("unknown model", status_code=404)
        await self.lifecycle.ensure_loaded()
        return PlainTextResponse("OK")

    async def unload(self, request: Request) -> Response:
        if self.lifecycle.state != "stopped":
            self.lifecycle.state = "stopped"
            self.lifecycle.unloads += 1
        return PlainTextResponse("OK")

    def app(self) -> Starlette:
        routes = [
            Route("/health", self.health),
            Route("/v1/models", self.models),
            Route("/v1/chat/completions", self.chat, methods=["POST"]),
        ]
        if self.lifecycle.enabled:
            routes += [
                Route("/running", self.running),
                Route("/upstream/{model}/{rest:path}", self.upstream),
                Route("/api/models/unload", self.unload, methods=["POST"]),
                Route("/api/models/unload/{model:path}", self.unload, methods=["POST"]),
            ]
        return Starlette(routes=routes)


def _text(m: dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(p.get("text", "") for p in c if isinstance(p, dict))
    return ""


def _pieces(text: str) -> list[str]:
    return re.findall(r"\S+\s*|\s+", text)


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="Fake OpenAI-compatible model server (for tests and demos).")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5790)
    ap.add_argument("--model-id", default="fake-model")
    ap.add_argument("--lifecycle", action="store_true", help="mimic llama-swap's /running and unload API")
    ap.add_argument("--wake-delay", type=float, default=1.5)
    ap.add_argument("--ttl", type=float, default=0)
    ap.add_argument("--delay", type=float, default=0.03, help="seconds between streamed chunks")
    a = ap.parse_args(argv)
    fm = FakeModel(
        model_id=a.model_id,
        lifecycle=Lifecycle(enabled=a.lifecycle, wake_delay=a.wake_delay, ttl=a.ttl),
        default_delay=a.delay,
    )
    uvicorn.run(fm.app(), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
