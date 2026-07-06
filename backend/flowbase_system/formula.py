"""Formula-field expression parsing, dependency analysis, and evaluation.

A ``formula`` field carries an expression string in
``options.formula_expression`` that references other fields by display name in
braces and combines them with arithmetic, comparisons, and a small set of
functions, e.g.::

    {成本} * {数量}                 # per-row scalar
    ({单价} - {折扣}) * {数量}
    =SUM({销售额})                  # whole-column aggregate, repeated per row
    SUM({销售额}) / COUNT({销售额}) # mixed
    IF({数量} > 0, {单价} * {数量}, 0)                    # conditional
    COALESCE({实测}, {预估}, 0)                           # first non-blank
    # cross-table lookup: pull a field from a *related* table by key match
    LOOKUP("健身记录", "跑步_步数", "日期", {日期}, "运动类型", "跑步")

Design decisions:
  * We parse to a tiny AST and **evaluate in Python** (never ``eval``, never
    string-built SQL) — values live in the row's JSON ``data`` blob, so a pure
    Python evaluator is both safer and simpler than emitting SQL fragments.
  * A ``{name}`` reference is resolved to its ``field_NNN`` id at parse time; the
    resolved id set is the field's ``depends_on`` (used for cycle detection and
    delete-protection). Bare identifiers not followed by ``(`` are also accepted
    as field names (so ``{销售额}`` and ``销售额`` both work); an identifier
    followed by ``(`` is a function call.
  * A formula is *aggregate* iff it contains at least one aggregate node
    (SUM/AVG/COUNT/MIN/MAX). Aggregates fold a whole column to one value that is
    materialised into every row (Airtable-style); a pure aggregate therefore
    shows the same number in every row.
  * ``LOOKUP`` references another Table *by display name* (kept as a literal
    string in the AST — never resolved to an id at parse time). Resolution of the
    table/field names and the actual query are delegated to a ``lookup_fn``
    callback the caller (the store) supplies at evaluation time, so this module
    stays free of any storage/SQL knowledge. The set of referenced table names is
    returned as ``external_tables`` so the store can reactively recompute a
    formula when the *related* table changes.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

AGG_FUNCS = frozenset({"SUM", "AVG", "COUNT", "MIN", "MAX"})
# scalar (row-wise) functions taking a parenthesised argument list
SCALAR_FUNCS = frozenset({"IF", "COALESCE", "AND", "OR", "NOT", "ISBLANK", "ROUND", "ABS"})
# bare keyword identifiers (no parens) that stand for literal values
KEYWORDS = frozenset({"BLANK", "TRUE", "FALSE"})
_CMP_OPS = frozenset({"=", "==", "!=", "<>", "<", "<=", ">", ">="})

# token kinds: NUMBER, STRING ("..."/'...'), FIELD ({...}), IDENT, CMP, OP
_TOKEN_RE = re.compile(
    r"""
      \s+                                   # whitespace (skipped)
    | (?P<NUMBER>\d+\.\d+|\.\d+|\d+)         # 12, 12.5, .5
    | (?P<STRING>"[^"]*"|'[^']*')            # "跑步" / '文本'
    | \{(?P<FIELD>[^{}]*)\}                  # {字段名}
    | (?P<IDENT>[A-Za-z_一-鿿][\w一-鿿]*)  # SUM / IF / bare field name
    | (?P<CMP>==|!=|<>|<=|>=|=|<|>)          # comparison (multi-char first)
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
        elif kind == "STRING":
            toks.append(("STRING", val[1:-1]))  # strip the surrounding quotes
        else:
            toks.append((kind, val))
    return toks


# ── parser (recursive descent) ───────────────────────────────────────────────
# AST nodes are dicts:
#   {"t": "num",    "v": float}
#   {"t": "str",    "v": str}
#   {"t": "blank"}
#   {"t": "bool",   "v": bool}
#   {"t": "field",  "id": "field_003"}
#   {"t": "unary",  "op": "-", "x": node}
#   {"t": "bin",    "op": "+", "l": node, "r": node}          # + - * /
#   {"t": "cmp",    "op": ">", "l": node, "r": node}          # = == != <> < <= > >=
#   {"t": "agg",    "fn": "SUM", "id": "field_003"}
#   {"t": "call",   "fn": "IF", "args": [node, ...]}
#   {"t": "lookup", "table": "健身记录", "target": "跑步_步数",
#                   "matches": [("日期", node), ("运动类型", node)]}


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], resolve: Callable[[str], str]):
        self.toks = tokens
        self.i = 0
        self.resolve = resolve  # display-name-or-id -> field_id (raises on unknown)
        self.depends: set[str] = set()
        self.external: set[str] = set()  # referenced table names (LOOKUP)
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

    def _expr(self) -> dict:  # compare (top level)
        return self._compare()

    def _compare(self) -> dict:  # add ((cmp) add)?  — non-associative single compare
        node = self._add()
        t = self._peek()
        if t and t[0] == "CMP":
            self.i += 1
            return {"t": "cmp", "op": t[1], "l": node, "r": self._add()}
        return node

    def _add(self) -> dict:  # mul (('+'|'-') mul)*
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
        if kind == "STRING":
            return {"t": "str", "v": val}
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
                return self._call(val)
            up = val.upper()
            if up == "BLANK":
                return {"t": "blank"}
            if up in ("TRUE", "FALSE"):
                return {"t": "bool", "v": up == "TRUE"}
            # bare identifier → treat as a field display name
            fid = self.resolve(val)
            self.depends.add(fid)
            return {"t": "field", "id": fid}
        raise FormulaError(f"公式中出现意外的 {val!r}")

    def _call(self, name: str) -> dict:
        fn = name.upper()
        self.i += 1  # consume '('
        if fn in AGG_FUNCS:
            arg = self._agg_arg()
            self._expect_op(")")
            self.has_agg = True
            self.depends.add(arg)
            return {"t": "agg", "fn": fn, "id": arg}
        if fn == "LOOKUP":
            node = self._lookup()
            self._expect_op(")")
            return node
        if fn in SCALAR_FUNCS:
            args = self._arglist()
            self._expect_op(")")
            _check_arity(fn, args)
            return {"t": "call", "fn": fn, "args": args}
        raise FormulaError(
            f"不支持的函数: {name}（支持 {', '.join(sorted(AGG_FUNCS | SCALAR_FUNCS | {'LOOKUP'}))}）"
        )

    def _arglist(self) -> list[dict]:
        args: list[dict] = []
        if self._peek() == ("OP", ")"):
            return args
        args.append(self._expr())
        while self._peek() == ("OP", ","):
            self.i += 1
            args.append(self._expr())
        return args

    def _string_arg(self, what: str) -> str:
        t = self._next()
        if t[0] != "STRING":
            raise FormulaError(f"{what} 必须是字符串字面量（用引号包裹），如 \"健身记录\"")
        return t[1]

    def _lookup(self) -> dict:
        """LOOKUP("表名", "目标字段", "匹配字段1", <值1>, "匹配字段2", <值2>, ...).

        Table/field names are kept as literal strings; a value can be any
        expression (typically ``{本行字段}`` or a string literal)."""
        table = self._string_arg("LOOKUP 第 1 个参数（关联表名）")
        self._expect_op(",")
        target = self._string_arg("LOOKUP 第 2 个参数（目标字段名）")
        matches: list[tuple[str, dict]] = []
        while self._peek() == ("OP", ","):
            self.i += 1
            mf = self._string_arg("LOOKUP 匹配字段名")
            self._expect_op(",")
            matches.append((mf, self._expr()))
        if not matches:
            raise FormulaError("LOOKUP 至少需要一组匹配条件（匹配字段, 匹配值）")
        self.external.add(table)
        return {"t": "lookup", "table": table, "target": target, "matches": matches}

    def _agg_arg(self) -> str:
        """An aggregate function takes exactly one field reference as its arg."""
        t = self._next()
        if t[0] == "FIELD" or t[0] == "IDENT":
            return self.resolve(t[1])
        raise FormulaError("聚合函数的参数必须是单个字段引用，如 SUM({销售额})")


def _check_arity(fn: str, args: list) -> None:
    n = len(args)
    if fn == "IF" and n != 3:
        raise FormulaError("IF 需要 3 个参数: IF(条件, 为真时的值, 为假时的值)")
    if fn == "NOT" and n != 1:
        raise FormulaError("NOT 需要 1 个参数")
    if fn == "ISBLANK" and n != 1:
        raise FormulaError("ISBLANK 需要 1 个参数")
    if fn == "ABS" and n != 1:
        raise FormulaError("ABS 需要 1 个参数")
    if fn == "ROUND" and n not in (1, 2):
        raise FormulaError("ROUND 需要 1 或 2 个参数: ROUND(值[, 小数位])")
    if fn in ("COALESCE", "AND", "OR") and n < 1:
        raise FormulaError(f"{fn} 至少需要 1 个参数")


def parse_formula(expression: str, schema: list[dict[str, Any]]) -> dict[str, Any]:
    """Parse ``expression`` against ``schema`` (a list of field defs).

    Returns ``{"ast", "depends_on": [field_id...], "is_aggregate": bool,
    "external_tables": [table_name...]}``. Raises ``FormulaError`` on empty
    input, syntax error, or unknown field."""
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
        "external_tables": sorted(parser.external),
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


def _truthy(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip() != ""
    return True


def _eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        return na == nb
    return str(a) == str(b)


def _compare_op(op: str, a: Any, b: Any) -> bool:
    if op in ("=", "=="):
        return _eq(a, b)
    if op in ("!=", "<>"):
        return not _eq(a, b)
    na, nb = _num(a), _num(b)
    if na is None or nb is None:  # can't order blanks / non-numerics
        return False
    if op == "<":
        return na < nb
    if op == "<=":
        return na <= nb
    if op == ">":
        return na > nb
    if op == ">=":
        return na >= nb
    raise FormulaError(f"未知比较运算符: {op!r}")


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


def _eval(
    node: dict,
    row: dict[str, Any],
    column_of: Callable[[str], list[Any]],
    lookup_fn: Optional[Callable[[str, str, list], Any]],
) -> Any:
    t = node["t"]
    if t == "num":
        return node["v"]
    if t == "str":
        return node["v"]
    if t == "blank":
        return None
    if t == "bool":
        return node["v"]
    if t == "field":
        return row.get(node["id"])
    if t == "agg":
        return _aggregate(node["fn"], column_of(node["id"]))
    if t == "unary":
        x = _num(_eval(node["x"], row, column_of, lookup_fn))
        if x is None:
            return None
        return -x if node["op"] == "-" else x
    if t == "bin":
        l = _num(_eval(node["l"], row, column_of, lookup_fn))
        r = _num(_eval(node["r"], row, column_of, lookup_fn))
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
    if t == "cmp":
        l = _eval(node["l"], row, column_of, lookup_fn)
        r = _eval(node["r"], row, column_of, lookup_fn)
        return _compare_op(node["op"], l, r)
    if t == "call":
        return _eval_call(node, row, column_of, lookup_fn)
    if t == "lookup":
        if lookup_fn is None:
            return None
        matches = [(mf, _eval(mv, row, column_of, lookup_fn)) for mf, mv in node["matches"]]
        return lookup_fn(node["table"], node["target"], matches)
    raise FormulaError(f"无法求值的节点: {node!r}")


def _eval_call(
    node: dict,
    row: dict[str, Any],
    column_of: Callable[[str], list[Any]],
    lookup_fn: Optional[Callable[[str, str, list], Any]],
) -> Any:
    fn = node["fn"]
    args = node["args"]

    def ev(n: dict) -> Any:
        return _eval(n, row, column_of, lookup_fn)

    if fn == "IF":  # lazy: only the taken branch is evaluated
        return ev(args[1]) if _truthy(ev(args[0])) else ev(args[2])
    if fn == "COALESCE":  # first argument that is not blank (None)
        for a in args:
            v = ev(a)
            if v is not None:
                return v
        return None
    if fn == "AND":
        return all(_truthy(ev(a)) for a in args)
    if fn == "OR":
        return any(_truthy(ev(a)) for a in args)
    if fn == "NOT":
        return not _truthy(ev(args[0]))
    if fn == "ISBLANK":
        v = ev(args[0])
        return v is None or v == ""
    if fn == "ABS":
        v = _num(ev(args[0]))
        return None if v is None else abs(v)
    if fn == "ROUND":
        v = _num(ev(args[0]))
        if v is None:
            return None
        ndigits = 0
        if len(args) == 2:
            nd = _num(ev(args[1]))
            ndigits = int(nd) if nd is not None else 0
        return round(v, ndigits)
    raise FormulaError(f"未知函数: {fn!r}")


def _finalize(v: Any) -> Any:
    """Normalise a result: whole floats -> int, keep None as blank, pass strings
    and bools through unchanged."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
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
    lookup_fn: Optional[Callable[[str, str, list], Any]] = None,
) -> Any:
    """Evaluate one parsed formula for a single row. ``column_of(field_id)`` must
    return the full column of values (only consulted for aggregate nodes).
    ``lookup_fn(table_name, target_field, matches)`` resolves cross-table
    ``LOOKUP`` calls (``matches`` is a list of ``(field_name, value)`` pairs);
    when ``None``, LOOKUP evaluates to blank.

    For a non-aggregate formula whose referenced cells are all blank, returns
    ``None`` (blank) rather than 0, so an untouched row shows an empty cell."""
    ast = parsed["ast"]
    if not parsed.get("is_aggregate"):
        deps = parsed.get("depends_on") or []
        if deps and all(row.get(fid) in (None, "") for fid in deps):
            return None
    return _finalize(_eval(ast, row, column_of, lookup_fn))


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
