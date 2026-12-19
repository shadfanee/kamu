"""Canonical JSON, used to hash approval actions. See docs/protocol.md.

Rules (shared with kamu-app; test vectors in docs/test-vectors.json):

* Allowed values: object, array, string, integer, ``true``, ``false``, ``null``.
  Non-integer numbers are rejected (send them as strings).
* Integers are in [-(2**53-1), 2**53-1], written in base 10 with no leading
  zeros, no ``+`` and no exponent.
* Object keys are unique and sorted by Unicode code point.
* No whitespace outside strings.
* Strings are UTF-8. Only these are escaped: ``"`` -> ``\\"``, ``\\`` -> ``\\\\``,
  U+0008 ``\\b``, U+0009 ``\\t``, U+000A ``\\n``, U+000C ``\\f``, U+000D ``\\r``, and
  any other U+0000..U+001F as ``\\u00xx`` (lowercase hex). Everything else,
  including ``/``, U+007F and non-ASCII, is written as is. Lone surrogates are
  rejected.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

MAX_SAFE_INT = 2**53 - 1

_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


class CanonicalError(ValueError):
    pass


def _string(s: str) -> str:
    out = ['"']
    for ch in s:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            raise CanonicalError("lone surrogate in string")
        esc = _ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif cp < 0x20:
            out.append(f"\\u{cp:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _encode(v: Any, out: list[str], depth: int) -> None:
    if depth > 64:
        raise CanonicalError("nesting too deep")
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, int):
        if not -MAX_SAFE_INT <= v <= MAX_SAFE_INT:
            raise CanonicalError("integer out of range")
        out.append(str(v))
    elif isinstance(v, float):
        raise CanonicalError("non-integer numbers are not allowed")
    elif isinstance(v, str):
        out.append(_string(v))
    elif isinstance(v, (list, tuple)):
        out.append("[")
        for i, item in enumerate(v):
            if i:
                out.append(",")
            _encode(item, out, depth + 1)
        out.append("]")
    elif isinstance(v, dict):
        for k in v:
            if not isinstance(k, str):
                raise CanonicalError("object keys must be strings")
        out.append("{")
        for i, k in enumerate(sorted(v)):  # Python str order is code point order
            if i:
                out.append(",")
            out.append(_string(k))
            out.append(":")
            _encode(v[k], out, depth + 1)
        out.append("}")
    else:
        raise CanonicalError(f"unsupported type {type(v).__name__}")


def canonical_json(value: Any) -> str:
    out: list[str] = []
    _encode(value, out, 0)
    return "".join(out)


def canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def action_hash(action: Any) -> str:
    """Lowercase hex SHA-256 of the canonical JSON of ``action``."""
    return hashlib.sha256(canonical_bytes(action)).hexdigest()


def _reject_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise CanonicalError(f"duplicate key {k!r}")
        d[k] = v
    return d


def _reject_float(s: str) -> Any:
    raise CanonicalError("non-integer numbers are not allowed")


def _reject_constant(s: str) -> Any:
    raise CanonicalError(f"{s} is not allowed")


def strict_loads(text: str) -> Any:
    """Parse JSON, rejecting duplicate keys, floats, NaN and Infinity."""
    return json.loads(
        text,
        object_pairs_hook=_reject_dupes,
        parse_float=_reject_float,
        parse_constant=_reject_constant,
    )
