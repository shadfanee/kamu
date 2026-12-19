"""Run docs/contract-script.json against the real gateway (fake model and MCP server)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from kamu.approvals.registry import DeviceRegistry
from kamu.approvals.signing import approval_message, public_key_b64
from kamu.protocol.canonical import action_hash
from tests.helpers.keys import key_from_seed, sign

from .harness import harness

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = json.loads((ROOT / "docs" / "contract-script.json").read_text())
VECTORS = json.loads((ROOT / "docs" / "test-vectors.json").read_text())


def subset(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset(v, actual[k]) for k, v in expected.items())
    return bool(expected == actual)


async def test_contract_script(tmp_path: Path) -> None:
    approval_key = key_from_seed("kamu test vectors v1/approval")
    device_key = key_from_seed("kamu test vectors v1/device")
    assert public_key_b64(approval_key.public_key()) == VECTORS["keys"]["approval_key"]
    async with harness(tmp_path) as h:
        # Register the test-vector device.
        (tmp_path / "devices.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "devices": [
                        {
                            "device_id": SCRIPT["device_id"],
                            "device_key": public_key_b64(device_key.public_key()),
                            "approval_key": public_key_b64(approval_key.public_key()),
                        }
                    ],
                }
            )
        )
        h.gw.devices = DeviceRegistry(tmp_path / "devices.json")
        c = await h.connect("main")
        captured: dict[str, dict[str, Any]] = {}
        for i, step in enumerate(SCRIPT["steps"]):
            if "send" in step:
                await c.send(step["send"])
            elif "send_signed_decision" in step:
                d = step["send_signed_decision"]
                req = captured[d["capture"]]
                ts = int(time.time())
                ah = action_hash(req["action"])
                await c.send(
                    {
                        "type": "approval_decision",
                        "approval_id": req["approval_id"],
                        "device_id": SCRIPT["device_id"],
                        "decision": d["decision"],
                        "action_hash": ah,
                        "timestamp": ts,
                        "signature": sign(approval_key, approval_message(req["approval_id"], ah, d["decision"], ts)),
                    }
                )
            elif "expect" in step:
                want = dict(step["expect"])
                if "ref_from" in step:
                    want["ref_id"] = captured[step["ref_from"]]["approval_id"]
                async with asyncio.timeout(15):
                    while True:
                        msg = await c.recv()
                        assert msg is not None, f"step {i}: connection closed"
                        if subset(want, msg):
                            break
                        assert msg["type"] != "error", f"step {i}: unexpected error {msg} while waiting for {want}"
                if "capture" in step:
                    captured[step["capture"]] = msg
        assert h.mcp.flags == [{"message_id": "m1", "flag": "done"}]
