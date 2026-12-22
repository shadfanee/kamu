from __future__ import annotations

from pathlib import Path

import pytest

from kamu.config.load import ConfigError, check_policy_against_config, load_config, load_policy
from kamu.config.policy import Policy, Tier, model_name, qualified_name

from .conftest import EXAMPLES


def test_example_policy() -> None:
    p = load_policy(EXAMPLES / "policy.example.toml")
    assert p.tier_of("mail.list_accounts") is Tier.READ
    assert p.tier_of("kamu.draft_reply") is Tier.DRAFT
    assert p.tier_of("mail.send_message") is Tier.NEVER
    assert p.toolset("default")[:3] == ("mail.list_accounts", "mail.recent_messages", "kamu.draft_reply")
    assert p.tools["mail.recent_messages"].max_result_chars == 8000
    assert p.tools["mail.recent_messages"].private
    assert p.tools["web.fetch"].egress and p.tools["web.fetch"].url_argument == "url"
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    assert check_policy_against_config(cfg, p) == []


def test_unknown_tool_is_never() -> None:
    p = Policy()
    assert p.tier_of("anything.at_all") is Tier.NEVER
    assert p.toolset("default") == ()


def test_default_toolset_without_table() -> None:
    p = Policy.model_validate({"tools": {"a.x": {"tier": "read"}, "a.y": {"tier": "never"}, "a.z": {"tier": "act"}}})
    assert p.toolset("default") == ("a.x", "a.z")
    assert p.toolset("other") == ()


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        ({"tools": {"noserver": {"tier": "read"}}}, "qualified name"),
        ({"tools": {"a.x": {"tier": "sometimes"}}}, "Input should be"),
        ({"tools": {"a.x": {"tier": "read"}}, "toolsets": {"default": ["a.y"]}}, "no policy entry"),
        ({"tools": {"a.x": {"tier": "never"}}, "toolsets": {"default": ["a.x"]}}, "which is Never"),
        ({"version": 2}, "only policy version 1"),
        ({"tools": {"a.x": {"tier": "read", "extra": 1}}}, "Extra inputs"),
    ],
)
def test_policy_rejections(tmp_path: Path, data: dict[str, object], fragment: str) -> None:
    import tomllib  # noqa: F401  (data written as TOML below)

    from pydantic import ValidationError

    with pytest.raises(ValidationError) as e:
        Policy.model_validate(data)
    assert fragment in str(e.value)


def test_policy_file_error(tmp_path: Path) -> None:
    f = tmp_path / "p.toml"
    f.write_text('[tools."bad"]\ntier="read"\n')
    with pytest.raises(ConfigError) as e:
        load_policy(f)
    assert "qualified name" in e.value.problems[0]


def test_policy_names_unknown_server() -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    p = Policy.model_validate({"tools": {"notes.read": {"tier": "read"}, "notes.write": {"tier": "never"}}})
    problems = check_policy_against_config(cfg, p)
    assert problems == ["policy tool 'notes.read': no MCP server named 'notes' in kamu.toml"]


def test_model_names_roundtrip() -> None:
    assert model_name("mail.list_accounts") == "mail__list_accounts"
    assert qualified_name("mail__list_accounts") == "mail.list_accounts"
    assert qualified_name("list_accounts") is None
    assert qualified_name("__x") is None
    assert qualified_name("Mail__x") is None


def test_draft_tier_only_for_builtins() -> None:
    cfg = load_config(EXAMPLES / "kamu.example.toml")
    p = Policy.model_validate({"tools": {"mail.list_accounts": {"tier": "draft"}, "kamu.nope": {"tier": "read"}}})
    problems = check_policy_against_config(cfg, p)
    assert any("only built-in tools can be Draft" in x for x in problems)
    assert any("no such built-in tool" in x for x in problems)
