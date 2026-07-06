"""Table field-schema definitions, validation, and value coercion.

A Table's schema is a JSON list of field defs stored in
``flowbase_tables.schema_json``. Each field:

    {"id": "field_001", "name": "Title", "type": "text", "options": {}}

Row values live in the physical ``records_{table_id}.data`` JSON column keyed
by field ``id`` (never display name) — so renaming a field is a metadata-only
change and column names are structurally injection-proof.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from flowbase_system import formula as _formula

# Supported Phase 0 field types. Value shapes stored in the JSON ``data`` blob:
#   text/long_text/url/email/select -> str
#   number                          -> int|float
#   checkbox                        -> bool
#   multi_select                    -> list[str]
#   date                            -> "YYYY-MM-DD" str
#   datetime                        -> ISO-8601 str
#   link                            -> row_id str of a row in another Table of
#                                      the same Base (options.table_id names the
#                                      referenced Table). Deleting a referenced
#                                      row cascade-clears the referencing cell.
#   formula                         -> computed number, materialised into the
#                                      data blob. options.formula_expression holds
#                                      the source string ("{成本} * {数量}");
#                                      options.depends_on / options.is_aggregate
#                                      are derived (see ``formula`` module). Cells
#                                      are read-only — callers may not set them.
FIELD_TYPES = frozenset(
    {
        "text",
        "long_text",
        "number",
        "checkbox",
        "select",
        "multi_select",
        "date",
        "datetime",
        "url",
        "email",
        "link",
        "formula",
    }
)

_FIELD_ID_RE = re.compile(r"^field_([0-9]+)$")
_NAME_MAX = 200


def _field_seq(field_id: str) -> int:
    m = _FIELD_ID_RE.match(field_id or "")
    return int(m.group(1)) if m else 0


def next_field_id(existing: list[dict[str, Any]]) -> str:
    """Allocate the next ``field_NNN`` id, one past the current max. Ids are
    never reused after delete, so historical ``data`` keys stay unambiguous."""
    hi = max((_field_seq(f.get("id", "")) for f in existing), default=0)
    return f"field_{hi + 1:03d}"


def validate_field_def(field: dict[str, Any], *, existing: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate + normalize one *incoming* field def (id assigned if absent).
    ``existing`` is the current field list (for id allocation / dup-name check)."""
    if not isinstance(field, dict):
        raise ValueError("field def must be an object")
    name = str(field.get("name") or "").strip()
    if not name:
        raise ValueError("field name is required")
    if len(name) > _NAME_MAX:
        raise ValueError(f"field name too long (>{_NAME_MAX})")
    ftype = str(field.get("type") or "text").strip()
    if ftype not in FIELD_TYPES:
        raise ValueError(f"unsupported field type: {ftype!r}")
    options = field.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("field options must be an object")
    if ftype in ("select", "multi_select"):
        choices = options.get("choices")
        if choices is not None and not isinstance(choices, list):
            raise ValueError("select choices must be a list")
    if ftype == "link":
        # options.table_id names the referenced Table (same Base). It may point
        # at a Table created later, so we don't verify existence here — only that
        # if given it is a well-formed id string.
        ref = options.get("table_id")
        if ref is not None and not (isinstance(ref, str) and ref.strip()):
            raise ValueError("link field options.table_id must be a non-empty string")
    if ftype == "formula":
        expr = options.get("formula_expression")
        if not (isinstance(expr, str) and expr.strip()):
            raise ValueError("formula field requires options.formula_expression (a non-empty string)")
        # depends_on / is_aggregate are (re)derived against the full field list by
        # finalize_formula_fields once every field's id is known.

    fid = field.get("id")
    if fid is None:
        fid = next_field_id(existing)
    elif not (isinstance(fid, str) and _FIELD_ID_RE.match(fid)):
        raise ValueError(f"invalid field id: {fid!r}")
    return {"id": fid, "name": name, "type": ftype, "options": options}


def validate_schema(fields: Any) -> list[dict[str, Any]]:
    """Validate a full schema list (used at Table create). Assigns ids in order
    and rejects duplicate display names."""
    if fields is None:
        fields = []
    if not isinstance(fields, list):
        raise ValueError("schema must be a list of field defs")
    out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for f in fields:
        vf = validate_field_def(f, existing=out)
        low = vf["name"].lower()
        if low in seen_names:
            raise ValueError(f"duplicate field name: {vf['name']}")
        seen_names.add(low)
        out.append(vf)
    finalize_formula_fields(out)
    return out


def finalize_formula_fields(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Second pass over a complete schema: parse each formula field's expression
    against the full field set, stamping ``options.depends_on`` /
    ``options.is_aggregate``, and reject self-reference and dependency cycles.
    Mutates ``schema`` in place and returns it. Call after every field id exists
    (table create, schema alter)."""
    ffields = [f for f in schema if f.get("type") == "formula"]
    for f in ffields:
        opts = dict(f.get("options") or {})
        parsed = _formula.parse_formula(opts.get("formula_expression"), schema)
        if f["id"] in parsed["depends_on"]:
            raise ValueError(f"公式字段「{f['name']}」不能引用自身")
        opts["depends_on"] = parsed["depends_on"]
        opts["is_aggregate"] = parsed["is_aggregate"]
        opts["external_tables"] = parsed.get("external_tables") or []
        f["options"] = opts
    _formula.topological_order(schema)  # raises FormulaError on a dependency cycle
    return schema


def field_by_id(schema: list[dict[str, Any]], field_id: str) -> Optional[dict[str, Any]]:
    for f in schema:
        if f.get("id") == field_id:
            return f
    return None


def coerce_value(field: dict[str, Any], value: Any) -> Any:
    """Coerce/validate an incoming cell value to its field type's stored shape.
    ``None`` clears the cell. Raises ValueError on incompatible input."""
    if value is None:
        return None
    ftype = field.get("type", "text")
    if ftype in ("text", "long_text", "url", "email", "select", "date", "datetime"):
        return str(value)
    if ftype == "number":
        if isinstance(value, bool):  # bool is an int subclass — reject explicitly
            raise ValueError("number field got a boolean")
        if isinstance(value, (int, float)):
            return value
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"not a number: {value!r}")
        return int(f) if f.is_integer() else f
    if ftype == "checkbox":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if ftype == "multi_select":
        if not isinstance(value, list):
            raise ValueError("multi_select value must be a list")
        return [str(v) for v in value]
    if ftype == "link":
        # A single referenced row_id. Lists are rejected — multi-link is a future
        # extension; keeping it single keeps cascade-clear unambiguous.
        if isinstance(value, (list, dict)):
            raise ValueError("link value must be a single row_id string")
        return str(value)
    return value


def coerce_row(schema: list[dict[str, Any]], values: dict[str, Any]) -> dict[str, Any]:
    """Coerce an incoming ``{field_id: value}`` dict against the schema. Unknown
    field ids are rejected so typos don't silently create orphan cells."""
    if not isinstance(values, dict):
        raise ValueError("row values must be an object of field_id -> value")
    by_id = {f["id"]: f for f in schema}
    out: dict[str, Any] = {}
    for fid, val in values.items():
        field = by_id.get(fid)
        if field is None:
            raise ValueError(f"unknown field id: {fid!r}")
        if field.get("type") == "formula":
            raise ValueError(f"公式字段「{field.get('name')}」是只读的，不能直接赋值")
        out[fid] = coerce_value(field, val)
    return out
