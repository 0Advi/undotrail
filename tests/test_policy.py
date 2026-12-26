from __future__ import annotations

import pytest
from pydantic import ValidationError

from undotrail.policy import MISSING, Config, PolicyError, Rule, judge, load, lookup, matches, render


def test_render_keeps_types_and_fills_text():
    ctx = {"args": {"n": 5, "who": {"name": "Ada"}}, "marker": "ut-1", "result": {"items": [{"id": 7}]}}
    assert render({"a": "{{args.n}}", "b": ["{{ args.who.name }}!", 3]}, ctx) == {"a": 5, "b": ["Ada!", 3]}
    assert render("{{result.items.0.id}}", ctx) == 7
    with pytest.raises(PolicyError):
        render("{{args.nope}}", ctx)


def test_render_optional_fallback_and_pattern():
    ctx = {"args": {"body": None}, "result": {"url": "https://github.com/o/r/issues/17"}}
    assert render("{{args.body?}} {{args.nope?}}!", ctx) == " !"
    assert render("{{result.number ?? result.url}}", ctx) == ctx["result"]["url"]
    assert render(r"{{result.number ?? result.url | /(\d+)$}}", ctx) == 17
    assert render(r"#{{ result.url | \d{2} }}", ctx) == "#17"
    with pytest.raises(PolicyError):
        render(r"{{result.url | (x+)$}}", ctx)


def test_a_value_is_not_rendered_again():
    assert render("{{args.x}}", {"args": {"x": "{{marker}}"}, "marker": "no"}) == "{{marker}}"


def test_lookup():
    assert lookup({"a": [1, {"b": None}]}, "a.1.b") is None
    assert lookup({"a": [1]}, "a.5") is MISSING


@pytest.mark.parametrize(
    ("value", "want", "result"),
    [
        (5, 5, True), (5, {"gt": 4, "lt": 6}, True), (5, {"gt": 5}, False), ("5", {"gt": 4}, None),
        ("abc", {"contains": "b"}, True), (MISSING, 5, None), (MISSING, {"not": 5}, None),
        ("a", {"in": ["a"]}, True),
        ({"gt": 1, "x": 2}, {"gt": 1, "x": 2}, True), (None, {"contains": "x"}, None),
    ],
)  # fmt: skip
def test_judge(value, want, result):
    assert judge(value, want) is result


def test_matches_needs_every_part():
    assert matches({"a": 1, "b": "xy"}, {"a": 1, "b": {"contains": "y"}})
    assert not matches({"a": 1}, {"a": 1, "b": 2})


@pytest.mark.parametrize(
    "rule",
    [
        {"verify": {"tool": "t"}},  # would always say yes
        {"send": {"x": "{{result.id}}"}},  # there is no result yet
        {"undo": {"tool": "t", "args": {"id": "{{resutl.id}}"}}},  # a typo
        {"kind": "read", "approve": True},
        {"aprove": True},
        {"redact": ["card"], "undo": {"tool": "t", "args": {"card": "{{args.card}}"}}},
        {"send": {"x": "{{args.a | (}}"}},  # not a regular expression
        {"send": {"x": "{{args a}}"}},  # not a placeholder
    ],
)
def test_bad_rules_are_refused(rule):
    with pytest.raises(ValidationError):
        Rule.model_validate(rule)


def test_rules_exact_first_then_patterns():
    c = Config.model_validate(
        {
            "servers": {"gh": {"command": "x"}},
            "tools": {"gh.get_*": {"kind": "read"}, "gh.get_paid": {"kind": "write"}},
        }
    )
    assert c.rule("gh", "get_paid", {}).kind == "write"
    assert c.rule("gh", "get_issue", {}).kind == "read"
    assert c.rule("gh", "other", {}) == Rule()


def test_load(tmp_path, monkeypatch):
    f = tmp_path / "undotrail.yaml"
    f.write_text("servers: {a: {url: 'http://x', headers: {Authorization: 'Bearer ${TOK}'}}}\njournal: j.db\n")
    with pytest.raises(PolicyError, match="TOK"):
        load(f)
    monkeypatch.setenv("TOK", "abc")
    c = load(f)
    assert c.servers["a"].headers["Authorization"] == "Bearer abc"
    assert c.journal_path == tmp_path / "j.db"
    f.write_text("servers: {a: {command: x, url: y}}")
    with pytest.raises(PolicyError, match="either"):
        load(f)
    with pytest.raises(PolicyError, match="init"):
        load(tmp_path / "none.yaml")
