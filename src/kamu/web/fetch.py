"""web.fetch: one page as readable text."""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from kamu.web.extract import extract, sniff_charset
from kamu.web.net import ALLOWED_PORTS, BlockedAddress

MAX_REDIRECTS = 5
HTML_TYPES = ("text/html", "application/xhtml+xml")
TEXT_TYPES = (
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/xml",
    "application/xml",
    "application/json",
    "application/ld+json",
    "application/rss+xml",
    "application/atom+xml",
)


class FetchError(Exception):
    """A fetch failed; the message is safe to show to the model."""


@dataclass
class FetchLimits:
    max_bytes: int = 2_000_000
    max_chars: int = 20_000
    timeout: float = 15


def check_url(url: str) -> str:
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError as e:
        raise FetchError("that is not a valid URL") from e
    if u.scheme.lower() not in ("http", "https"):
        raise FetchError("only http:// and https:// URLs can be fetched")
    if not u.hostname:
        raise FetchError("the URL has no host")
    if u.username or u.password:
        raise FetchError("URLs with a user name or password are not allowed")
    if port is not None and port not in ALLOWED_PORTS:
        raise FetchError("only the standard web ports (80, 443) are allowed")
    return url.strip()


async def fetch(client: httpx.AsyncClient, url: str, limits: FetchLimits) -> str:
    try:
        async with asyncio.timeout(limits.timeout):
            return await _fetch(client, check_url(url), limits)
    except TimeoutError as e:
        raise FetchError(f"the page took longer than {limits.timeout:g}s") from e
    except BlockedAddress as e:
        raise FetchError(str(e)) from e
    except httpx.TooManyRedirects as e:
        raise FetchError("too many redirects") from e
    except httpx.HTTPError as e:
        raise FetchError(f"could not fetch the page ({type(e).__name__})") from e


async def _fetch(client: httpx.AsyncClient, url: str, limits: FetchLimits) -> str:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        req = client.build_request(
            "GET",
            current,
            headers={
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,application/json;q=0.8,*/*;q=0.1",
                "Accept-Language": "en;q=1.0, *;q=0.5",
            },
        )
        resp = await client.send(req, stream=True)
        try:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                current = check_url(urljoin(current, resp.headers["location"]))
                continue
            if resp.status_code >= 400:
                raise FetchError(f"the server answered HTTP {resp.status_code}")
            ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype and not (ctype in HTML_TYPES or ctype in TEXT_TYPES or ctype.startswith("text/")):
                raise FetchError(f"this kind of content can't be read as text ({ctype})")
            body, truncated = await _read(resp, limits.max_bytes)
            return _render(current, ctype, body, resp.charset_encoding, truncated, limits.max_chars)
        finally:
            await resp.aclose()
    raise FetchError("too many redirects")


async def _read(resp: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= max_bytes:
            return b"".join(chunks)[:max_bytes], True
    return b"".join(chunks), False


def _decode(body: bytes, header_charset: str | None, html: bool) -> str:
    for enc in (header_charset, sniff_charset(body) if html else None, "utf-8"):
        if not enc:
            continue
        try:
            return body.decode(enc, errors="replace")
        except LookupError:
            continue
    return body.decode("utf-8", errors="replace")


def _render(url: str, ctype: str, body: bytes, charset: str | None, truncated: bool, max_chars: int) -> str:
    is_html = ctype in HTML_TYPES or (not ctype and body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")))
    text = _decode(body, charset, is_html)
    links: list[tuple[str, str]] = []
    title = ""
    if is_html:
        page = extract(text, url)
        title, text, links = page.title, page.text, page.links
    elif ctype == "application/json":
        with contextlib.suppress(ValueError):
            text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
    head = [f"URL: {url}"]
    if title:
        head.append(f"Title: {title}")
    note = ""
    if len(text) > max_chars:
        text = text[:max_chars]
        note = "\n[page text truncated]"
    elif truncated:
        note = "\n[page truncated: it is larger than the download limit]"
    out = "\n".join(head) + "\n\n" + (text or "(no readable text on this page)") + note
    if links:
        out += "\n\nLinks on this page:\n" + "\n".join(f"- {t or '(no text)'}: {u}" for t, u in links)
    return out
