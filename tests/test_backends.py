from __future__ import annotations

import json

import httpx
import pytest

from kamu.backends.base import Finished, ModelError, Reasoning, Text
from kamu.backends.openai_compat import LlamaSwapBackend, OpenAIBackend
from kamu.backends.think import ThinkFilter


def run_filter(chunks: list[str]) -> tuple[str, str]:
    f = ThinkFilter()
    v = r = ""
    for c in chunks:
        a, b = f.feed(c)
        v += a
        r += b
    a, b = f.flush()
    return v + a, r + b


@pytest.mark.parametrize(
    ("chunks", "visible", "reasoning"),
    [
        (["<think>abc</think>Hello"], "Hello", "abc"),
        (["<thi", "nk>ab", "c</th", "ink>Hel", "lo"], "Hello", "abc"),
        (["Hi <", "b> there"], "Hi <b> there", ""),
        (["x</think>y"], "xy", ""),
        (["a<think>never closed"], "a", "never closed"),
        (["<", "/thinkx"], "</thinkx", ""),
        (["one <think>t1</think> two <think>t2</think> three"], "one  two  three", "t1t2"),
    ],
)
def test_think_filter(chunks: list[str], visible: str, reasoning: str) -> None:
    assert run_filter(chunks) == (visible, reasoning)


def sse(*objs: object) -> bytes:
    return b"".join(b"data: " + json.dumps(o).encode() + b"\n\n" for o in objs) + b"data: [DONE]\n\n"


def chunk(delta: dict[str, object], finish: str | None = None) -> dict[str, object]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


async def collect(body: bytes, status: int = 200) -> list[object]:
    def handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        assert sent["stream"] is True and sent["model"] == "m"
        return httpx.Response(status, content=body)

    b = OpenAIBackend("http://x", "m", transport=httpx.MockTransport(handler))
    try:
        return [e async for e in b.chat([{"role": "user", "content": "hi"}], [])]
    finally:
        await b.aclose()


async def test_stream_text_reasoning_and_tool_calls() -> None:
    body = sse(
        chunk({"role": "assistant", "content": ""}),
        chunk({"reasoning_content": "hmm"}),
        chunk({"content": "Hi"}),
        chunk(
            {
                "tool_calls": [
                    {"index": 0, "id": "a", "type": "function", "function": {"name": "s__t", "arguments": '{"x"'}}
                ]
            }
        ),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": ": 1}"}}]}),
        chunk({"tool_calls": [{"index": 1, "id": "b", "function": {"name": "s__u", "arguments": "{}"}}]}),
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "timings": {"predicted_per_second": 42.5},
        },
    )
    ev = await collect(body)
    assert ev[0] == Reasoning("hmm") and ev[1] == Text("Hi")
    fin = ev[-1]
    assert isinstance(fin, Finished)
    assert [(c.id, c.name, c.arguments) for c in fin.tool_calls] == [("a", "s__t", '{"x": 1}'), ("b", "s__u", "{}")]
    assert fin.tokens_per_second == 42.5


async def test_malformed_chunks_are_skipped() -> None:
    body = b"data: {not json\n\n" + b"data: [1,2]\n\n" + sse(chunk({"content": "ok"}))
    ev = await collect(body)
    assert Text("ok") in ev


async def test_http_error() -> None:
    with pytest.raises(ModelError):
        await collect(b"nope", status=500)


async def test_unreachable() -> None:
    b = OpenAIBackend("http://127.0.0.1:9", "m")
    with pytest.raises(ModelError):
        _ = [e async for e in b.chat([], [])]
    assert await b.state() == "unknown"
    await b.aclose()


@pytest.mark.parametrize(
    ("running", "state"),
    [
        ({"running": []}, "asleep"),
        ({"running": [{"model": "m", "state": "starting"}]}, "waking"),
        ({"running": [{"model": "m", "state": "ready"}]}, "ready"),
        ({"running": [{"model": "m", "state": "stopping"}]}, "asleep"),
        ({"running": [{"model": "other", "state": "ready"}]}, "asleep"),
        ({"weird": True}, "asleep"),
    ],
)
async def test_llamaswap_state(running: dict[str, object], state: str) -> None:
    b = LlamaSwapBackend("http://x", "m", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=running)))
    assert await b.state() == state
    await b.aclose()


def test_chat_url() -> None:
    assert OpenAIBackend("http://h:1/v1", "m").chat_url == "http://h:1/v1/chat/completions"
    assert OpenAIBackend("http://h:1", "m").chat_url == "http://h:1/v1/chat/completions"
