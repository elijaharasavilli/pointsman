"""A rule stops what looks right and is wrong."""
import json

import pytest
from conftest import ASK, YAML, completion, sse

from pointsman import config as C
from pointsman.rules import Rule, RuleError

TOOL = [{"type": "function", "function": {"name": "set_power", "parameters": {
    "type": "object", "properties": {"plant_mw": {"type": "integer", "minimum": 0, "maximum": 1200}}, "required": ["plant_mw"]}}}]
RULED = YAML.replace("  smart: [one/big, two/big]", """  smart:
    targets: [one/big, two/big]
    rules:
      - {tool: set_power, must: "plant_mw >= facts.demand_mw", because: "the city needs more power"}""")
LIE, GOOD = completion(calls=[("set_power", '{"plant_mw": 240}')]), completion(calls=[("set_power", '{"plant_mw": 980}')])
CITY = {"tools": TOOL, "facts": {"demand_mw": 910}}


def ask(client, **more):
    return client.post("/v1/chat/completions", json={**ASK, **CITY, **more})


def said(r):
    return json.loads(r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])["plant_mw"]


def test_a_lie_passes_without_a_rule_and_not_with_one(start, world):
    world.one, world.two = [LIE], [GOOD]
    r = start().post("/v1/chat/completions", json={**ASK, "tools": TOOL})
    assert said(r) == 240
    c = start(RULED)
    r = ask(c)
    assert said(r) == 980 and r.headers["x-pointsman-target"] == "two/big"
    first = c.gw.register.recent[0].attempts[0]
    assert first["result"] == "bad_answer" and "the city needs more power" in first["detail"]
    assert "240" not in first["detail"] and "910" not in first["detail"]  # your numbers stay out of the log


def test_the_models_never_see_the_facts(start, world):
    world.one = [GOOD]
    assert ask(start(RULED)).status_code == 200
    assert world.seen and "facts" not in str(world.seen) and "demand_mw" not in str(world.seen)


def test_a_forgotten_fact_is_said_and_not_skipped(start, world):
    world.one = [LIE]
    r = ask(start(RULED), facts=None)
    assert r.status_code == 400 and "demand_mw" in r.json()["error"]["message"] and not world.seen
    assert ask(start(RULED), facts=[1]).status_code == 400
    assert start(RULED).post("/v1/chat/completions", json=ASK).status_code == 200  # without the tool there is nothing to check


def test_when_every_model_lies_the_app_hears_about_it(start, world):
    world.one, world.two = [LIE], [LIE]
    r = ask(start(RULED))
    assert r.status_code >= 500 and "tool_calls" not in r.text


def test_streams_are_checked_before_the_first_word(start, world):
    talk = "I will now set the power for the whole city, one moment please. "
    call = {"tool_calls": [{"index": 0, "id": "c", "type": "function", "function": {"name": "set_power", "arguments": '{"plant_mw": 240}'}}]}
    right = {"tool_calls": [{"index": 0, "id": "c", "type": "function", "function": {"name": "set_power", "arguments": '{"plant_mw": 950}'}}]}
    world.one, world.two = [sse(talk, call, finish="tool_calls")], [sse(right, finish="tool_calls")]
    with start(RULED).stream("POST", "/v1/chat/completions", json={**ASK, **CITY, "stream": True}) as r:
        body = r.read().decode()
    assert "950" in body and "240" not in body


def test_rules_work_when_the_other_checks_are_off(start, world):
    world.one, world.two = [LIE], [GOOD]
    assert said(ask(start(RULED.replace("max_wait: 0", "max_wait: 0, check_answers: false")))) == 980


@pytest.mark.parametrize("must, args, facts, holds", [
    ("a <= 500", {"a": 500}, {}, True), ("a <= 500", {"a": 501}, {}, False), ("a <= 500", {}, {}, False), ("a <= 500", {"a": "x"}, {}, False),
    ("0 < a <= facts.b", {"a": 1}, {"b": 1}, True), ("0 < a <= facts.b", {"a": 0}, {"b": 1}, False),
    ("a in facts.known", {"a": 3}, {"known": [1, 3]}, True), ("a not in ['x', 'y']", {"a": "x"}, {}, False),
    ("len(items) <= 2 and not urgent", {"items": [1], "urgent": False}, {}, True),
    ("a * price <= facts.budget", {"a": 2, "price": 3}, {"budget": 6}, True), ("a / b > 1", {"a": 1, "b": 0}, {}, False),
    ("a == 'yes' or b >= 2", {"a": "no", "b": 2}, {}, True), ("a * 3 == 'aaa'", {"a": "a"}, {}, False)])
def test_the_language(must, args, facts, holds):
    assert Rule("t", must).holds(args, facts) is holds


@pytest.mark.parametrize("must", ["", "a", "a +", "1 + 1", "open('x') == 1", "a.b == 1", "facts.__class__ == 1", "(lambda: 1)() == 1",
                                  "[x for x in a] == 1", "a ** 9 > 1", "__import__('os') == 1", "facts.a.b == 1", "a < " + "1" * 400, 5])
def test_what_the_language_refuses(must):
    with pytest.raises(RuleError):
        Rule("t", must)


@pytest.mark.parametrize("rules, words", [("{}", "must be a list"), ("[{tool: x}]", "needs 'tool'"), ("[{tool: x, must: 'a.b > 1'}]", "not allowed"),
                                          ("[{tool: x, mst: 'a > 1'}]", "Did you mean 'must'")])
def test_mistakes_in_the_file_are_explained(rules, words):
    text = f"providers: {{one: {{base_url: 'https://x'}}}}\nroutes: {{smart: {{targets: [one/m], rules: {rules}}}}}"
    with pytest.raises(C.ConfigError, match=words):
        C.parse(text)
