"""Web addresses for the egress provenance rule.

A fetch runs without asking only for a URL that already appeared in the
conversation from a trusted origin: the user's own message, or an earlier
egress tool result (search results, links on a fetched page). Matching is exact
after light normalization, so a model can't smuggle data out by appending it to
a known address. Only hashes are stored.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

MAX_URL_CHARS = 2048
MAX_PER_TEXT = 500

_URL_RE = re.compile(r"""https?://[^\s<>"'`\]\[{}|\\^]+""", re.IGNORECASE)
# A bare host the user typed, like "bbc.com" or "docs.python.org/3/library".
_BARE_RE = re.compile(
    r"""(?<![\w@./:-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})(/[^\s<>"'`\]\[{}|\\^]*)?""",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?)'\""


def normalize(url: str) -> str | None:
    """Canonical form of an http(s) URL, or ``None`` if it isn't one."""
    url = url.strip()
    if not url or len(url) > MAX_URL_CHARS:
        return None
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return None
    scheme = u.scheme.lower()
    if scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return None
    host = u.hostname.lower().rstrip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if ":" in host:
        host = f"[{ipaddress.ip_address(host).compressed}]" if _is_ip(host) else host
    netloc = host if port is None or port == (443 if scheme == "https" else 80) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, u.path or "/", u.query, ""))


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def url_hash(url: str) -> str | None:
    n = normalize(url)
    return hashlib.sha256(n.encode("utf-8", "surrogatepass")).hexdigest() if n else None


def _trim(candidate: str) -> str:
    while candidate and candidate[-1] in _TRAILING:
        # Keep a closing parenthesis that belongs to the URL, as in Wikipedia links.
        if candidate[-1] == ")" and candidate.count("(") >= candidate.count(")"):
            break
        candidate = candidate[:-1]
    return candidate


def extract_urls(text: str) -> list[str]:
    """http(s) URLs in a piece of text, in order, without duplicates."""
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        u = _trim(m.group(0))
        if u and u not in out:
            out.append(u)
            if len(out) >= MAX_PER_TEXT:
                break
    return out


def extract_user_urls(text: str) -> list[str]:
    """URLs in a user's message, including bare hosts ("open bbc.com/news").

    A bare host is recorded with both https:// and http://, since the model will
    pick one when it fetches it.
    """
    out = extract_urls(text)
    stripped = _URL_RE.sub(" ", text)
    for m in _BARE_RE.finditer(stripped):
        host, path = m.group(1), _trim(m.group(2) or "")
        if host.rsplit(".", 1)[-1].isdigit():
            continue
        for scheme in ("https", "http"):
            u = f"{scheme}://{host}{path}"
            if u not in out:
                out.append(u)
        if len(out) >= MAX_PER_TEXT:
            break
    return out
