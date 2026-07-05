"""Formula-field expression parsing, dependency analysis, and evaluation.

A ``formula`` field carries an expression string in
``options.formula_expression`` that references other fields by display name in
braces and combines them with arithmetic and a small set of aggregate
functions, e.g.::

    {成本} * {数量}                 # per-row scalar
    ({单价} - {折扣}) * {数量}
    =SUM({销售额})                  # whole-column aggregate, repeated per row
    SUM({销售额}) / COUNT({销售额}) # mixed

Design decisions:
  * We parse to a tiny AST and **evaluate in Python** (never ``eval``, never
    string-built SQL) — values live in the row's JSON ``data`` blob, so a pure
    Python evaluator is both safer and simpler than emitting SQL fragments.
  * A ``{name}`` reference is resolved to its ``field_NNN`` id at parse time; the
    resolved id set is the field's ``depends_on`` (used for cycle detection and
    delete-protection). Bare identifiers not followed by ``(`` are also accepted
    as field names (so ``{销售额}`` and ``销售额`` both work); an identifier
    followed by ``(`` is an aggregate function call.
  * A formula is *aggregate* iff it contains at least one aggregate node
    (SUM/AVG/COUNT/MIN/MAX). Aggregates fold a whole column to one value that is
    materialised into every row (Airtable-style); a pure aggregate therefore
    shows the same number in every row.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

AGG_FUNCS = frozenset({"SUM", "AVG", "COUNT", "MIN", "MAX"})

# token kinds: NUMBER, FIELD ({...}), IDENT, OP (+ - * / ( ) ,)
_TOKEN_RE = re.compile(
    r"""
      \s+                                   # whitespace (skipped)
    | (?P<NUMBER>\d+\.\d+|\.\d+|\d+)         # 12, 12.5, .5
    | \{(?P<FIELD>[^{}]*)\}                  # {字段名}
    | (?P<IDENT>[A-Za-z_一-鿿][\w一-鿿]*)  # SUM / bare field name
    | (?P<OP>[+\-*/(),])
    """,
    re.VERBOSE,
)


class FormulaError(ValueError):
    """Raised for any parse / resolution / evaluation problem in a formula."""


# ── tokenizer ────────────────────────────────────────────────────────────────

def _tokenize(expr: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        m = _TOKEN_RE.match(expr, pos)
        if not m or m.end() == pos:
            raise FormulaError(f"无法解析公式，位置 {pos} 附近: {expr[pos:pos + 12]!r}")
        pos = m.end()
        if m.lastgroup is None:  # pure whitespace match
            continue
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "FIELD":
            toks.append(("FIELD", val.strip()))
        else:
            toks.append((kind, val))
    return toks


# ── parser (recursive descent) ───────────────────────────────────────────────
# AST nodes are dicts:
#   {"t": "num",   "v": float}
#   {"t": "field", "id": "field_003"}
#   {"t": "unary", "op": "-", "x": node}
#   {"t": "bin",   "op": "+", "l": node, "r": node}
#   {"t": "agg",   "fn": "SUM", "id": "field_003"}


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], resolve: Callable[[str], str]):
        self.toks = tokens
        self.i = 0
        self.resolve = resolve  # display-name-or-id -> field_id (raises on unknown)
        self.depends: set[str] = set()
        self.has_agg = False

    def _peek(self) -> Optional[tuple[str, str]]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def _next(self) -> tuple[str, str]:
        t = self._peek()
        if t is None:
            raise FormulaError("公式意外结束")
        self.i += 1
        return t

    def _expect_op(self, op: str) -> None:
        t = self._peek()
        if t is None or t != ("OP", op):
            raise FormulaError(f"公式缺少 {op!r}")
        self.i += 1

    def parse(self) -> dict:
        node = self._expr()
        if self.i != len(self.toks):
            extra = self.toks[self.i]
            raise FormulaError(f"公式尾部有多余内容: {extra[1]!r}")
        return node

    def _expr(self) -> dict:  # term (('+'|'-') term)*
        node = self._term()
        while True:
            t = self._peek()
            if t and t[0] == "OP" and t[1] in ("+", "-"):
                self.i += 1
                node = {"t": "bin", "op": t[1], "l": node, "r": self._term()}
            else:
                return node

    def _term(self) -> dict:  # factor (('*'|'/') factor)*
        node = self._factor()
        while True:
            t = self._peek()
            if t and t[0] == "OP" and t[1] in ("*", "/"):
                self.i += 1
                node = {"t": "bin", "op": t[1], "l": node, "r": self._factor()}
            else:
                return node

    def _factor(self) -> dict:  # ('+'|'-') factor | primary
        t = self._peek()
        if t and t[0] == "OP" and t[1] in ("+", "-"):
            self.i += 1
            return {"t": "unary", "op": t[1], "x": self._factor()}
        return self._primary()

    def _primary(self) -> dict:
        t = self._next()
        kind, val = t
        if kind == "NUMBER":
            return {"t": "num", "v": float(val)}
        if kind == "OP" and val == "(":
            node = self._expr()
            self._expect_op(")")
            return node
        if kind == "FIELD":
            fid = self.resolve(val)
            self.depends.add(fid)
            return {"t": "field", "id": fid}
        if kind == "IDENT":
            nxt = self._peek()
            if nxt == ("OP", "("):  # function call
                fn = val.upper()
                if fn not in AGG_FUNCS:
                    raise FormulaError(f"不支持的函数: {val}（仅支持 {', '.join(sorted(AGG_FUNCS))}）")
                self.i += 1  # consume '('
                arg = self._agg_arg()
                self._expect_op(")")
                self.has_agg = True
                self.depends.add(arg)
                return {"t": "agg", "fn": fn, "id": arg}
            # bare identifier → treat as a field display name
            fid = self.resolve(val)
            self.depends.add(fid)
            return {"t": "field", "id": fid}
        raise FormulaError(f"公式中出现意外的 {val!r}")

    def _agg_arg(self) -> str:
        """An aggregate function takes exactly one field reference as its arg."""
        t = self._next()
        if t[0] == "FIELD" or t[0] == "IDENT":
            return self.resolve(t[1])
        raise FormulaError("聚合函数的参数必须是单个字段引用，如 SUM({销售额})")


def parse_formula(expression: str, schema: list[dict[str, Any]]) -> dict[str, Any]:
    """Parse ``expression`` against ``schema`` (a list of field defs).

    Returns ``{"ast", "depends_on": [field_id...], "is_aggregate": bool}``.
    Raises ``FormulaError`` on empty input, syntax error, or unknown field."""
    if expression is None:
        raise FormulaError("公式表达式不能为空")
    text = str(expression).strip()
    if text.startswith("="):
        text = text[1:].strip()
    if not text:
        raise FormulaError("公式表达式不能为空")

    # name/id -> field_id resolver bound to this schema
    by_name = {str(f.get("name", "")).strip(): f.get("id") for f in schema}
    by_id = {f.get("id"): f.get("id") for f in schema}

    def resolve(ref: str) -> str:
        ref = ref.strip()
        if ref in by_id:
            return by_id[ref]  # already a field id
        fid = by_name.get(ref)
        if not fid:
            raise FormulaError(f"公式引用了不存在的字段: {ref!r}")
        return fid

    parser = _Parser(_tokenize(text), resolve)
    ast = parser.parse()
    return {
        "ast": ast,
        "depends_on": sorted(parser.depends),
        "is_aggregate": parser.has_agg,
    }


# ── evaluation ───────────────────────────────────────────────────────────────

def _num(v: Any) -> Optional[float]:
    """Coerce a stored cell value to a float for arithmetic; None/blank -> None,
    non-numeric strings -> None (treated as blank)."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _aggregate(fn: str, column: list[Any]) -> Optional[float]:
    if fn == "COUNT":
        return float(sum(1 for v in column if v is not None and v != ""))
    nums = [x for x in (_num(v) for v in column) if x is not None]
    if fn == "SUM":
        return float(sum(nums))  # SUM of empty column = 0 (matches spreadsheets)
    if not nums:
        return None
    if fn == "AVG":
        return sum(nums) / len(nums)
    if fn == "MIN":
        return min(nums)
    if fn == "MAX":
        return max(nums)
    return None


def _eval(node: dict, row: dict[str, Any], column_of: Callable[[str], list[Any]]) -> Optional[float]:
    t = node["t"]
    if t == "num":
        return node["v"]
    if t == "field":
        return _num(row.get(node["id"]))
    if t == "agg":
        return _aggregate(node["fn"], column_of(node["id"]))
    if t == "unary":
        x = _eval(node["x"], row, column_of)
        if x is None:
            return None
        return -x if node["op"] == "-" else x
    if t == "bin":
        l = _eval(node["l"], row, column_of)
        r = _eval(node["r"], row, column_of)
        op = node["op"]
        # None (blank) behaves as 0 for +/-/*; division guards a None/zero divisor
        lv = 0.0 if l is None else l
        rv = 0.0 if r is None else r
        if op == "+":
            return lv + rv
        if op == "-":
            return lv - rv
        if op == "*":
            return lv * rv
        if op == "/":
            if r is None or r == 0:
                return None
            return lv / rv
    raise FormulaError(f"无法求值的节点: {node!r}")


def _finalize(v: Optional[float]) -> Any:
    """Normalise a numeric result: whole floats -> int, keep None as blank."""
    if v is None:
        return None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):  # NaN / inf -> blank
            return None
        if v.is_integer():
            return int(v)
    return v


def evaluate_for_row(
    parsed: dict[str, Any],
    row: dict[str, Any],
    column_of: Callable[[str], list[Any]],
) -> Any:
    """Evaluate one parsed formula for a single row. ``column_of(field_id)`` must
    return the full column of values (only consulted for aggregate nodes).

    For a non-aggregate formula whose referenced cells are all blank, returns
    ``None`` (blank) rather than 0, so an untouched row shows an empty cell."""
    ast = parsed["ast"]
    if not parsed.get("is_aggregate"):
        deps = parsed.get("depends_on") or []
        if deps and all(row.get(fid) in (None, "") for fid in deps):
            return None
    return _finalize(_eval(ast, row, column_of))


# ── dependency graph: cycle detection + topological order ────────────────────

def formula_fields(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in schema if f.get("type") == "formula"]


def topological_order(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the formula fields in an evaluation order where every formula's
    formula-typed dependencies come before it. Raises ``FormulaError`` naming a
    field if the dependency graph contains a cycle (A→B→…→A)."""
    ffields = formula_fields(schema)
    by_id = {f["id"]: f for f in ffields}
    # edges: formula field -> the formula fields it depends on
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {f["id"]: WHITE for f in ffields}
    order: list[dict[str, Any]] = []

    def visit(fid: str, trail: list[str]) -> None:
        color[fid] = GRAY
        deps = (by_id[fid].get("options") or {}).get("depends_on") or []
        for dep in deps:
            if dep not in by_id:
                continue  # dependency on a non-formula field: not part of the cycle graph
            if color[dep] == GRAY:
                cyc = " → ".join(_names(schema, trail[trail.index(dep):] + [dep])) if dep in trail else \
                    " → ".join(_names(schema, [fid, dep]))
                raise FormulaError(f"检测到循环依赖: {cyc}")
            if color[dep] == WHITE:
                visit(dep, trail + [dep])
        color[fid] = BLACK
        order.append(by_id[fid])

    for f in ffields:
        if color[f["id"]] == WHITE:
            visit(f["id"], [f["id"]])
    return order


def _names(schema: list[dict[str, Any]], ids: list[str]) -> list[str]:
    by_id = {f["id"]: f.get("name", f["id"]) for f in schema}
    return [by_id.get(i, i) for i in ids]
