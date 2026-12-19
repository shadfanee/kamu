from __future__ import annotations

from pathlib import Path

import pytest

from kamu.config.secrets import SecretError, read_secret


def test_reads_from_credentials_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "tok").write_text("s3cret\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    s = read_secret("tok")
    assert s.reveal() == "s3cret"
    assert "s3cret" not in repr(s) and "s3cret" not in str(s) and "s3cret" not in f"{s}"


def test_no_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with pytest.raises(SecretError, match="no credentials directory"):
        read_secret("tok")


def test_never_from_plain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setenv("tok", "value")
    with pytest.raises(SecretError):
        read_secret("tok")


@pytest.mark.parametrize("name", ["../etc/passwd", "a/b", ".."])
def test_bad_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(SecretError):
        read_secret(name, tmp_path)


def test_explicit_dir_requires_private_file(tmp_path: Path) -> None:
    f = tmp_path / "tok"
    f.write_text("x")
    f.chmod(0o644)
    with pytest.raises(SecretError, match="chmod 600"):
        read_secret("tok", tmp_path)
    f.chmod(0o600)
    assert read_secret("tok", tmp_path).reveal() == "x"


def test_missing_and_empty(tmp_path: Path) -> None:
    with pytest.raises(SecretError, match="not found"):
        read_secret("nope", tmp_path)
    (tmp_path / "empty").write_text("  \n")
    (tmp_path / "empty").chmod(0o600)
    with pytest.raises(SecretError, match="empty"):
        read_secret("empty", tmp_path)
