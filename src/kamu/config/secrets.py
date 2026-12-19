"""Read secrets from files only: systemd credentials or an explicit directory.

Secrets never come from config values or plain environment variables. Under
systemd, ``LoadCredential=``/``LoadCredentialEncrypted=`` place each secret in
``$CREDENTIALS_DIRECTORY/<name>``. In dev mode a private directory is used.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


class SecretError(Exception):
    pass


class Secret:
    """A secret value that does not print itself."""

    __slots__ = ("_value", "name")

    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Secret({self.name!r}, <redacted>)"

    __str__ = __repr__


def credentials_dir(override: str | Path | None = None) -> Path | None:
    if override is not None:
        return Path(override)
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    return Path(d) if d else None


def read_secret(name: str, directory: str | Path | None = None) -> Secret:
    d = credentials_dir(directory)
    if d is None:
        raise SecretError(
            f"credential {name!r} requested but no credentials directory is set "
            "(run under systemd with LoadCredential(Encrypted)=, or use dev mode)"
        )
    if "/" in name or name in (".", ".."):
        raise SecretError(f"invalid credential name {name!r}")
    p = d / name
    try:
        st = p.stat()
    except FileNotFoundError:
        raise SecretError(f"credential {name!r} not found in the credentials directory") from None
    if not stat.S_ISREG(st.st_mode):
        raise SecretError(f"credential {name!r} is not a regular file")
    if st.st_mode & 0o077 and directory is not None:
        raise SecretError(f"credential {name!r} is readable by group or others; chmod 600 it")
    value = p.read_text(encoding="utf-8").strip()
    if not value:
        raise SecretError(f"credential {name!r} is empty")
    return Secret(name, value)
