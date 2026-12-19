"""Placeholder until the TUI lands (milestone 4)."""

from __future__ import annotations

import argparse
import sys


def run_panel(a: argparse.Namespace) -> int:
    print("The control panel TUI is not built yet. Use a subcommand; see kamu-ctl --help.", file=sys.stderr)
    return 2
