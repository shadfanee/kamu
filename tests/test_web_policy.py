"""Egress policy, URL provenance, conversation labels, [web]/[locale] config, built-in time tools."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from kamu.config.load import check_policy_against_config
from kamu.config.policy import Policy, ToolRule
from kamu.config.schema import KamuConfig, Locale
from kamu.policy.engine import Verdict, decide
from kamu.policy.urls import extract_urls, extract_user_urls, normalize, url_hash
from kamu.render.renderer import render_bundle
from kamu.store.state import StateStore
from kamu.tools.base import ToolSpec
from kamu.tools.builtin import BuiltinProvider, today_note

# ---- policy rules and the engine ------------------------------------------------------


def test_rule_validation() -> None:
    with pytest.raises(ValidationError, match="only for egress"):
        ToolRule(tier="read", url_argument="url")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="not a valid argument name"):
        ToolRule(tier="read", egress=True, url_argument="bad name")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="Draft"):
        ToolRule(tier="draft", egress=True)  # type: ignore[arg-type]


POLICY = Policy.model_validate(
    {
        "tools": {
            "mail.read": {"tier": "read", "private": True},
            "mail.flag": {"tier": "act"},
            "web.search": {"tier": "read", "egress": True},
            "web.fetch": {"tier": "read", "egress": True, "url_argument": "url"},
        }
    }
)


def _spec(q: str) -> ToolSpec:
    server, _, name = q.partition(".")
    return ToolSpec(server, name, "", {"type": "object"}, True, "mcp")


def _decide(q: str, args: str, *, private: bool = False, known: set[str] | None = None) -> Any:
    return decide(
        policy=POLICY,
        qualified=q,
        spec=_spec(q),
        offered={q},
        raw_arguments=args,
        stopped=False,
        tainted=True,
        private=private,
        url_known=lambda u: url_hash(u) in {url_hash(k) for k in (known or set())},
    )


def test_egress_runs_in_a_plain_conversation() -> None:
    d = _decide("web.search", '{"query": "weather"}')
    assert d.verdict is Verdict.RUN and d.escalated is None


def test_egress_asks_in_a_private_conversation() -> None:
    d = _decide("web.search", '{"query": "weather"}', private=True)
    assert d.verdict is Verdict.NEEDS_APPROVAL
    assert d.escalated is not None and "private data" in d.escalated
    # Non-egress tools are unaffected by the private label.
    assert _decide("mail.read", "{}", private=True).verdict is Verdict.RUN


def test_fetch_provenance() -> None:
    known = {"https://a.example/page"}
    assert _decide("web.fetch", '{"url": "https://A.example:443/page#top"}', known=known).verdict is Verdict.RUN
    d = _decide("web.fetch", '{"url": "https://a.example/page?d=secret"}', known=known)
    assert d.verdict is Verdict.NEEDS_APPROVAL and "did not come from you" in (d.escalated or "")
    assert _decide("web.fetch", '{"url": 5}', known=known).verdict is Verdict.NEEDS_APPROVAL
    # Private beats provenance.
    assert _decide("web.fetch", '{"url": "https://a.example/page"}', private=True, known=known).escalated


def test_act_is_unchanged() -> None:
    d = _decide("mail.flag", "{}")
    assert d.verdict is Verdict.NEEDS_APPROVAL and d.escalated is None


# ---- URLs ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("HTTPS://Example.COM", "https://example.com/"),
        ("https://example.com:443/a?b=1#c", "https://example.com/a?b=1"),
        ("http://example.com:8000/x", "http://example.com:8000/x"),
        ("https://bücher.example/", "https://xn--bcher-kva.example/"),
        ("ftp://example.com/", None),
        ("https://user:pw@example.com/", None),
        ("javascript:alert(1)", None),
    ],
)
def test_normalize(raw: str, norm: str | None) -> None:
    assert normalize(raw) == norm


def test_extract_urls() -> None:
    text = 'See https://a.example/x, and (https://b.example/y). "https://c.example/z" https://en.wikipedia.org/wiki/Foo_(bar).'
    assert extract_urls(text) == [
        "https://a.example/x",
        "https://b.example/y",
        "https://c.example/z",
        "https://en.wikipedia.org/wiki/Foo_(bar)",
    ]


def test_extract_user_urls_includes_bare_hosts() -> None:
    urls = extract_user_urls("open bbc.com/news and also https://x.example/a, not me@mail.example or 1.2.3.4")
    assert "https://x.example/a" in urls
    assert "https://bbc.com/news" in urls and "http://bbc.com/news" in urls
    assert not any("mail.example" in u for u in urls)
    assert not any("1.2.3.4" in u for u in urls)


# ---- conversation labels ------------------------------------------------------------------


def test_state_labels_and_urls(tmp_path: Path) -> None:
    st = StateStore(tmp_path / "s.db")
    assert not st.is_private("c")
    st.mark_private("c")
    assert st.is_private("c") and not st.is_tainted("c")
    h = url_hash("https://a.example/")
    assert h is not None
    st.add_url_hashes("c", [h])
    assert st.knows_url_hash("c", h) and not st.knows_url_hash("other", h)


def test_state_migrates_an_old_database(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "s.db")
    db.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, created REAL, updated REAL, tainted INTEGER)")
    db.execute("INSERT INTO conversations VALUES ('old', 1, 1, 1)")
    db.commit()
    db.close()
    st = StateStore(tmp_path / "s.db")
    assert st.is_tainted("old") and not st.is_private("old")
    st.mark_private("old")
    assert st.is_private("old")


# ---- config and rendering -------------------------------------------------------------------


def _cfg(**extra: Any) -> KamuConfig:
    data: dict[str, Any] = {"model": {"backend": "openai", "base_url": "http://127.0.0.1:9000"}}
    data.update(extra)
    return KamuConfig.model_validate(data)


def test_web_config_validation() -> None:
    with pytest.raises(ValidationError, match="'web' is the name"):
        _cfg(web={"enabled": True}, mcp=[{"name": "web", "url": "http://127.0.0.1:7000/mcp"}])
    with pytest.raises(ValidationError, match="its own user"):
        _cfg(web={"enabled": True, "user": "agent"})
    with pytest.raises(ValidationError, match=r"needs web\.search_credential"):
        _cfg(web={"search_provider": "brave"})
    with pytest.raises(ValidationError, match="not an IP"):
        _cfg(web={"dns_servers": ["resolver.local"]})
    with pytest.raises(ValidationError, match="unknown time zone"):
        _cfg(locale={"timezone": "Mars/Base"})
    with pytest.raises(ValidationError, match="approval_wait"):
        _cfg(gateway={"approval_wait": 400, "approval_ttl": 300})
    cfg = _cfg(web={"enabled": True})
    web = cfg.web_mcp
    assert web is not None and web.uds == "/run/kamu-web/web.sock" and web.untrusted
    assert [m.name for m in cfg.mcp_servers] == ["web"]
    assert cfg.all_units[-2:] == ("kamu-web.socket", "kamu-web.service")


def test_render_web_units_and_firewall() -> None:
    files = {f.path: f.content for f in render_bundle(_cfg(web={"enabled": True}))}
    svc = files["/etc/systemd/system/kamu-web.service"]
    assert "User=web" in svc
    assert "--search-provider tavily --max-results" in svc  # keyless: no credential
    assert "LoadCredentialEncrypted" not in svc
    keyed = {
        f.path: f.content
        for f in render_bundle(
            _cfg(web={"enabled": True, "search_provider": "brave", "search_credential": "brave-key"})
        )
    }
    ksvc = keyed["/etc/systemd/system/kamu-web.service"]
    assert "--search-provider brave --search-credential brave-key" in ksvc
    assert "LoadCredentialEncrypted=brave-key:/etc/credstore.encrypted/brave-key" in ksvc
    assert "IPAddressAllow=127.0.0.53/32" in svc and "IPAddressDeny=localhost link-local" in svc
    assert "InaccessiblePaths=-/etc/kamu -/var/lib/kamu" in svc
    sock = files["/etc/systemd/system/kamu-web.socket"]
    assert "SocketUser=web" in sock and "SocketGroup=agent" in sock and "SocketMode=0660" in sock
    nft = files["/etc/kamu/nftables-kamu.nft"]
    assert 'meta skuid "web" ip daddr { 127.0.0.53 } meta l4proto { tcp, udp } th dport 53 accept' in nft
    assert 'meta skuid "web" tcp dport { 80, 443 } accept' in nft
    assert nft.index('skuid "web" ip daddr { 0.0.0.0/8') < nft.index('skuid "web" tcp dport { 80, 443 }')
    assert "Wants=kamu-web.socket" in files["/etc/systemd/system/kamu.service"]
    # Off by default: nothing web-related is rendered.
    plain = {f.path: f.content for f in render_bundle(_cfg())}
    assert "/etc/systemd/system/kamu-web.service" not in plain
    assert "web" not in plain["/etc/kamu/nftables-kamu.nft"].split("table inet kamu {", 1)[1]


def test_searxng_config() -> None:
    with pytest.raises(ValidationError, match=r"needs web\.searxng_address"):
        _cfg(web={"search_provider": "searxng"})
    with pytest.raises(ValidationError, match="takes no web"):
        _cfg(web={"search_provider": "searxng", "searxng_address": "127.0.0.80:8888", "search_credential": "k"})
    for bad in ("127.0.0.1:8888", "127.0.0.53:8888", "192.0.2.5:8888", "8.8.8.8:8888", "0.0.0.0:8888", "[::1]:8888"):
        with pytest.raises(ValidationError, match="used by nothing else"):
            _cfg(web={"search_provider": "searxng", "searxng_address": bad})


def test_render_searxng_opens_one_address_and_port() -> None:
    web = {"enabled": True, "search_provider": "searxng", "searxng_address": "127.0.0.80:8888"}
    files = {f.path: f.content for f in render_bundle(_cfg(web=web))}
    svc = files["/etc/systemd/system/kamu-web.service"]
    assert "--search-provider searxng --searxng-address 127.0.0.80:8888 --max-results" in svc
    assert "\nIPAddressAllow=127.0.0.53/32 127.0.0.80/32\nIPAddressDeny=localhost" in svc
    nft = files["/etc/kamu/nftables-kamu.nft"]
    rule = 'meta skuid "web" ip daddr 127.0.0.80 tcp dport 8888 accept'
    assert nft.count("127.0.0.80") == nft.count(rule) == 1
    assert nft.index(rule) < nft.index('skuid "web" ip daddr { 0.0.0.0/8')
    # An address set for another provider opens nothing.
    off = render_bundle(_cfg(web={**web, "search_provider": "tavily"}))
    assert not any("127.0.0.80" in f.content for f in off)


def test_policy_checks_for_web() -> None:
    cfg = _cfg(web={"enabled": True}, mcp=[{"name": "mail", "url": "http://127.0.0.1:7000/mcp"}])
    problems = check_policy_against_config(
        cfg, Policy.model_validate({"tools": {"web.search": {"tier": "read"}, "mail.read": {"tier": "read"}}})
    )
    assert any("mark them egress" in p for p in problems)
    problems = check_policy_against_config(
        cfg,
        Policy.model_validate(
            {"tools": {"web.search": {"tier": "read", "egress": True}, "mail.read": {"tier": "read"}}}
        ),
    )
    assert any("marks no tool private" in p for p in problems)
    ok = Policy.model_validate(
        {
            "tools": {
                "web.search": {"tier": "read", "egress": True},
                "mail.read": {"tier": "read", "private": True},
                "kamu.current_time": {"tier": "read"},
                "kamu.location": {"tier": "read"},
            }
        }
    )
    assert check_policy_against_config(cfg, ok) == []


# ---- built-in time and location ------------------------------------------------------------

NOON_UTC = datetime(2026, 12, 21, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()


async def test_current_time() -> None:
    p = BuiltinProvider(Locale(timezone="Asia/Tokyo"), clock=lambda: NOON_UTC)
    r = await p.call("current_time", {}, 1)
    assert r.ok
    assert r.text.startswith("Monday, 21 December 2026, 21:00:00 JST (Asia/Tokyo, UTC+09:00)")
    r = await p.call("current_time", {"timezone": "Asia/Kolkata"}, 1)
    assert "17:30:00" in r.text and "UTC+05:30" in r.text
    r = await p.call("current_time", {"timezone": "Nowhere/Land"}, 1)
    assert not r.ok and "unknown time zone" in r.text


async def test_location() -> None:
    r = await BuiltinProvider(Locale(timezone="Europe/Berlin")).call("location", {}, 1)
    assert "has not set a location" in r.text and "Europe/Berlin" in r.text
    r = await BuiltinProvider(Locale(timezone="Europe/Berlin", location="Berlin, Germany")).call("location", {}, 1)
    assert r.text == "Berlin, Germany (time zone Europe/Berlin)"


def test_today_note() -> None:
    note = today_note(Locale(timezone="Pacific/Auckland", location="Wellington"), lambda: NOON_UTC, True)
    assert note == (
        "Today is Tuesday, 22 December 2026 (time zone Pacific/Auckland). The user is in Wellington. "
        "For the exact time, use kamu__current_time."
    )
