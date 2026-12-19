"""kamu-helper entry point. Runs as root under systemd, with sockets passed by socket activation."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

from kamu import __version__
from kamu.config.load import ConfigError, config_path, load_config
from kamu.helper.core import Helper
from kamu.helper.server import activated, bind, serve

log = logging.getLogger("kamu.helper")


async def run(helper: Helper, sockets: dict[str, object]) -> None:
    servers = await serve(helper, sockets)  # type: ignore[arg-type]
    if not servers:
        raise SystemExit("kamu-helper: no sockets (run it from its systemd socket units)")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("kamu-helper %s ready", __version__)
    await stop.wait()
    for s in servers:
        s.close()
        with contextlib.suppress(Exception):
            await s.wait_closed()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kamu-helper", description="kamu's privileged helper (root, fixed verbs)")
    ap.add_argument("--config", help="kamu.toml (default: $KAMU_CONFIG or /etc/kamu/kamu.toml)")
    ap.add_argument("--state-dir", help="nonce cache folder (default: $STATE_DIRECTORY)")
    ap.add_argument("--admin-socket", help="bind this path instead of using socket activation (testing)")
    ap.add_argument("--app-socket", help="bind this path instead of using socket activation (testing)")
    ap.add_argument("--version", action="version", version=f"kamu-helper {__version__}")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    path = config_path(a.config)
    try:
        cfg = load_config(path)
    except ConfigError as e:
        print(e.render(), file=sys.stderr)
        raise SystemExit(2) from None
    state = a.state_dir or os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    if not state:
        raise SystemExit("kamu-helper: no state folder (--state-dir or StateDirectory=)")
    sockets: dict[str, object] = dict(activated())
    if a.admin_socket:
        sockets["admin"] = bind(a.admin_socket, 0o660, cfg.users.admin_group if os.geteuid() == 0 else None)
    if a.app_socket:
        sockets["app"] = bind(a.app_socket, 0o660, cfg.users.app_group if os.geteuid() == 0 else None)
    helper = Helper(config_path=Path(path), state_dir=Path(state))
    asyncio.run(run(helper, sockets))
