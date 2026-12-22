"""Readable text from an HTML page, without running anything in it.

What is dropped: scripts, styles, templates, frames, forms, SVG, comments,
navigation and footers, and anything hidden from a human reader (``hidden``,
``aria-hidden``, ``display:none`` and similar inline styles, screen-reader-only
classes). Hidden text is a common place to put instructions meant for an AI
reading the page; it never reaches the model. What is left is still untrusted.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

# Elements whose whole subtree is skipped.
SKIP = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "math",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "canvas",
        "head",
        "form",
        "select",
        "button",
        "textarea",
        "dialog",
        "nav",
        "footer",
        "audio",
        "video",
        "picture",
    }
)
VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
BLOCK = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "main",
        "header",
        "aside",
        "blockquote",
        "pre",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "li",
        "table",
        "tr",
        "figure",
        "figcaption",
        "details",
        "summary",
        "address",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "br",
    }
)
HIDDEN_CLASSES = frozenset(
    {"hidden", "sr-only", "visually-hidden", "visuallyhidden", "screen-reader-text", "d-none", "invisible", "hide"}
)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*(hidden|collapse)|opacity\s*:\s*0(\.0+)?\s*(;|$)"
    r"|font-size\s*:\s*0(\.0+)?(px|em|rem|pt|%)?\s*(;|$)|(left|top|right|text-indent)\s*:\s*-\d{3,}"
    r"|clip(-path)?\s*:\s*(rect\(\s*0|inset\(\s*50%)|(max-)?height\s*:\s*0(px)?\s*(;|$)",
    re.IGNORECASE,
)
_WS = re.compile(r"[ \t\r\f\v\u00a0\u200b]+")
MAX_LINKS = 40


@dataclass
class Page:
    title: str = ""
    text: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)  # (text, absolute url)


def _hidden(tag: str, attrs: dict[str, str | None]) -> bool:
    if "hidden" in attrs:
        return True
    if (attrs.get("aria-hidden") or "").strip().lower() == "true":
        return True
    if tag == "input" and (attrs.get("type") or "").lower() == "hidden":
        return True
    style = attrs.get("style") or ""
    if style and _HIDDEN_STYLE.search(style):
        return True
    classes = set((attrs.get("class") or "").lower().split())
    return bool(classes & HIDDEN_CLASSES)


class _Extractor(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.stack: list[tuple[str, bool]] = []  # (tag, this element starts a skipped subtree)
        self.skipping = 0
        self.out: list[str] = []
        self.title_parts: list[str] = []
        self.in_title = False
        self.pre = 0
        self.link: tuple[str, list[str]] | None = None
        self.links: list[tuple[str, str]] = []
        self.seen_links: set[str] = set()

    # -- structure ---------------------------------------------------------

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = {k.lower(): v for k, v in attrs_list}
        if tag == "body" and any(t == "head" for t, _ in self.stack):
            self.handle_endtag("head")  # an unclosed <head> ends where the body starts
        if tag == "title" and not self.skipping_outside_head():
            self.in_title = True
        if tag in VOID:
            if not self.skipping and tag in ("br", "hr"):
                self._newline()
            return
        skip = tag in SKIP or _hidden(tag, attrs)
        if tag == "head":
            skip = True
        self.stack.append((tag, skip))
        if skip:
            self.skipping += 1
            return
        if self.skipping:
            return
        if tag in BLOCK:
            self._newline()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.out.append("#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("- ")
        elif tag == "pre":
            self.pre += 1
            if self.pre == 1:
                self.out.append(_PRE_START)
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag == "a":
            href = (attrs.get("href") or "").strip()
            self.link = (href, [])

    def skipping_outside_head(self) -> bool:
        # <title> lives in <head>, which is skipped for body text but read for the title.
        return any(skip and tag != "head" for tag, skip in self.stack)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag in VOID:
            return
        if not any(t == tag for t, _ in self.stack):
            return  # a stray end tag
        while self.stack:
            t, skip = self.stack.pop()
            if skip:
                self.skipping -= 1
            if not self.skipping and not skip:
                self._close(t)
            if t == tag:
                break

    def _close(self, tag: str) -> None:
        if tag == "pre" and self.pre:
            self.pre -= 1
            if self.pre == 0:
                self.out.append(_PRE_END)
        if tag == "a" and self.link is not None:
            href, parts = self.link
            self.link = None
            self._add_link(" ".join("".join(parts).split()), href)
        if tag in BLOCK:
            self._newline()

    def _add_link(self, text: str, href: str) -> None:
        if not href or len(self.links) >= MAX_LINKS:
            return
        try:
            absolute = urljoin(self.base, href)
            scheme = urlsplit(absolute).scheme.lower()
        except ValueError:
            return
        if scheme not in ("http", "https"):
            return
        absolute = absolute.split("#", 1)[0]
        if absolute in self.seen_links or absolute.rstrip("/") == self.base.split("#", 1)[0].rstrip("/"):
            return
        self.seen_links.add(absolute)
        self.links.append((text[:120], absolute))

    # -- text --------------------------------------------------------------

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.skipping:
            return
        data = data.replace(_PRE_START, "").replace(_PRE_END, "")
        text = data if self.pre else _WS.sub(" ", data.replace("\n", " "))
        if not text:
            return
        self.out.append(text)
        if self.link is not None:
            self.link[1].append(text)

    def _newline(self) -> None:
        if self.out and not self.out[-1].endswith("\n"):
            self.out.append("\n")


_PRE_START, _PRE_END = "\x00", "\x01"


def _tidy(text: str) -> str:
    """Strip and squeeze lines, except inside <pre> blocks, which keep their layout."""
    parts: list[str] = []
    rest = text
    while _PRE_START in rest:
        before, _, after = rest.partition(_PRE_START)
        pre, _, rest = after.partition(_PRE_END)
        parts.append(_tidy_flow(before))
        parts.append("\n".join(ln.rstrip() for ln in pre.strip("\n").split("\n")))
    parts.append(_tidy_flow(rest.replace(_PRE_END, "")))
    return "\n\n".join(p for p in parts if p).strip()


def _tidy_flow(text: str) -> str:
    lines = [ln.strip() for ln in text.split("\n")]
    out: list[str] = []
    blank = False
    for ln in lines:
        if ln in ("", "-", "|", "- |"):
            if out and not blank:
                out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def extract(markup: str, base_url: str) -> Page:
    p = _Extractor(base_url)
    try:
        p.feed(markup)
        p.close()
    except (AssertionError, ValueError):
        pass  # keep what was read before the parser gave up
    title = " ".join(html.unescape("".join(p.title_parts)).split())[:300]
    return Page(title=title, text=_tidy("".join(p.out)), links=p.links)


_CHARSET_META = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]{1,40})""", re.IGNORECASE)


def sniff_charset(head: bytes) -> str | None:
    m = _CHARSET_META.search(head[:4096])
    return m.group(1).decode("ascii", "replace") if m else None
