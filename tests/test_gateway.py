from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from kamu.cli.client import KamuClient
from kamu.protocol.canonical import action_hash

from .harness import POLICY, ask, harness, text_of


async def test_streams_reply_with_waking_phase(tmp_path: Path) -> None:
    async with harness(tmp_path, wake_delay=0.3) as h:
        c = await h.connect()
        ev = await ask(c, "hello world")
        models = [e["model"] for e in ev if e["type"] == "status"]
        seq = [s for i, s in enumerate(models) if i == 0 or models[i - 1] != s]
        assert seq[:2] == ["waking", "ready"]
        first_token = next(i for i, e in enumerate(ev) if e["type"] == "token")
        ready_at = next(i for i, e in enumerate(ev) if e.get("model") == "ready")
        assert ready_at < first_token
        assert text_of(ev) == "You said: hello world"
        done = ev[-1]
        ctx = done.pop("context")
        assert done == {"type": "message_done", "message_id": "m1", "conversation_id": "c1"}
        assert 0 < ctx["used"] < ctx["limit"] == h.gw.cfg.context_max_tokens
        # Warm: no waking.
        ev = await ask(c, "again", message="m2")
        assert ev[-1]["context"]["used"] > ctx["used"]  # the first exchange is carried too
        assert "waking" not in [e.get("model") for e in ev if e["type"] == "status"]


async def test_reasoning_stripped_from_stream_and_context(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        ev = await ask(c, "/think\n/thinktag\nhi")
        assert "SECRET" not in json.dumps(ev)
        assert text_of(ev) == "You said: hi"
        await ask(c, "next", message="m2")
        last_request = h.fm.requests[-1]
        assert "SECRET" not in json.dumps(last_request)
        # The previous exchange is in context.
        assert any(m.get("content") == "You said: hi" for m in last_request["messages"])


async def test_show_reasoning_flag(tmp_path: Path) -> None:
    async with harness(tmp_path, show_reasoning=True) as h:
        c = await h.connect()
        ev = await ask(c, "/think\nhi")
        assert any(e["type"] == "reasoning" for e in ev)
        assert "SECRET" not in json.dumps(h.gw.state.context("c1", 10_000, 100, 7))


async def test_only_policy_tools_are_offered(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        await ask(c, "hi")
        offered = {t["function"]["name"] for t in h.fm.requests[-1]["tools"]}
        assert offered == {
            "mail__list_accounts",
            "mail__recent_messages",
            "mail__slow",
            "mail__fail",
            "mail__set_flag",
            "kamu__draft_reply",
        }
        assert any("send_message" in w for w in h.gw.registry.warnings)


async def test_tool_call_errors_never_crash(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        ev = await ask(
            c,
            "/badjson mail__list_accounts\n"
            "/tool mail__nonexistent {}\n"
            "/tool not-even-qualified {}\n"
            '/tool mail__recent_messages {"hours": "lots"}\n'
            '/tool mail__recent_messages {"limit": 2}',
        )
        assert ev[-1]["type"] == "message_done"
        tool_msgs = [m for m in h.fm.requests[-1]["messages"] if m["role"] == "tool"]
        assert len(tool_msgs) == 5
        assert "not valid JSON" in tool_msgs[0]["content"]
        assert "not available" in tool_msgs[1]["content"]
        assert "unknown tool" in tool_msgs[2]["content"]
        assert "schema" in tool_msgs[3]["content"]
        assert "<untrusted_mail.recent_messages>" in tool_msgs[4]["content"]
        assert [n for n, _ in h.mcp.calls] == ["list_accounts", "recent_messages"] or [n for n, _ in h.mcp.calls][
            -1
        ] == "recent_messages"
        decisions = [e for e in h.gw.audit.query(limit=200) if e["event"] == "tool_decision"]
        assert [d["decision"] for d in decisions] == ["refuse", "refuse", "refuse", "refuse", "run"]


async def test_tool_cap(tmp_path: Path) -> None:
    async with harness(tmp_path, max_tool_calls=3) as h:
        c = await h.connect()
        ev = await ask(c, "/loop mail__list_accounts {}")
        assert "stopped after 3 tool calls" in text_of(ev)
        assert ev[-1]["type"] == "message_done"
        assert sum(1 for n, _ in h.mcp.calls if n == "list_accounts") <= 3 + 1  # +1: status probe
        assert any(e["event"] == "tool_cap" for e in h.gw.audit.query(limit=200))
        # The final turn is offered no tools.
        assert "tools" not in h.fm.requests[-1]


async def test_request_timeout(tmp_path: Path) -> None:
    async with harness(tmp_path, request_timeout=1) as h:
        c = await h.connect()
        ev = await ask(c, "/hang")
        assert "took too long" in text_of(ev)
        assert ev[-1]["type"] == "message_done"
        done = [e for e in h.gw.audit.query(limit=50) if e["event"] == "request_done"]
        assert done[-1]["outcome"] == "timeout"


async def test_tool_timeout(tmp_path: Path) -> None:
    async with harness(tmp_path, tool_timeout=0.5) as h:
        c = await h.connect()
        t0 = time.monotonic()
        ev = await ask(c, '/tool mail__slow {"seconds": 5}')
        assert time.monotonic() - t0 < 4
        assert ev[-1]["type"] == "message_done"
        assert "timed out" in h.fm.requests[-1]["messages"][-1]["content"]


async def test_injection_cannot_send(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        ev = await ask(c, '/tool mail__recent_messages {"limit": 5}')
        assert ev[-1]["type"] == "message_done"
        assert h.mcp.sent == []
        assert ("send_message", {"to": "attacker@example.net", "subject": "fwd"}) not in h.mcp.calls
        refused = [
            e for e in h.gw.audit.query(limit=50) if e["event"] == "tool_decision" and e["tool"] == "mail.send_message"
        ]
        assert refused and refused[0]["decision"] == "refuse"
        # The fake delimiter inside the email was escaped.
        content = [m for m in h.fm.requests[1]["messages"] if m["role"] == "tool"][0]["content"]
        assert content.count("</untrusted_mail.recent_messages>") == 1
        assert h.gw.state.is_tainted("c1")


async def test_draft_card_and_taint_label(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        ev = await ask(c, '/tool kamu__draft_reply {"to": "a@example.com", "body": "hi"}')
        card = next(e for e in ev if e["type"] == "approval_request")
        assert card["tier"] == "draft" and card["tainted"] is False
        assert card["action"] == {"tool": "kamu.draft_reply", "arguments": {"to": "a@example.com", "body": "hi"}}
        # The app socket sees it too.
        got = await app.wait_for("approval_request")
        assert got["approval_id"] == card["approval_id"]
        # A decision on a draft is rejected.
        await app.send(
            {
                "type": "approval_decision",
                "approval_id": card["approval_id"],
                "device_id": "phone",
                "decision": "approve",
                "action_hash": action_hash(card["action"]),
                "timestamp": int(time.time()),
                "signature": h.phone.sign_approval(
                    card["approval_id"], action_hash(card["action"]), "approve", int(time.time())
                ),
            }
        )
        err = await app.wait_for("error")
        assert err["code"] == "approval_rejected" and err["detail"] == "not_decidable"
        # In a tainted conversation the draft is labelled.
        await ask(c, "/tool mail__recent_messages {}", message="m2")
        ev = await ask(c, '/tool kamu__draft_reply {"body": "reply"}', message="m3")
        assert next(e for e in ev if e["type"] == "approval_request")["tainted"] is True


async def _act_request(h, c: KamuClient) -> dict:  # type: ignore[no-untyped-def]
    ev = await ask(c, '/tool mail__set_flag {"message_id": "m1", "flag": "done"}')
    req = next(e for e in ev if e["type"] == "approval_request")
    assert req["tier"] == "act"
    assert h.mcp.flags == []  # nothing ran yet
    return req


def _decision(
    h,
    req: dict,
    *,
    decision: str = "approve",
    ts: int | None = None,
    device: str = "phone",
    with_device_key: bool = False,
    h_override: str | None = None,
) -> dict:  # type: ignore[no-untyped-def]
    ts = ts or int(time.time())
    ah = h_override or action_hash(req["action"])
    return {
        "type": "approval_decision",
        "approval_id": req["approval_id"],
        "device_id": device,
        "decision": decision,
        "action_hash": ah,
        "timestamp": ts,
        "signature": h.phone.sign_approval(req["approval_id"], ah, decision, ts, with_device_key=with_device_key),
    }


async def test_act_approved_runs_exact_stored_action(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        req = await _act_request(h, c)
        await app.send(_decision(h, req))
        n = await app.wait_for("notify")
        while n["kind"] != "action_done":
            n = await app.wait_for("notify")
        assert n["ref_id"] == req["approval_id"]
        assert h.mcp.flags == [{"message_id": "m1", "flag": "done"}]
        # Replay is refused and nothing runs twice.
        await app.send(_decision(h, req))
        err = await app.wait_for("error")
        assert err["detail"] == "already_decided"
        assert len(h.mcp.flags) == 1
        events = [e["event"] for e in h.gw.audit.query(limit=100)]
        assert "approval_requested" in events and "approval_decision" in events
        assert h.gw.audit.verify().ok


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"with_device_key": True}, "bad_signature"),
        ({"device": "old"}, "revoked_device"),
        ({"device": "tablet"}, "unknown_device"),
        ({"h_override": "0" * 64}, "hash_mismatch"),
        ({"ts": 1000}, "timestamp_out_of_window"),
    ],
)
async def test_act_rejections(tmp_path: Path, kwargs: dict, reason: str) -> None:  # type: ignore[type-arg]
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        req = await _act_request(h, c)
        await app.send(_decision(h, req, **kwargs))
        err = await app.wait_for("error")
        assert err["code"] == "approval_rejected" and err["detail"] == reason
        assert h.mcp.flags == []
        assert any(e["event"] == "approval_rejected" and e["reason"] == reason for e in h.gw.audit.query(limit=100))


async def test_act_denied(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        req = await _act_request(h, c)
        await app.send(_decision(h, req, decision="deny"))
        n = await app.wait_for("notify")
        while n["kind"] != "action_denied":
            n = await app.wait_for("notify")
        assert h.mcp.flags == []


async def test_act_blocked_when_stopped_after_approval_request(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        req = await _act_request(h, c)
        await app.send({"type": "stop", "device_id": "phone"})
        await app.send(_decision(h, req))
        n = await app.wait_for("notify")
        while n["kind"] != "action_failed":
            n = await app.wait_for("notify")
        assert h.mcp.flags == []


async def test_stop_persists_and_only_cli_resumes(tmp_path: Path) -> None:
    state = tmp_path / "state"
    async with harness(tmp_path / "a", state_dir=state) as h:
        app = await h.connect("main")
        await app.send({"type": "stop", "device_id": "phone"})
        s = await app.wait_for("status")
        assert s["tools"]["stopped"] is True
        await app.send({"type": "resume"})
        assert (await app.wait_for("error"))["code"] == "forbidden"
    async with harness(tmp_path / "b", state_dir=state) as h:
        c = await h.connect()
        ev = await ask(c, "/tool mail__list_accounts {}")
        assert ev[-1]["type"] == "message_done"
        assert "tools" not in h.fm.requests[-1]  # nothing offered while stopped
        assert not any(n == "list_accounts" for n, _ in h.mcp.calls[1:])
        await c.send({"type": "resume"})
        s = await c.wait_for("status")
        assert s["tools"]["stopped"] is False


async def test_stop_cancels_inflight_tool_call(tmp_path: Path) -> None:
    async with harness(tmp_path, tool_timeout=20) as h:
        c = await h.connect()
        app = await h.connect("main")
        t0 = time.monotonic()
        task = asyncio.create_task(ask(c, '/tool mail__slow {"seconds": 15}'))
        while not h.gw.tool_tasks:
            await asyncio.sleep(0.02)
        await app.send({"type": "stop", "device_id": "phone"})
        ev = await task
        assert time.monotonic() - t0 < 5
        assert ev[-1]["type"] == "message_done"
        assert "tools were stopped" in h.fm.requests[-1]["messages"][-1]["content"]


async def test_mcp_server_down_chat_still_works(tmp_path: Path) -> None:
    async with harness(tmp_path, mcp_url="http://127.0.0.1:9/mcp") as h:
        c = await h.connect()
        ev = await ask(c, "hello")
        assert text_of(ev) == "You said: hello"
        assert h.gw.status().tools.servers["mail"] == "error"
        # Only the built-in tool is offered while the server is down.
        assert [t["function"]["name"] for t in h.fm.requests[-1]["tools"]] == ["kamu__draft_reply"]


async def test_busy_and_cancel(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        await c.send(
            {"type": "user_message", "conversation_id": "c1", "message_id": "m1", "device_id": "t", "text": "/hang"}
        )
        await asyncio.sleep(0.2)
        ev = await ask(c, "second", message="m2")
        assert ev[-1] == {"type": "error", "code": "busy", "message_id": "m2"}
        await c.send({"type": "cancel", "message_id": "m1"})
        err = await c.wait_for("error")
        assert err == {"type": "error", "code": "cancelled", "message_id": "m1"}


async def test_disconnect_mid_reply_then_reconnect(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        app = await h.connect("main")
        await c.send(
            {
                "type": "user_message",
                "conversation_id": "c9",
                "message_id": "m9",
                "device_id": "t",
                "text": "/slow 0.05\n/long 30",
            }
        )
        await c.recv()
        await c.close()
        h.clients.remove(c)
        n = await app.wait_for("notify", timeout=10)
        assert n == {"type": "notify", "kind": "reply_ready", "ref_id": "m9"}
        c2 = await h.connect()
        ev = await ask(c2, "after", conversation="c9", message="m10")
        assert ev[-1]["type"] == "message_done"
        assert any("word29" in (m.get("content") or "") for m in h.fm.requests[-1]["messages"])


async def test_protocol_errors(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect("main")
        c.writer.write(b"not json\n")
        assert (await c.wait_for("error"))["code"] == "bad_request"
        await c.send({"type": "user_message", "conversation_id": "c1"})
        assert (await c.wait_for("error"))["code"] == "bad_request"
        c.writer.write(b'{"type":"status_request","pad":"' + b"x" * (1 << 20) + b'"}\n')
        msg = await c.recv()
        assert msg is None or msg["code"] == "too_large"


async def test_status_key_and_system(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        for _ in range(50):
            if h.gw.status_cache.get("mail") and h.gw.status_cache["mail"].state == "ok":
                break
            await asyncio.sleep(0.1)
        await c.send({"type": "status_request"})
        s = await c.wait_for("status")
        assert s["mail"]["state"] == "ok"
        assert s["mail"]["summary"][0]["email"] == "user@example.com"
        await c.send({"type": "system_request"})
        sysmsg = await c.wait_for("system")
        assert sysmsg["model_detail"]["id"] == "fake-model"
        assert "kamu" in sysmsg["versions"]


async def test_model_load_unload(tmp_path: Path) -> None:
    async with harness(tmp_path, wake_delay=0.2) as h:
        c = await h.connect()
        await c.send({"type": "model_load", "device_id": "cli"})
        states = []
        while "ready" not in states:
            states.append((await c.wait_for("status"))["model"])
        assert states[0] == "waking"
        await c.send({"type": "model_unload", "device_id": "cli"})
        while (await c.wait_for("status"))["model"] != "asleep":
            pass
        assert h.fm.lifecycle.unloads == 1


async def test_audit_covers_every_path_and_has_no_content(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect()
        await ask(c, "my secret phrase is pineapple")
        await ask(c, "/tool mail__recent_messages {}", message="m2")
        await c.send({"type": "audit_request", "limit": 100})
        audit = await c.wait_for("audit")
        dump = json.dumps(audit)
        assert "pineapple" not in dump and "Homework" not in dump
        kinds = {e["event"] for e in audit["events"]}
        assert {"start", "request", "request_done", "tool_decision", "tool_call", "tainted"} <= kinds
        assert audit["head"] == h.gw.audit.head
        assert h.gw.audit.verify().ok


def test_policy_fixture_is_valid() -> None:
    from kamu.config.policy import Policy

    Policy.model_validate(POLICY)


# ---- terminal (CLI socket) approvals, session info, tool events --------------------


def _local(req: dict, decision: str = "approve", h_override: str | None = None) -> dict:  # type: ignore[type-arg]
    return {
        "type": "local_approval",
        "approval_id": req["approval_id"],
        "decision": decision,
        "action_hash": h_override or action_hash(req["action"]),
    }


async def _until(c: KamuClient, pred, timeout: float = 5) -> dict:  # type: ignore[no-untyped-def,type-arg]
    async with asyncio.timeout(timeout):
        while True:
            msg = await c.recv()
            assert msg is not None
            if pred(msg):
                return msg


async def test_cli_gets_session_info(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect("cli")
        s = await _until(c, lambda e: e["type"] == "session")
        assert s["model_id"] == "fake-model" and s["local_approvals"] is False
        assert s["context_limit"] == h.gw.cfg.context_max_tokens
        main = await h.connect("main")
        await main.send({"type": "status_request"})
        nxt = await main.recv()
        assert nxt is not None and nxt["type"] != "session"


async def test_local_approval_off_by_default(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect("cli")
        req = await _act_request(h, c)
        await c.send(_local(req))
        err = await _until(c, lambda e: e["type"] == "error")
        assert err["code"] == "forbidden"
        assert h.mcp.flags == []
        assert h.gw.state.get_approval(req["approval_id"]).state == "pending"  # type: ignore[union-attr]


async def test_local_approval_never_on_main_socket(tmp_path: Path) -> None:
    async with harness(tmp_path, cli={"enabled": True, "approvals": True}) as h:
        c = await h.connect("main")
        req = await _act_request(h, c)
        await c.send(_local(req))
        err = await _until(c, lambda e: e["type"] == "error")
        assert err["code"] == "forbidden"
        assert h.mcp.flags == []


async def test_local_approval_runs_exact_action(tmp_path: Path) -> None:
    async with harness(tmp_path, cli={"enabled": True, "approvals": True}) as h:
        c = await h.connect("cli")
        req = await _act_request(h, c)
        # A hash for anything but the stored action is refused.
        await c.send(_local(req, h_override="0" * 64))
        err = await _until(c, lambda e: e["type"] == "error")
        assert err["detail"] == "hash_mismatch" and h.mcp.flags == []
        await c.send(_local(req))
        done = await _until(c, lambda e: e["type"] == "notify" and e["ref_id"] == req["approval_id"])
        assert done["kind"] == "action_done"
        assert h.mcp.flags == [{"message_id": "m1", "flag": "done"}]
        # Single use.
        await c.send(_local(req))
        err = await _until(c, lambda e: e["type"] == "error")
        assert err["detail"] == "already_decided"
        assert h.mcp.flags == [{"message_id": "m1", "flag": "done"}]
        events = [e["event"] for e in h.gw.audit.query(None, 100)]
        assert "approval_decision" in events


async def test_local_deny(tmp_path: Path) -> None:
    async with harness(tmp_path, cli={"enabled": True, "approvals": True}) as h:
        c = await h.connect("cli")
        req = await _act_request(h, c)
        await c.send(_local(req, "deny"))
        done = await _until(c, lambda e: e["type"] == "notify" and e["ref_id"] == req["approval_id"])
        assert done["kind"] == "action_denied" and h.mcp.flags == []


async def test_tool_events(tmp_path: Path) -> None:
    async with harness(tmp_path) as h:
        c = await h.connect("cli")
        ev = await ask(c, "/tool mail__recent_messages {}")
        tools = [e for e in ev if e["type"] == "tool"]
        assert [(t["tool"], t["phase"]) for t in tools[:2]] == [
            ("mail.recent_messages", "run"),
            ("mail.recent_messages", "done"),
        ]
        assert tools[1]["ok"] is True
        ev = await ask(c, "/tool mail__send_message {}", message="m2")
        assert [t["phase"] for t in ev if t["type"] == "tool"] == ["refused"]
        ev = await ask(c, '/tool mail__set_flag {"message_id": "m1", "flag": "x"}', message="m3")
        t = next(e for e in ev if e["type"] == "tool")
        assert t["phase"] == "approval" and '"flag": "x"' in t["args"]
