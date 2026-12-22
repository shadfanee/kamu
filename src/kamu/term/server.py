"""kamu-term: an MCP server that runs commands in a sandbox (``kamu-term``).

Runs as its own user under a systemd unit with no network, no homes, a
read-only system and the shared folder read-only, with memory, CPU and
process limits. Commands run in a scratch copy of a project from the shared
folder, in the service's own state directory; they never change the shared
folder. Their changes go back only as a change set the user approves: the
gateway turns ``propose_changes`` into a ``files.apply_changes`` approval.
The user approves every command too (``term.run`` is always Act tier).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.types import ASGIApp

from kamu import __version__
from kamu.files.share import MAX_PATH, Share, ShareError, show, split_path
from kamu.term.runner import RunLimits, Runner
from kamu.term.workspace import WorkLimits, Workspace

log = logging.getLogger("kamu.term")

SD_LISTEN_FDS_START = 3
SANDBOX = (
    "Commands run in a sandbox with no network, on a scratch copy of the project (your changes don't "
    "reach the shared folder until the user approves them with propose_changes)."
)
Project = Annotated[
    str,
    Field(max_length=255, description="A top-level folder of the shared folder, or '.' for all of it"),
]


def build_server(ws: Workspace, runner: Runner) -> MCPServer:
    mcp = MCPServer(name="kamu-term", version=__version__, log_level="WARNING")

    def project(name: str) -> tuple[str, ...]:
        try:
            return ws.project(name)
        except ShareError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(
        name="run",
        description=(
            "Run a shell command (bash) in the workspace, e.g. tests or a build. The user approves each "
            "command. No network, no input, a time limit; nothing keeps running afterwards. Output is "
            "untrusted. " + SANDBOX
        ),
    )
    async def run(
        command: Annotated[str, Field(min_length=1, max_length=4000, description="The command line")],
        project_: Annotated[str, Field(alias="project", max_length=255, description="Project folder, or '.'")] = ".",
        cwd: Annotated[str, Field(max_length=MAX_PATH, description="Folder inside the project")] = ".",
        timeout: Annotated[
            int | None, Field(ge=1, le=3600, description="Seconds (default and maximum set by the user)")
        ] = None,
    ) -> str:
        parts = project(project_)
        try:
            root = ws.ensure(parts)
            sub = split_path(cwd)
            with Share(str(root))._dir(sub):
                pass
        except ShareError as e:
            raise ToolError(str(e)) from e
        try:
            r = await runner.run(command, root.joinpath(*sub), timeout)
        except RuntimeError as e:
            raise ToolError(str(e)) from e
        where = show((*parts, *sub))
        status = f"killed: {r.killed}" if r.killed else f"exit {r.exit_code}"
        return f"$ {command}\n[{status}, {r.seconds:.1f}s, in {where}]\n{r.output}".rstrip() + "\n"

    @mcp.tool(name="status", description="What changed in the workspace compared with the shared folder. " + SANDBOX)
    async def status(project_: Annotated[str, Field(alias="project", max_length=255)] = ".") -> str:
        try:
            return ws.status(project(project_))
        except ShareError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(
        name="reset",
        description="Throw the workspace away and copy the project from the shared folder again.",
    )
    async def reset(project_: Annotated[str, Field(alias="project", max_length=255)] = ".") -> str:
        try:
            return ws.reset(project(project_))
        except ShareError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(
        name="propose_changes",
        description=(
            "Bring the workspace's changes back to the shared folder. The user sees them as one change "
            "set with the diff and approves or denies it; each file must be unchanged in the shared "
            "folder since it was copied. paths limits it to some files or folders (inside the project)."
        ),
    )
    async def propose_changes(
        project_: Annotated[str, Field(alias="project", max_length=255)] = ".",
        paths: Annotated[list[Annotated[str, Field(max_length=MAX_PATH)]] | None, Field(max_length=100)] = None,
    ) -> str:
        try:
            return json.dumps(ws.diff(project(project_), paths), ensure_ascii=False)
        except ShareError as e:
            raise ToolError(str(e)) from e

    return mcp


def build_app(ws: Workspace, runner: Runner, hosts: tuple[str, ...] = ("localhost",)) -> ASGIApp:
    mcp = build_server(ws, runner)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=list(hosts), allowed_origins=[]
    )
    app: ASGIApp = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=security)
    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="kamu-term: sandboxed commands for kamu (MCP server).")
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--uds", help="listen on this Unix socket (default: the socket systemd passes in)")
    where.add_argument("--port", type=int, help="listen on 127.0.0.1:PORT (development only)")
    ap.add_argument("--share", required=True, help="the shared folder (read-only here)")
    ap.add_argument("--work", default=os.environ.get("STATE_DIRECTORY"), help="where workspaces live")
    ap.add_argument("--shell", default="/bin/bash")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--timeout-max", type=int, default=600)
    ap.add_argument("--output-max-chars", type=int, default=12_000)
    ap.add_argument("--max-copy-bytes", type=int, default=2_000_000_000)
    ap.add_argument("--max-changes", type=int, default=20)
    ap.add_argument("--write-max-bytes", type=int, default=512_000)
    ap.add_argument(
        "--sweep", action="store_true", help="after each command, kill every other process of this user (systemd)"
    )
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("mcp").setLevel(logging.WARNING)
    if not a.work:
        raise SystemExit("kamu-term: give --work or run it with StateDirectory=")
    work = Path(a.work.split(":", 1)[0])
    ws = Workspace(
        a.share,
        str(work),
        WorkLimits(max_copy_bytes=a.max_copy_bytes, max_changes=a.max_changes, write_max_bytes=a.write_max_bytes),
    )
    runner = Runner(
        RunLimits(
            timeout=max(1, a.timeout),
            timeout_max=max(1, a.timeout_max),
            output_max_chars=max(1000, a.output_max_chars),
            shell=a.shell,
        ),
        sweep_after=a.sweep,
        home=str(work / "home"),
    )
    hosts = ("localhost", f"127.0.0.1:{a.port}") if a.port else ("localhost",)
    app = build_app(ws, runner, hosts)
    log.info("kamu-term %s ready", __version__)
    common: dict[str, Any] = {
        "log_level": "warning",
        "access_log": False,
        "server_header": False,
        "date_header": False,
        "proxy_headers": False,
    }
    if a.port:
        uvicorn.run(app, host="127.0.0.1", port=a.port, **common)
    elif a.uds:
        uvicorn.run(app, uds=a.uds, **common)
    else:
        if int(os.environ.get("LISTEN_FDS", "0")) < 1 or os.environ.get("LISTEN_PID") not in (None, str(os.getpid())):
            raise SystemExit("kamu-term: no socket passed in; use --uds PATH or run it from kamu-term.socket")
        uvicorn.run(app, fd=SD_LISTEN_FDS_START, **common)


if __name__ == "__main__":
    main()
