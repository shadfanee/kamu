from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


@pytest.fixture
def example_toml() -> str:
    return (EXAMPLES / "kamu.example.toml").read_text()
