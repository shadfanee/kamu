"""Change sets in the shared folder: checks, all-or-nothing apply, the trash, and approval through the gateway."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from kamu.cli import render
from kamu.config.load import check_policy_against_config
from kamu.config.policy import Policy
from kamu.config.schema import KamuConfig, McpServer
from kamu.fakes.serve import serve
from kamu.files.changes import TRASH, ChangeSets, WriteLimits
from kamu.files.rules import runs_code, write_refusal
from kamu.files.server import build_app
from kamu.files.share import Share, ShareError
from kamu.protocol.canonical import action_hash
from kamu.tools.mcp_adapter import McpProvider

HOSTS = ("localhost", "127.0.0.1:*")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "share"
    (r / "proj" / ".git" / "hooks").mkdir(parents=True)
    (r / "proj" / "app.py").write_text("def main():\n    return 1\n\n\nprint(main())\n")
    (r / "proj" / "notes.md").write_text("todo\ntodo\n")
    (r / "run.sh").write_text("#!/bin/sh\necho hi\n")
    os.chmod(r / "run.sh", 0o775)
    (r / "bin.dat").write_bytes(b"\x00\x01")
    (tmp_path / "outside").mkdir()
    (r / "out").symlink_to(tmp_path / "outside")
    return r


@pytest.fixture
def sets(root: Path) -> ChangeSets:
    return ChangeSets(Share(str(root)), WriteLimits(write_max_bytes=10_000, max_changes=5))


def _trash(root: Path) -> list[Path]:
    t = root / TRASH
    return sorted(t.iterdir()) if t.exists() else []


# ---- rules ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "parts",
    [
        ("proj", ".git", "hooks", "pre-commit"),
        ("proj", ".git"),
        (".envrc",),
        ("proj", ".envrc"),
        (".vscode", "tasks.json"),
        ("a", ".idea", "workspace.xml"),
        ("app.desktop",),
        (".kamu-trash", "x"),
    ],
)
def test_no_write_places(parts: tuple[str, ...]) -> None:
    assert write_refusal(parts)


def test_runnable_files() -> None:
    for parts in [("Makefile",), ("x", "build.sh"), (".github", "workflows", "ci.yml"), ("package.json",)]:
        assert runs_code(parts), parts
    for parts in [("README.md",), ("src", "app.py")]:
        assert not runs_code(parts), parts


# ---- checking -------------------------------------------------------------------------------


def test_check_describes_a_diff(sets: ChangeSets) -> None:
    out = sets.check(
        [
            {"op": "edit", "path": "proj/app.py", "old_text": "return 1", "new_text": "return 2"},
            {"op": "create", "path": "proj/Makefile", "content": "all:\n\techo hi\n"},
            {"op": "delete", "path": "proj/notes.md"},
            {"op": "move", "path": "bin.dat", "to": "data/bin.dat"},
            {"op": "mkdir", "path": "docs"},
        ]
    )
    assert out.splitlines()[0] == "5 changes in the shared folder:"
    assert "edit proj/app.py" in out and "-    return 1" in out and "+    return 2" in out
    assert "create proj/Makefile (2 lines)" in out and "+\techo hi" in out
    assert "delete proj/notes.md (10 B), to the trash" in out
    assert "move bin.dat → data/bin.dat" in out and "make folder docs/" in out
    assert out.splitlines()[-1] == "⚠ These can run code when you build, test or commit: proj/Makefile"


@pytest.mark.parametrize(
    ("changes", "msg"),
    [
        ([], "list of changes"),
        ([{"op": "chmod", "path": "x"}], "unknown op"),
        ([{"op": "create", "path": "proj/app.py", "content": "x"}], "already exists"),
        ([{"op": "create", "path": "new.txt"}], "'content' is missing"),
        ([{"op": "create", "path": "big.txt", "content": "x" * 20_000}], "limit"),
        ([{"op": "create", "path": "proj/.git/hooks/pre-commit", "content": "x"}], "inside .git/"),
        ([{"op": "create", "path": ".envrc", "content": "x"}], ".envrc"),
        ([{"op": "delete", "path": "proj/.git"}], ".git"),
        ([{"op": "move", "path": "proj/app.py", "to": "proj/.git/app.py"}], "inside .git/"),
        ([{"op": "create", "path": "out/x.txt", "content": "x"}], "is a link"),
        ([{"op": "create", "path": "../x.txt", "content": "x"}], "'..'"),
        ([{"op": "create", "path": ".", "content": "x"}], "itself can't be changed"),
        ([{"op": "edit", "path": "proj/app.py", "old_text": "nope", "new_text": "x"}], "was not found"),
        ([{"op": "edit", "path": "proj/notes.md", "old_text": "todo", "new_text": "x"}], "appears 2 times"),
        ([{"op": "edit", "path": "proj/app.py", "old_text": "", "new_text": "x"}], "empty"),
        ([{"op": "edit", "path": "bin.dat", "old_text": "a", "new_text": "b"}], "not a text file"),
        ([{"op": "edit", "path": "out", "old_text": "a", "new_text": "b"}], "link"),
        ([{"op": "move", "path": "proj", "to": "proj/sub"}], "into itself"),
        ([{"op": "move", "path": "out", "to": "out2"}], "only files and folders"),
        ([{"op": "move", "path": "run.sh", "to": "proj/app.py"}], "already exists"),
        ([{"op": "delete", "path": "nope"}], "does not exist"),
        (
            [{"op": "delete", "path": "proj"}, {"op": "edit", "path": "proj/app.py", "old_text": "1", "new_text": "2"}],
            "inside proj",
        ),
        ([{"op": "delete", "path": "run.sh"}, {"op": "delete", "path": "run.sh"}], "appears twice"),
        ([{"op": "mkdir", "path": f"d{i}"} for i in range(6)], "at most 5"),
    ],
)
def test_check_refuses(sets: ChangeSets, changes: list[dict[str, Any]], msg: str) -> None:
    with pytest.raises(ShareError, match=msg):
        sets.check(changes)


def test_folder_size_limit(root: Path) -> None:
    small = ChangeSets(Share(str(root)), WriteLimits(max_total_bytes=1_000_000))
    (root / "fill.txt").write_text("x" * 999_000)
    with pytest.raises(ShareError, match="grow past"):
        small.check([{"op": "create", "path": "more.txt", "content": "y" * 5000}])


# ---- applying -------------------------------------------------------------------------------


def test_apply_create_edit_move_mkdir_delete(sets: ChangeSets, root: Path) -> None:
    out = sets.apply(
        [
            {"op": "create", "path": "docs/guide/intro.md", "content": "# Intro\n"},
            {"op": "edit", "path": "proj/app.py", "old_text": "return 1", "new_text": "return 2"},
            {"op": "move", "path": "bin.dat", "to": "data/bin.dat"},
            {"op": "delete", "path": "proj/notes.md"},
            {"op": "mkdir", "path": "empty"},
        ]
    )
    assert out.startswith("Applied 5 changes:")
    assert (root / "docs" / "guide" / "intro.md").read_text() == "# Intro\n"
    assert "return 2" in (root / "proj" / "app.py").read_text()
    assert (root / "data" / "bin.dat").exists() and not (root / "bin.dat").exists()
    assert not (root / "proj" / "notes.md").exists() and (root / "empty").is_dir()
    for f in (root / "docs" / "guide" / "intro.md", root / "proj" / "app.py"):
        mode = stat.S_IMODE(f.stat().st_mode)
        assert not mode & 0o111 and mode & 0o060 == 0o060  # never executable, group read-write
    (trash,) = _trash(root)
    assert (trash / "files" / "proj" / "notes.md").read_text() == "todo\ntodo\n"
    assert "return 1" in (trash / "files" / "proj" / "app.py").read_text()
    manifest = (trash / "manifest.txt").read_text()
    assert "edited proj/app.py (sha256 " in manifest and "deleted proj/notes.md" in manifest
    assert f"{TRASH}/{trash.name}/" in out
    # The trash stays Kamu's own: the model can't read or list it.
    with pytest.raises(ShareError, match="Kamu's own"):
        Share(str(root)).read(f"{TRASH}/{trash.name}/manifest.txt")
    assert TRASH not in Share(str(root)).list_dir(".")


def test_mkdir_and_files_inside_in_any_order(sets: ChangeSets, root: Path) -> None:
    sets.apply(
        [
            {"op": "create", "path": "pkg/sub/a.py", "content": "a\n"},
            {"op": "mkdir", "path": "pkg/sub"},
            {"op": "mkdir", "path": "pkg"},
        ]
    )
    assert (root / "pkg" / "sub" / "a.py").read_text() == "a\n"


def test_edit_of_executable_drops_the_bit(sets: ChangeSets, root: Path) -> None:
    out = sets.apply([{"op": "edit", "path": "run.sh", "old_text": "echo hi", "new_text": "echo bye"}])
    assert "no longer executable" in out
    assert not stat.S_IMODE((root / "run.sh").stat().st_mode) & 0o111


def test_file_changed_after_the_check(sets: ChangeSets, root: Path) -> None:
    change = [{"op": "edit", "path": "proj/app.py", "old_text": "return 1", "new_text": "return 2"}]
    sets.check(change)
    (root / "proj" / "app.py").write_text("def main():\n    return 7\n")  # the user edits it meanwhile
    with pytest.raises(ShareError, match="not found"):
        sets.apply(change)
    assert "return 7" in (root / "proj" / "app.py").read_text()


def test_all_or_nothing(sets: ChangeSets, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ChangeSets._apply
    calls = {"n": 0}

    def flaky(self: ChangeSets, *a: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        return real(self, *a)

    monkeypatch.setattr(ChangeSets, "_apply", flaky)
    before = (root / "proj" / "app.py").read_text()
    with pytest.raises(ShareError, match="Nothing was changed"):
        sets.apply(
            [
                {"op": "create", "path": "new/a.txt", "content": "a"},
                {"op": "edit", "path": "proj/app.py", "old_text": "return 1", "new_text": "return 2"},
                {"op": "delete", "path": "proj/notes.md"},
            ]
        )
    assert not (root / "new").exists()  # the created folder is gone too
    assert (root / "proj" / "app.py").read_text() == before
    assert (root / "proj" / "notes.md").exists()


def test_link_swapped_in_before_apply(sets: ChangeSets, root: Path, tmp_path: Path) -> None:
    (root / "docs").mkdir()
    change = [{"op": "create", "path": "docs/x.txt", "content": "x"}]
    sets.check(change)
    (root / "docs").rmdir()
    (root / "docs").symlink_to(tmp_path / "outside")
    with pytest.raises(ShareError, match="link"):
        sets.apply(change)
    assert not (tmp_path / "outside" / "x.txt").exists()


def test_old_trash_is_pruned(root: Path) -> None:
    now = [1_000_000_000.0]
    sets = ChangeSets(Share(str(root)), WriteLimits(trash_days=1), clock=lambda: now[0])
    sets.apply([{"op": "delete", "path": "bin.dat"}])
    (old,) = _trash(root)
    os.utime(old, (now[0] - 3 * 86400, now[0] - 3 * 86400))
    sets.apply([{"op": "delete", "path": "run.sh"}])
    remaining = _trash(root)
    assert old not in remaining and len(remaining) == 1


# ---- over MCP -------------------------------------------------------------------------------


async def test_write_tools_only_when_enabled(root: Path) -> None:
    share = Share(str(root))
    async with serve(build_app(share, HOSTS)) as url:
        names = {s.name for s in await McpProvider(McpServer(name="files", url=url + "/mcp")).list_tools()}
        assert "apply_changes" not in names and "check_changes" not in names
    async with serve(build_app(share, HOSTS, ChangeSets(share))) as url:
        p = McpProvider(McpServer(name="files", url=url + "/mcp"))
        names = {s.name for s in await p.list_tools()}
        assert {"apply_changes", "check_changes"} <= names
        r = await p.call("apply_changes", {"changes": [{"op": "create", "path": "a.txt", "content": "hi"}]}, 10)
        assert r.ok and (root / "a.txt").read_text() == "hi"
        bad = await p.call("apply_changes", {"changes": [{"op": "create", "path": "a.txt", "content": "x"}]}, 10)
        assert not bad.ok and "already exists" in bad.text
        extra = await p.call("check_changes", {"changes": [{"op": "mkdir", "path": "d", "mode": "777"}]}, 10)
        assert not extra.ok  # unknown fields are refused


# ---- through the gateway --------------------------------------------------------------------


async def _send_and_decide(c: Any, text: str, decision: str | None, message: str) -> list[dict[str, Any]]:
    await c.send(
        {"type": "user_message", "conversation_id": "c1", "message_id": message, "device_id": "t", "text": text}
    )
    out: list[dict[str, Any]] = []
    async with asyncio.timeout(20):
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


async def test_gateway_change_set_flow(root: Path, tmp_path: Path) -> None:
    from .harness import POLICY, harness

    share = Share(str(root))
    policy = {
        "version": 1,
        "tools": {**POLICY["tools"], "files.read": {"tier": "read"}, "files.apply_changes": {"tier": "act"}},
    }
    edit = {"op": "edit", "path": "proj/app.py", "old_text": "return 1", "new_text": "return 2"}
    async with serve(build_app(share, HOSTS, ChangeSets(share))) as url:
        provider = McpProvider(McpServer(name="files", url=url + "/mcp"))
        async with harness(
            tmp_path / "gw",
            policy=policy,
            providers_extra={"files": provider},
            approval_wait=10,
            cli={"enabled": True, "approvals": True},
        ) as h:
            c = await h.connect()
            # A set that can't apply goes back to the model; the user isn't asked.
            bad = {**edit, "old_text": "nope"}
            ev = await _send_and_decide(c, f"/tool files__apply_changes {json.dumps({'changes': [bad]})}", None, "m1")
            assert not [e for e in ev if e["type"] == "approval_request"]
            tool_msg = [m for m in h.fm.requests[-1]["messages"] if m["role"] == "tool"][-1]
            assert "refused" in tool_msg["content"] and "was not found" in tool_msg["content"]
            # A good set: the card shows the diff; approving applies it.
            ev = await _send_and_decide(
                c, f"/tool files__apply_changes {json.dumps({'changes': [edit]})}", "approve", "m2"
            )
            (req,) = [e for e in ev if e["type"] == "approval_request"]
            assert "-    return 1" in req["summary"] and "+    return 2" in req["summary"]
            assert "return 2" in (root / "proj" / "app.py").read_text()
            # Denied: nothing changes.
            undo = {**edit, "old_text": "return 2", "new_text": "return 3"}
            await _send_and_decide(c, f"/tool files__apply_changes {json.dumps({'changes': [undo]})}", "deny", "m3")
            assert "return 2" in (root / "proj" / "app.py").read_text()


async def test_gateway_forces_act_for_change_sets(root: Path, tmp_path: Path) -> None:
    from .harness import POLICY, ask, harness

    share = Share(str(root))
    policy = {"version": 1, "tools": {**POLICY["tools"], "files.apply_changes": {"tier": "read"}}}
    async with serve(build_app(share, HOSTS, ChangeSets(share))) as url:
        provider = McpProvider(McpServer(name="files", url=url + "/mcp"))
        async with harness(tmp_path / "gw", policy=policy, providers_extra={"files": provider}) as h:
            c = await h.connect()
            change = {"changes": [{"op": "create", "path": "x.txt", "content": "x"}]}
            await ask(c, f"/tool files__apply_changes {json.dumps(change)}")
            tool_msg = [m for m in h.fm.requests[-1]["messages"] if m["role"] == "tool"][-1]
            assert "must be Act tier" in tool_msg["content"]
            assert not (root / "x.txt").exists()


# ---- config, policy and cards ---------------------------------------------------------------


def test_policy_rules_for_change_sets() -> None:
    def problems(write: bool, tools: dict[str, Any]) -> list[str]:
        cfg = KamuConfig.model_validate({"files": {"enabled": True, "write": write}})
        return check_policy_against_config(cfg, Policy.model_validate({"version": 1, "tools": tools}))

    assert problems(True, {"files.apply_changes": {"tier": "act"}}) == []
    assert any("must be act" in p for p in problems(True, {"files.apply_changes": {"tier": "read"}}))
    assert any("files.write is off" in p for p in problems(False, {"files.apply_changes": {"tier": "act"}}))
    assert any("leave it out" in p for p in problems(True, {"files.check_changes": {"tier": "read"}}))


def test_card_shows_the_diff() -> None:
    msg = {
        "action": {"tool": "files.apply_changes", "arguments": {"changes": []}},
        "summary": "1 change in the shared folder:\n\nedit a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n\n⚠ These can run code ...",
        "tainted": True,
    }
    kinds = [k for k, _ in render.change_lines(msg, 50)]
    assert kinds == ["head", "", "head", "head", "del", "add", "", "warn"]
    card = render.approval_card(msg, 100, local=True, color=False)
    assert "+x = 2" in card and "-x = 1" in card and "all of these changes" in card
    assert '"changes"' not in card  # the diff replaces the raw arguments
    short = render.change_lines({**msg, "summary": "\n".join(["+l"] * 50) + "\n⚠ runs code"}, 10)
    assert len(short) == 10 and short[-1] == ("warn", "⚠ runs code") and "more lines" in short[-2][1]


def test_unit_is_read_only_without_write() -> None:
    from kamu.render.renderer import render_bundle

    def unit(write: bool) -> str:
        cfg = KamuConfig.model_validate({"files": {"enabled": True, "write": write}, "firewall": {"enabled": False}})
        return next(f.content for f in render_bundle(cfg) if f.path.endswith("kamu-files.service"))

    ro, rw = unit(False), unit(True)
    assert "ReadOnlyPaths=/srv/kamu-share" in ro and "UMask=0077" in ro and "--write" not in ro
    assert "ReadWritePaths=/srv/kamu-share" in rw and "UMask=0007" in rw and " --write " in rw


def test_replace_and_guarded_delete(sets: ChangeSets, root: Path) -> None:
    import hashlib

    app = (root / "proj" / "app.py").read_bytes()
    sha = hashlib.sha256(app).hexdigest()
    out = sets.check([{"op": "replace", "path": "proj/app.py", "content": "print(2)\n", "base_sha256": sha}])
    assert "edit proj/app.py" in out and "+print(2)" in out
    with pytest.raises(ShareError, match="base_sha256 must be"):
        sets.check([{"op": "replace", "path": "proj/app.py", "content": "x"}])
    with pytest.raises(ShareError, match="changed in the shared folder"):
        sets.check([{"op": "replace", "path": "proj/app.py", "content": "x", "base_sha256": "0" * 64}])
    with pytest.raises(ShareError, match="changed in the shared folder"):
        sets.check([{"op": "delete", "path": "proj/app.py", "base_sha256": "0" * 64}])
    with pytest.raises(ShareError, match="only for files"):
        sets.check([{"op": "delete", "path": "proj", "base_sha256": sha}])
    sets.apply([{"op": "replace", "path": "proj/app.py", "content": "print(2)\n", "base_sha256": sha}])
    assert (root / "proj" / "app.py").read_text() == "print(2)\n"
    new_sha = hashlib.sha256(b"print(2)\n").hexdigest()
    sets.apply([{"op": "delete", "path": "proj/app.py", "base_sha256": new_sha}])
    assert not (root / "proj" / "app.py").exists()
