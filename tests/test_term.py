"""kamu-term: the workspace (copy, diff), the runner (limits, cleanup) and the flow through the gateway."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from kamu.config.load import check_policy_against_config, config_warnings
from kamu.config.policy import Policy
from kamu.config.schema import KamuConfig, McpServer
from kamu.fakes.serve import serve
from kamu.files.changes import ChangeSets
from kamu.files.server import build_app as files_app
from kamu.files.share import Share, ShareError
from kamu.helper.core import locked_changes
from kamu.protocol.canonical import action_hash
from kamu.term.runner import Output, RunLimits, Runner
from kamu.term.server import build_app as term_app
from kamu.term.workspace import ALL, WorkLimits, Workspace
from kamu.tools.mcp_adapter import McpProvider

HOSTS = ("localhost", "127.0.0.1:*")


@pytest.fixture
def share(tmp_path: Path) -> Path:
    r = tmp_path / "share"
    (r / "proj" / "src").mkdir(parents=True)
    (r / "proj" / "src" / "app.py").write_text("VALUE = 1\n")
    (r / "proj" / "README.md").write_text("# Proj\n")
    (r / "proj" / "run.sh").write_text("#!/bin/sh\necho ran\n")
    os.chmod(r / "proj" / "run.sh", 0o755)
    (r / "proj" / ".git").mkdir()
    (r / "proj" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (r / "proj" / "old.txt").write_text("old\n")
    (r / ".kamu-trash").mkdir()
    (r / ".kamu-trash" / "x").write_text("trash\n")
    (tmp_path / "secret.txt").write_text("SECRET\n")
    (r / "proj" / "link").symlink_to(tmp_path / "secret.txt")
    return r


@pytest.fixture
def ws(share: Path, tmp_path: Path) -> Workspace:
    return Workspace(str(share), str(tmp_path / "work"), WorkLimits(max_changes=5, write_max_bytes=10_000))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ---- workspace ------------------------------------------------------------------------------


def test_project_names(ws: Workspace) -> None:
    assert ws.project("proj") == ("proj",)
    assert ws.project(".") == ()
    for bad, msg in [("proj/src", "top-level"), ("nope", "does not exist"), ("../x", "'..'"), (".kamu-trash", "own")]:
        with pytest.raises(ShareError, match=msg):
            ws.project(bad)


def test_copy(ws: Workspace, share: Path) -> None:
    root = ws.ensure(("proj",))
    assert (root / "src" / "app.py").read_text() == "VALUE = 1\n"
    assert os.stat(root / "run.sh").st_mode & 0o100  # scripts stay runnable in the sandbox
    assert (root / ".git" / "HEAD").exists()
    assert (root / "link").is_symlink()  # copied as a link, never followed
    files = (ws.manifest(("proj",)) or {})["files"]
    assert files["src/app.py"] == _sha(share / "proj" / "src" / "app.py")
    assert "link" not in files
    whole = ws.ensure(())
    assert whole.name == ALL and not (whole / ".kamu-trash").exists()


def test_copy_size_limit(share: Path, tmp_path: Path) -> None:
    (share / "proj" / "big.bin").write_bytes(b"x" * 2_000_000)
    small = Workspace(str(share), str(tmp_path / "w2"), WorkLimits(max_copy_bytes=1_000_000))
    with pytest.raises(ShareError, match="larger than"):
        small.ensure(("proj",))
    assert not (tmp_path / "w2" / "projects" / "proj").exists()


def test_diff(ws: Workspace, share: Path) -> None:
    root = ws.ensure(("proj",))
    (root / "src" / "app.py").write_text("VALUE = 2\n")
    (root / "new.md").write_text("new\n")
    (root / "old.txt").unlink()
    (root / ".git" / "HEAD").write_text("changed\n")  # inside .git: never brought back
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("x\n")
    (root / ".vscode").mkdir()
    (root / ".vscode" / "tasks.json").write_text("{}\n")
    (root / "bin.dat").write_bytes(b"\x00\x01")
    (root / "out").symlink_to("/etc/hostname")
    d = ws.diff(("proj",))
    ops = {(c["op"], c["path"]) for c in d["changes"]}
    assert ops == {("replace", "proj/src/app.py"), ("create", "proj/new.md"), ("delete", "proj/old.txt")}
    replace = next(c for c in d["changes"] if c["op"] == "replace")
    assert replace["base_sha256"] == _sha(share / "proj" / "src" / "app.py") and replace["content"] == "VALUE = 2\n"
    skipped = "\n".join(d["skipped"])
    assert ".vscode/tasks.json: in a protected place" in skipped
    assert "bin.dat: not text" in skipped and "out: links are not brought back" in skipped
    assert ".git" not in skipped and "node_modules" not in skipped
    assert {c["path"] for c in ws.diff(("proj",), ["src"])["changes"]} == {"proj/src/app.py"}
    status = ws.status(("proj",))
    assert "changed: proj/src/app.py" in status and "new: proj/new.md" in status


def test_diff_limits(ws: Workspace) -> None:
    root = ws.ensure(("proj",))
    for i in range(8):
        (root / f"f{i}.txt").write_text(f"{i}\n")
    (root / "huge.txt").write_text("x" * 20_000)
    d = ws.diff(("proj",))
    assert len(d["changes"]) == 5 and d["more"] == 3
    assert any("huge.txt: larger than" in s for s in d["skipped"])


def test_reset(ws: Workspace) -> None:
    root = ws.ensure(("proj",))
    (root / "junk").mkdir()
    (root / "junk" / "f").write_text("x")
    os.chmod(root / "junk", 0o500)  # a command took away write permission
    out = ws.reset(("proj",))
    assert out.startswith("Fresh copy of proj:")
    assert not (root / "junk").exists() and ws.diff(("proj",))["changes"] == []


# ---- runner ---------------------------------------------------------------------------------


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(RunLimits(timeout=10, timeout_max=20, output_max_chars=2000), home=str(tmp_path / "home"))


def _alive(marker: str) -> bool:
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if marker in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace"):
                return True
        except OSError:
            continue
    return False


async def test_run_basics(runner: Runner, tmp_path: Path) -> None:
    r = await runner.run("echo hello; echo oops >&2; exit 3", tmp_path)
    assert r.exit_code == 3 and r.killed is None
    assert "hello" in r.output and "oops" in r.output
    env = await runner.run("echo $HOME; cat; echo done", tmp_path)  # no input: cat ends at once
    assert str(tmp_path / "home") in env.output and "done" in env.output


async def test_run_time_limit(runner: Runner, tmp_path: Path) -> None:
    r = await runner.run("sleep 30", tmp_path, timeout=1)
    assert r.killed == "time limit of 1s" and r.seconds < 8


async def test_nothing_keeps_running(runner: Runner, tmp_path: Path) -> None:
    r = await runner.run("sleep 31337 & echo started", tmp_path)
    assert "started" in r.output and r.seconds < 8
    await asyncio.sleep(0.2)
    assert not _alive("31337")


async def test_cancel_kills_the_command(runner: Runner, tmp_path: Path) -> None:
    task = asyncio.create_task(runner.run("sleep 31338", tmp_path))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not _alive("31338")


async def test_one_command_at_a_time(runner: Runner, tmp_path: Path) -> None:
    first = asyncio.create_task(runner.run("sleep 1", tmp_path))
    await asyncio.sleep(0.2)
    with pytest.raises(RuntimeError, match="still running"):
        await runner.run("echo hi", tmp_path)
    await first


async def test_output_is_capped_and_cleaned(runner: Runner, tmp_path: Path) -> None:
    r = await runner.run(r"printf '\033[31mred\033[0m\n'; seq 1 5000", tmp_path)
    assert "red" in r.output and "\x1b" not in r.output
    assert r.output.startswith("red\n1\n") and r.output.rstrip().endswith("5000")
    assert "bytes of output left out" in r.output and len(r.output) < 2200


def test_output_keeps_head_and_tail() -> None:
    o = Output(10)
    for i in range(100):
        o.add(f"{i:03d}".encode())
    text = o.text()
    assert text.startswith("00000") and text.endswith("8099") and "left out" in text


# ---- over MCP -------------------------------------------------------------------------------


async def test_term_over_mcp(ws: Workspace, runner: Runner, share: Path) -> None:
    async with serve(term_app(ws, runner, HOSTS)) as url:
        p = McpProvider(McpServer(name="term", url=url + "/mcp", call_timeout=30))
        assert {s.name for s in await p.list_tools()} == {"run", "status", "reset", "propose_changes"}
        r = await p.call("run", {"command": "./run.sh && echo 2 > src/new.txt", "project": "proj"}, 30)
        assert r.ok and "ran" in r.text and "[exit 0" in r.text
        assert not (share / "proj" / "src" / "new.txt").exists()  # only the workspace changed
        sub = await p.call("run", {"command": "pwd", "project": "proj", "cwd": "src"}, 30)
        assert sub.ok and sub.text.split("\n")[2].endswith("/proj/src")
        bad = await p.call("run", {"command": "pwd", "project": "proj", "cwd": "link"}, 30)
        assert not bad.ok
        d = json.loads((await p.call("propose_changes", {"project": "proj"}, 30)).text)
        assert [c["path"] for c in d["changes"]] == ["proj/src/new.txt"]
        assert (await p.call("reset", {"project": "proj"}, 30)).text.startswith("Fresh copy of proj:")
        assert "No changes to bring back" in (await p.call("status", {"project": "proj"}, 30)).text


# ---- through the gateway --------------------------------------------------------------------


async def _send(c: Any, text: str, decision: str | None, message: str) -> list[dict[str, Any]]:
    await c.send(
        {"type": "user_message", "conversation_id": "c1", "message_id": message, "device_id": "t", "text": text}
    )
    out: list[dict[str, Any]] = []
    async with asyncio.timeout(30):
        while True:
            msg = await c.recv()
            assert msg is not None
            out.append(msg)
            if msg["type"] == "approval_request" and msg["tier"] == "act" and decision:
                await c.send(
                    {
                        "type": "local_approval",
                        "approval_id": msg["approval_id"],
                        "decision": decision,
                        "action_hash": action_hash(msg["action"]),
                    }
                )
            if msg.get("message_id") == message and msg["type"] in ("message_done", "error"):
                return out


def _last_tool(h: Any) -> str:
    return str([m for m in h.fm.requests[-1]["messages"] if m["role"] == "tool"][-1]["content"])


TERM_POLICY: dict[str, Any] = {
    "term.run": {"tier": "act"},
    "term.status": {"tier": "read"},
    "term.propose_changes": {"tier": "read"},
    "files.read": {"tier": "read"},
    "files.apply_changes": {"tier": "act"},
}


async def test_gateway_terminal_flow(ws: Workspace, runner: Runner, share: Path, tmp_path: Path) -> None:
    from .harness import POLICY, harness

    fs = Share(str(share))
    policy = {"version": 1, "tools": {**POLICY["tools"], **TERM_POLICY}}
    async with serve(files_app(fs, HOSTS, ChangeSets(fs))) as furl, serve(term_app(ws, runner, HOSTS)) as turl:
        providers = {
            "files": McpProvider(McpServer(name="files", url=furl + "/mcp")),
            "term": McpProvider(McpServer(name="term", url=turl + "/mcp", call_timeout=30)),
        }
        async with harness(
            tmp_path / "gw",
            policy=policy,
            providers_extra=providers,
            approval_wait=10,
            cli={"enabled": True, "approvals": True},
        ) as h:
            c = await h.connect()
            run = {"command": "sed -i 's/1/2/' src/app.py && echo hi > notes.md", "project": "proj"}
            ev = await _send(c, f"/tool term__run {json.dumps(run)}", "approve", "m1")
            (req,) = [e for e in ev if e["type"] == "approval_request"]
            assert req["summary"] == f"Run in the sandbox (proj): {run['command']}"
            assert "[exit 0" in _last_tool(h)
            assert (share / "proj" / "src" / "app.py").read_text() == "VALUE = 1\n"  # the share is untouched
            assert h.gw.state.is_tainted("c1")  # command output is untrusted

            # Denied command: it doesn't run.
            await _send(c, f"/tool term__run {json.dumps({'command': 'rm -rf src', 'project': 'proj'})}", "deny", "m2")
            assert (ws.root_of(("proj",)) / "src" / "app.py").exists()

            # The changes come back as one change set, with the diff, for approval.
            ev = await _send(c, '/tool term__propose_changes {"project": "proj"}', "approve", "m3")
            (req,) = [e for e in ev if e["type"] == "approval_request"]
            assert req["action"]["tool"] == "files.apply_changes"
            assert "-VALUE = 1" in req["summary"] and "+VALUE = 2" in req["summary"]
            assert "create proj/notes.md" in req["summary"]
            assert (share / "proj" / "src" / "app.py").read_text() == "VALUE = 2\n"
            assert (share / "proj" / "notes.md").read_text() == "hi\n"
            # The model never got the files' contents from propose_changes.
            assert "VALUE = 2" not in json.dumps([m for m in h.fm.requests[-1]["messages"] if m["role"] == "tool"][:-1])


async def test_gateway_refuses_stale_changes(ws: Workspace, runner: Runner, share: Path, tmp_path: Path) -> None:
    from .harness import POLICY, harness

    fs = Share(str(share))
    policy = {"version": 1, "tools": {**POLICY["tools"], **TERM_POLICY}}
    async with serve(files_app(fs, HOSTS, ChangeSets(fs))) as furl, serve(term_app(ws, runner, HOSTS)) as turl:
        providers = {
            "files": McpProvider(McpServer(name="files", url=furl + "/mcp")),
            "term": McpProvider(McpServer(name="term", url=turl + "/mcp", call_timeout=30)),
        }
        async with harness(tmp_path / "gw", policy=policy, providers_extra=providers) as h:
            c = await h.connect()
            root = ws.ensure(("proj",))
            (root / "src" / "app.py").write_text("VALUE = 3\n")
            (share / "proj" / "src" / "app.py").write_text("VALUE = 9\n")  # the user changed it meanwhile
            ev = await _send(c, '/tool term__propose_changes {"project": "proj"}', None, "m1")
            assert not [e for e in ev if e["type"] == "approval_request"]
            assert "changed in the shared folder since it was copied" in _last_tool(h)
            assert (share / "proj" / "src" / "app.py").read_text() == "VALUE = 9\n"


async def test_gateway_forces_act_for_commands(ws: Workspace, runner: Runner, tmp_path: Path) -> None:
    from .harness import POLICY, ask, harness

    policy = {"version": 1, "tools": {**POLICY["tools"], "term.run": {"tier": "read"}}}
    async with serve(term_app(ws, runner, HOSTS)) as turl:
        providers = {"term": McpProvider(McpServer(name="term", url=turl + "/mcp", call_timeout=30))}
        async with harness(tmp_path / "gw", policy=policy, providers_extra=providers) as h:
            c = await h.connect()
            await ask(c, '/tool term__run {"command": "touch made", "project": "proj"}')
            assert "must be Act tier" in _last_tool(h)
            assert ws.manifest(("proj",)) is None


# ---- config and policy ----------------------------------------------------------------------


def test_config_needs_files_and_own_user() -> None:
    with pytest.raises(ValueError, match="enable \\[files\\]"):
        KamuConfig.model_validate({"term": {"enabled": True}})
    with pytest.raises(ValueError, match=r"term\.user must be its own"):
        KamuConfig.model_validate({"files": {"enabled": True}, "term": {"enabled": True, "user": "files"}})
    with pytest.raises(ValueError, match="command_timeout must not be larger"):
        KamuConfig.model_validate({"term": {"command_timeout": 900, "command_timeout_max": 600}})
    cfg = KamuConfig.model_validate({"files": {"enabled": True}, "term": {"enabled": True}})
    m = cfg.term_mcp
    assert m is not None and m.call_timeout == 630 and m.untrusted
    assert "kamu-term.service" in cfg.all_units
    assert any("request_timeout" in w for w in config_warnings(cfg))


def test_policy_rules_for_the_terminal() -> None:
    def problems(write: bool, tools: dict[str, Any]) -> list[str]:
        cfg = KamuConfig.model_validate({"files": {"enabled": True, "write": write}, "term": {"enabled": True}})
        return check_policy_against_config(cfg, Policy.model_validate({"version": 1, "tools": tools}))

    assert problems(True, TERM_POLICY) == []
    assert any("must be act" in p for p in problems(True, {**TERM_POLICY, "term.run": {"tier": "read"}}))
    assert any("read tier" in p for p in problems(True, {**TERM_POLICY, "term.status": {"tier": "act"}}))
    no_write = problems(False, {"term.propose_changes": {"tier": "read"}})
    assert any("needs files.write" in p for p in no_write)


def test_helper_locks_the_sandbox() -> None:
    base = {"files": {"enabled": True}, "term": {"enabled": True}}
    cur = KamuConfig.model_validate(base)
    for change in ({"term": {"enabled": True, "shell": "/bin/sh"}}, {"term": {"enabled": True, "cpu_quota": "800%"}}):
        new = KamuConfig.model_validate({**base, **change})
        assert any(x.startswith("term.") for x in locked_changes(cur, new)), change
    more_mem = KamuConfig.model_validate({**base, "units": {"term": {"memory_max": "16G"}}})
    assert "units.term can't be changed here (use the installer)" in locked_changes(cur, more_mem)
    longer = KamuConfig.model_validate({**base, "term": {"enabled": True, "command_timeout": 60}})
    assert locked_changes(cur, longer) == []
