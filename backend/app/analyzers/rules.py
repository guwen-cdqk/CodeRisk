"""Syntax-based checks on the verified head-side source."""

import ast
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass

from app.analyzers.python_ast import _ParsedSide
from app.schemas.models import Finding, Severity, SourceLocation


@dataclass(frozen=True)
class Rule:
    rule_id: str
    category: str
    severity: Severity
    reason: str
    suggestion: str


BARE_EXCEPT = Rule(
    "PY-EXCEPT-001",
    "bare_except",
    Severity.MEDIUM,
    "A bare except also catches interrupts and other BaseException subclasses.",
    "Catch the specific exceptions this block can handle.",
)
MUTABLE_DEFAULT = Rule(
    "PY-DEFAULT-001",
    "mutable_default_argument",
    Severity.MEDIUM,
    "A mutable default is created once and can carry state across calls.",
    "Use None as the default and initialize the value inside the function.",
)
EVAL = Rule(
    "PY-EVAL-001",
    "unsafe_dynamic_execution",
    Severity.HIGH,
    "A direct eval call may execute code if its argument is untrusted.",
    "Parse the expected input format or dispatch to explicitly allowed operations.",
)
EXEC = Rule(
    "PY-EXEC-001",
    "unsafe_dynamic_execution",
    Severity.HIGH,
    "A direct exec call may execute code if its argument is untrusted.",
    "Replace dynamic execution with explicit operations for the supported input.",
)
_DYNAMIC_CALLS = {"eval": EVAL, "exec": EXEC}
_MUTABLE_CALLS = {"list", "dict", "set", "bytearray"}
_MUTABLE_NODES = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)


def _is_mutable_default(node: ast.expr) -> bool:
    return isinstance(node, _MUTABLE_NODES) or (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _MUTABLE_CALLS
    )


def _matches(side: _ParsedSide) -> Iterator[tuple[Rule, int, int]]:
    for node in ast.walk(side.tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            # A bare handler can only span multiple header lines via explicit joins.
            line = node.lineno
            end = line
            while end < len(side.lines) and side.lines[end - 1].endswith("\\"):
                end += 1
            yield BARE_EXCEPT, line, end
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None and _is_mutable_default(default):
                    yield MUTABLE_DEFAULT, default.lineno, default.end_lineno or default.lineno
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            rule = _DYNAMIC_CALLS.get(node.func.id)
            if rule is not None:
                yield rule, node.lineno, node.end_lineno or node.lineno


def find_static_issues(side: _ParsedSide) -> Iterator[Finding]:
    """Report only constructs whose AST range intersects a new changed line."""
    if side.side != "new":
        return
    for rule, start, end in _matches(side):
        index = bisect_left(side.changed_lines, start)
        if index == len(side.changed_lines) or side.changed_lines[index] > end:
            continue

        # Use a bounded literal excerpt from inside the location. The first line
        # identifies the construct even when a changed line is a later argument.
        evidence = "\n".join(side.lines[start - 1 : min(end, start + 2)]).strip()[:400]
        yield Finding(
            category=rule.category,
            severity=rule.severity,
            location=SourceLocation(path=side.path, side="new", start_line=start, end_line=end),
            reason=rule.reason,
            evidence=evidence,
            suggestion=rule.suggestion,
            source="static",
            rule_id=rule.rule_id,
        )
