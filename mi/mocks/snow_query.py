"""A subset of ServiceNow encoded-query syntax, enough for the MI platform.

Supported: field=value, !=, >, >=, <, <=, IN a,b, NOT IN, LIKE, STARTSWITH, ISEMPTY, ISNOTEMPTY,
'^' (AND), '^OR' (OR with previous term), '^NQ' (new query: OR of whole groups), ORDERBY<field>, ORDERBYDESC<field>.
"""
from __future__ import annotations

import re
from typing import Any, Callable



def _cmp_val(a: Any, b: str) -> tuple[Any, Any]:
    try:
        return float(a), float(b)
    except (TypeError, ValueError):
        return str(a or ""), b


_TERM = re.compile(r"^([a-z0-9_.]+?)(NOT IN|ISNOTEMPTY|ISEMPTY|STARTSWITH|LIKE|IN|!=|>=|<=|>|<|=)(.*)$")


def _term(term: str) -> Callable[[dict], bool]:
    m = _TERM.match(term)
    if not m:
        return lambda r: True
    field, op, value = m.groups()
    if op == "ISEMPTY":
        return lambda r: not r.get(field)
    if op == "ISNOTEMPTY":
        return lambda r: bool(r.get(field))
    if op == "IN":
        vals = set(value.split(","))
        return lambda r: str(r.get(field, "")) in vals
    if op == "NOT IN":
        vals = set(value.split(","))
        return lambda r: str(r.get(field, "")) not in vals
    if op == "LIKE":
        return lambda r: value.lower() in str(r.get(field, "")).lower()
    if op == "STARTSWITH":
        return lambda r: str(r.get(field, "")).startswith(value)
    if op == "=":
        return lambda r: str(r.get(field, "")) == value
    if op == "!=":
        return lambda r: str(r.get(field, "")) != value

    def cmp(r: dict) -> bool:
        x, y = _cmp_val(r.get(field), value)
        if type(x) is not type(y):
            x, y = str(x), str(y)
        return {">": x > y, ">=": x >= y, "<": x < y, "<=": x <= y}[op]
    return cmp


def apply(rows: list[dict], query: str) -> list[dict]:
    if not query:
        return rows
    groups: list[list[Callable[[dict], bool]]] = []   # OR groups of AND terms
    order: list[tuple[str, bool]] = []
    current: list[Callable[[dict], bool]] = []
    for raw in re.split(r"\^(?=OR|ORDERBY|[A-Za-z_])", query):
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith("ORDERBYDESC"):
            order.append((raw[11:], True))
        elif raw.startswith("ORDERBY"):
            order.append((raw[7:], False))
        elif raw.startswith("NQ"):
            groups.append(current)
            current = [_term(raw[2:])]
        elif raw.startswith("OR") and current:
            # 'a^ORb': the last AND term becomes (last OR b)
            prev = current.pop()
            alt = _term(raw[2:])
            current.append(lambda r, p=prev, a=alt: p(r) or a(r))
        else:
            current.append(_term(raw))
    groups.append(current)
    out = [r for r in rows if any(all(t(r) for t in g) for g in groups)]
    for field, desc in reversed(order):
        out.sort(key=lambda r: str(r.get(field, "")), reverse=desc)
    return out


def priority(impact: Any, urgency: Any) -> str:
    """ServiceNow default priority lookup."""
    i, u = int(impact or 3), int(urgency or 3)
    return str({2: 1, 3: 2, 4: 3, 5: 4, 6: 5}[i + u])
