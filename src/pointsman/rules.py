"""Rules of your app that no gateway can guess: "make at least as much power as the city needs".

A lie that looks normal passes every check of form: 240 megawatts is a valid number. Only the app knows that the city
needs 910. So a route can hold rules about tool arguments, and the app sends the facts with the call:

    routes:
      smart:
        targets: [groq/YOUR-MODEL, gemini/YOUR-MODEL]
        rules:
          - {tool: set_power, must: "plant_mw >= facts.demand_mw", because: "the city needs more power"}

    client.chat.completions.create(model="smart", ..., extra_body={"facts": {"demand_mw": 910}})

An answer that breaks a rule never reaches the app: the next model is asked. The language is tiny on purpose. It compares
and counts, it can't call anything, open anything or loop.
"""

from __future__ import annotations

import ast
import json
import operator
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .failures import Failure

COMPARE: dict[type, Callable[[Any, Any], Any]] = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
MATHS: dict[type, Callable[[Any, Any], Any]] = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
CALLS: dict[str, Callable[..., Any]] = {"len": len, "min": min, "max": max, "abs": abs, "sum": sum}
LONGEST = 300  # characters of one rule


class RuleError(ValueError):
    """The rule itself is written wrong."""


class NoFact(KeyError):
    """The rule needs a fact the app did not send."""


@dataclass
class Rule:
    tool: str
    must: str
    because: str = ""
    tree: ast.expr = field(init=False, repr=False, compare=False)
    facts: set[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.tree = _parse(self.must)
        self.facts = {n.attr for n in ast.walk(self.tree)
                      if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "facts"}

    def holds(self, args: dict[str, Any], facts: dict[str, Any]) -> bool:
        """An argument that is missing or of a strange type breaks the rule. It never crashes the gateway."""
        try:
            return bool(_value(self.tree, args, facts))
        except NoFact:
            raise
        except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
            return False


def _parse(text: str) -> ast.expr:
    if not isinstance(text, str) or not text.strip() or len(text) > LONGEST:
        raise RuleError(f"write the rule as one comparison, at most {LONGEST} characters")
    try:
        tree = ast.parse(text.strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        raise RuleError(f"can't read the rule {text!r}. Example: amount <= facts.balance") from None
    _allow(tree)
    if not isinstance(tree, (ast.Compare, ast.BoolOp, ast.UnaryOp)):
        raise RuleError(f"{text!r} compares nothing. Example: amount <= 500")
    return tree


def _allow(n: ast.AST) -> None:
    """Only these forms exist in the language. Everything else is refused when the file is read, not later."""
    ok = (isinstance(n, ast.Constant) and isinstance(n.value, (int, float, str, bool, type(None)))
          or isinstance(n, ast.Name)
          or isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "facts" and not n.attr.startswith("_")
          or isinstance(n, ast.Compare) and all(type(o) in COMPARE for o in n.ops)
          or isinstance(n, (ast.BoolOp, ast.List, ast.Tuple))
          or isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.Not, ast.USub))
          or isinstance(n, ast.BinOp) and type(n.op) in MATHS
          or isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in CALLS and not n.keywords)
    if not ok:
        raise RuleError(f"'{ast.unparse(n)}' is not allowed in a rule. You can use the tool's arguments, facts.NAME, numbers, text, "
                        f"lists, + - * /, comparisons, and, or, not, {', '.join(CALLS)}")
    parts = n.args if isinstance(n, ast.Call) else [] if isinstance(n, ast.Attribute) else ast.iter_child_nodes(n)  # type: ignore[attr-defined]
    for child in parts:
        if isinstance(child, ast.expr):
            _allow(child)


def _name(n: ast.AST, args: dict[str, Any], facts: dict[str, Any]) -> Any:
    if isinstance(n, ast.Attribute):
        if n.attr not in facts:
            raise NoFact(n.attr)
        return facts[n.attr]
    return args[n.id]  # type: ignore[attr-defined]


def _compare(n: ast.Compare, args: dict[str, Any], facts: dict[str, Any]) -> bool:
    left = _value(n.left, args, facts)
    for op, side in zip(n.ops, n.comparators, strict=True):
        right = _value(side, args, facts)
        if not COMPARE[type(op)](left, right):
            return False
        left = right
    return True


def _value(n: ast.AST, args: dict[str, Any], facts: dict[str, Any]) -> Any:
    def of(x: ast.AST) -> Any:
        return _value(x, args, facts)
    if isinstance(n, ast.Constant):
        return n.value
    if isinstance(n, (ast.Name, ast.Attribute)):
        return _name(n, args, facts)
    if isinstance(n, ast.Compare):
        return _compare(n, args, facts)
    if isinstance(n, ast.BoolOp):
        return (all if isinstance(n.op, ast.And) else any)(of(v) for v in n.values)
    if isinstance(n, ast.UnaryOp):
        return not of(n.operand) if isinstance(n.op, ast.Not) else -of(n.operand)
    if isinstance(n, ast.BinOp):
        return MATHS[type(n.op)](_number(of(n.left)), _number(of(n.right)))
    if isinstance(n, ast.Call):
        return CALLS[n.func.id](*[of(a) for a in n.args])  # type: ignore[attr-defined]
    return [of(e) for e in n.elts]  # type: ignore[attr-defined]


def _number(v: Any) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TypeError("not a number")  # "a" * 10**9 must not eat the memory
    return v


# --------------------------------------------------------------------------- used by the gateway
def for_request(rules: list[Rule], request: dict[str, Any]) -> list[Rule]:
    offered = {str((t.get("function") or {}).get("name")) for t in request.get("tools") or [] if isinstance(t, dict)}
    return [r for r in rules if r.tool in offered]


def missing_facts(rules: list[Rule], facts: dict[str, Any]) -> list[str]:
    return sorted({f for r in rules for f in r.facts if f not in facts})


def check(answer: dict[str, Any], rules: list[Rule], facts: dict[str, Any]) -> None:
    """Raise Failure when a tool call breaks a rule. The numbers themselves stay out of the message."""
    for choice in answer.get("choices") or []:
        for call in (choice.get("message") or {}).get("tool_calls") or []:
            fn = call.get("function") or {}
            for rule in rules:
                if rule.tool != fn.get("name"):
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = None
                if not isinstance(args, dict) or not rule.holds(args, facts):
                    raise Failure("bad_answer", f"{rule.tool} breaks your rule: {rule.because or rule.must}")
