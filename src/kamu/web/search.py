"""web.search through an official search API, with a daily quota and a short cache.

Providers (``web.search_provider``):

* ``tavily``: works without an account (Tavily's keyless mode, rate-limited per
  IP address); a free API key raises the limits.
* ``brave``: Brave Search API; needs a key.
* ``searxng``: the user's own SearXNG on this machine, which asks several search
  engines; no account.

Only the query (and, for the APIs, a result count) leaves the machine. Results are cached in
memory for a few minutes (not on disk), so repeated questions don't spend the
quota or run into rate limits. Failures are never cached.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from kamu.web.net import BlockedAddress

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
TAVILY_URL = "https://api.tavily.com/search"
# The client is pinned to web.searxng_address; this name is never looked up.
SEARXNG_URL = "http://searxng.internal/search"
MAX_QUERY_CHARS = 400
CACHE_SECONDS = 20 * 60
CACHE_ENTRIES = 200
_TAGS = re.compile(r"<[^>]{0,200}>")

Provider = Literal["tavily", "brave", "searxng"]


class SearchError(Exception):
    """A search failed; the message is safe to show to the model."""


@dataclass
class Result:
    title: str
    url: str
    snippet: str
    age: str = ""


def _clean(text: object, limit: int) -> str:
    s = html.unescape(_TAGS.sub("", str(text or "")))
    return " ".join(s.split())[:limit]


def clean_query(query: str) -> str:
    q = " ".join(query.split())
    if not q:
        raise SearchError("the search query is empty")
    if len(q) > MAX_QUERY_CHARS:
        raise SearchError(f"the search query is too long (max {MAX_QUERY_CHARS} characters)")
    return q


class DailyQuota:
    """Counts searches per UTC day in a small file, so a restart doesn't reset it."""

    def __init__(self, path: Path | None, limit: int) -> None:
        self.path = path
        self.limit = limit
        self.day = ""
        self.count = 0
        self._load()

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.day, self.count = str(data["day"]), int(data["count"])
        except (OSError, ValueError, KeyError, TypeError):
            self.day, self.count = "", 0

    def _save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"day": self.day, "count": self.count}), encoding="utf-8")
        os.replace(tmp, self.path)

    def take(self) -> bool:
        today = self._today()
        if self.day != today:
            self.day, self.count = today, 0
        if self.count >= self.limit:
            return False
        self.count += 1
        self._save()
        return True


# ---- providers -------------------------------------------------------------------------


def _http_error(resp: httpx.Response, service: str) -> SearchError:
    if resp.status_code in (401, 403):
        return SearchError(f"{service} rejected the API key")
    if resp.status_code == 429:
        wait = resp.headers.get("retry-after", "")
        minutes = f" in about {max(1, round(int(wait) / 60))} minutes" if wait.isdigit() else " later"
        return SearchError(f"{service}'s rate limit was reached; try again{minutes}")
    if resp.status_code in (432, 433):
        return SearchError(f"{service}'s plan limit is used up")
    return SearchError(f"{service} answered HTTP {resp.status_code}")


def _json(resp: httpx.Response, service: str) -> Any:
    try:
        return resp.json()
    except ValueError as e:
        raise SearchError(f"{service} sent an unreadable answer") from e


def _results(items: Any, count: int, title: str, snippet: str, age: tuple[str, ...]) -> list[Result]:
    out: list[Result] = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "")
        if not re.match(r"https?://[^/?#\s]", url):  # a web address, with a host
            continue
        out.append(
            Result(
                title=_clean(it.get(title), 200),
                url=url[:2048],
                snippet=_clean(it.get(snippet), 400),
                age=next((_clean(it.get(a), 40) for a in age if it.get(a)), ""),
            )
        )
        if len(out) >= count:
            break
    return out


async def brave_search(client: httpx.AsyncClient, key: str | None, query: str, count: int) -> list[Result]:
    if not key:
        raise SearchError("Brave Search needs an API key (web.search_credential)")
    resp = await client.get(
        BRAVE_URL,
        params={"q": query, "count": count, "text_decorations": "false", "result_filter": "web"},
        headers={"Accept": "application/json", "X-Subscription-Token": key},
    )
    if resp.status_code >= 400:
        raise _http_error(resp, "Brave Search")
    data = _json(resp, "Brave Search")
    items = ((data or {}).get("web") or {}).get("results") if isinstance(data, dict) else None
    return _results(items, count, "title", "description", ("age", "page_age"))


async def tavily_search(client: httpx.AsyncClient, key: str | None, query: str, count: int) -> list[Result]:
    # Without a key, Tavily's documented keyless mode; with one, the account's limits.
    auth = {"Authorization": f"Bearer {key}"} if key else {"X-Tavily-Access-Mode": "keyless"}
    resp = await client.post(
        TAVILY_URL,
        json={
            "query": query,
            "max_results": count,
            "search_depth": "basic",
            # Raw results only: no AI-written answer, no page bodies, no images.
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        },
        headers={"Accept": "application/json", **auth},
    )
    if resp.status_code >= 400:
        # Tavily's error text is not passed on: it may carry sign-up or payment
        # instructions meant for agents.
        raise _http_error(resp, "Tavily")
    data = _json(resp, "Tavily")
    items = data.get("results") if isinstance(data, dict) else None
    return _results(items, count, "title", "content", ("published_date",))


async def searxng_search(client: httpx.AsyncClient, key: str | None, query: str, count: int) -> list[Result]:
    # A query can start with SearXNG's own commands ("!engine", ":lang"): keep them plain text.
    plain = " ".join(w.lstrip("!:") if w[0] in "!:" else w for w in query.split()).strip()
    if not plain:
        raise SearchError("the search query is empty")
    resp = await client.get(SEARXNG_URL, params={"q": plain, "format": "json"}, headers={"Accept": "application/json"})
    if resp.status_code == 403:
        raise SearchError("SearXNG refused the search; its settings must allow the json format")
    if resp.status_code >= 400:
        raise _http_error(resp, "SearXNG")
    data = _json(resp, "SearXNG")
    if not isinstance(data, dict):
        raise SearchError("SearXNG sent an unreadable answer")
    results = _results(data.get("results"), count, "title", "content", ("publishedDate",))
    if not results and data.get("unresponsive_engines"):
        raise SearchError("the search engines are refusing searches for now; try again in a while")
    return results


SearchFn = Callable[[httpx.AsyncClient, str | None, str, int], Awaitable[list[Result]]]
PROVIDERS: dict[str, SearchFn] = {"tavily": tavily_search, "brave": brave_search, "searxng": searxng_search}


class Searcher:
    """One provider, the daily quota and an in-memory cache of recent results."""

    def __init__(
        self,
        provider: str,
        key: str | None,
        quota: DailyQuota,
        cache_seconds: float = CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if provider not in PROVIDERS:
            raise ValueError(f"unknown search provider {provider!r}")
        self.provider = provider
        self._fn = PROVIDERS[provider]
        self._key = key
        self.quota = quota
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._cache: dict[tuple[str, int], tuple[float, list[Result]]] = {}

    async def search(self, client: httpx.AsyncClient, query: str, count: int) -> list[Result]:
        q = clean_query(query)
        ck = (q.casefold(), count)
        hit = self._cache.get(ck)
        if hit is not None and self.clock() - hit[0] < self.cache_seconds:
            return hit[1]
        if not self.quota.take():
            raise SearchError(f"the daily search limit ({self.quota.limit}) is used up; try again tomorrow")
        try:
            results = await self._fn(client, self._key, q, count)
        except BlockedAddress as e:
            raise SearchError(str(e)) from e
        except httpx.HTTPError as e:
            raise SearchError(f"the search service could not be reached ({type(e).__name__})") from e
        if self.cache_seconds > 0:
            if len(self._cache) >= CACHE_ENTRIES:
                self._cache.pop(next(iter(self._cache)))
            self._cache[ck] = (self.clock(), results)
        return results


def format_results(query: str, results: list[Result]) -> str:
    if not results:
        return f"No results for: {query}"
    lines = [f"Search results for: {query}", ""]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r.title or '(no title)'}")
        lines.append(f"   {r.url}")
        if r.snippet:
            lines.append(f"   {r.snippet}" + (f" ({r.age})" if r.age else ""))
        lines.append("")
    return "\n".join(lines).rstrip()
