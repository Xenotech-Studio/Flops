"""Dashboard read-time *series transforms* — the cross-row / time-series layer.

A dashboard component may carry an optional ``transform`` spec. After the normal
query layer resolves the component (``aggregate_rows`` → grouped ``groups`` or
``query_rows`` → raw ``rows``), we normalise the result into a single ordered
``[(key, value)]`` series and fold it into a scalar (and/or a new series) with a
**named function from a registry** — STREAK / GROWTH_RATE / RUNNING_TOTAL /
CUMULATIVE_GOAL, extensible one pure function at a time.

Design decisions (mirrors ``formula.py``):
  * Pure Python, **never ``eval``**, never string-built SQL. The functions read
    already-materialised values off the resolved result — safe and simple.
  * Computed at **read time**. This is deliberate and load-bearing: a metric like
    "连续运动天数 *截至今天*" depends on the wall-clock, not only on the data — a
    materialised column would silently go stale at midnight. ``today`` is injected
    by the caller (server date) so STREAK is always correct on read.
  * The transform is a thin post-processor over the *generic* ``(key, value)``
    series shape that ``aggregate_rows`` already produces, so every new metric is
    just another fold over the same pipeline — no data-model / SQL / tool change.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable, Optional


class TransformError(ValueError):
    """Raised for an unknown transform fn or a malformed transform spec."""


# ── value / date coercion ────────────────────────────────────────────────────

def _num(v: Any) -> Optional[float]:
    """Coerce a resolved cell / aggregate value to float; blanks → None."""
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


def _to_date(v: Any) -> Optional[date]:
    """Parse a series key into a calendar date. Accepts ``date``, an ISO string
    (``2026-07-06`` or ``2026-07-06T12:00:00``), ``2026/07/06``, or an epoch
    millisecond / second number (date fields sometimes store timestamps).
    Returns None when the key isn't date-like (the caller skips it)."""
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        # heuristic: ms since epoch (>1e11) vs s since epoch
        ts = float(v)
        secs = ts / 1000.0 if ts > 1e11 else ts
        try:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(secs, tz=timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            return None
    s = str(v).strip().replace("/", "-")
    if len(s) >= 10:
        s = s[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


# ── predicate ────────────────────────────────────────────────────────────────

_PRED_OPS = {
    "gt": lambda n, r: n > r,
    "gte": lambda n, r: n >= r,
    "lt": lambda n, r: n < r,
    "lte": lambda n, r: n <= r,
    "eq": lambda n, r: n == r,
    "ne": lambda n, r: n != r,
}


def _passes(v: Any, predicate: Optional[dict]) -> bool:
    """Does value ``v`` satisfy the predicate? With no predicate, "present and
    truthy-numeric" (>0) counts — i.e. a day with any activity."""
    n = _num(v)
    if not predicate:
        return n is not None and n > 0
    op = str(predicate.get("op", "gt"))
    ref = _num(predicate.get("value", 0)) or 0.0
    fn = _PRED_OPS.get(op)
    if fn is None:
        raise TransformError(f"unsupported predicate op: {op!r} "
                             f"(supported: {', '.join(sorted(_PRED_OPS))})")
    if n is None:
        return False
    return fn(n, ref)


# ── series normalisation ─────────────────────────────────────────────────────

def normalize_series(result: dict, key: Optional[str], value: Optional[str]) -> list[tuple[Any, Any]]:
    """Turn a resolved component result into an ordered ``[(key, value)]`` list.

    * grouped result (``{"groups": [...]}``) → key from each group's ``group``
      dict, value from its ``aggregates`` dict (value defaults to the first
      aggregate alias when unspecified).
    * raw-row result (``{"rows": [...]}``) → key/value read from each row's
      ``data`` blob (value may name any field id).
    Order is preserved from the query layer (which already honours ``order_by``)."""
    if "groups" in result:
        if not value:
            aliases = result.get("aggregate") or []
            value = aliases[0] if aliases else None
        if not key:
            keys = result.get("group_by") or []
            key = keys[0] if keys else None
        pairs = [
            (g.get("group", {}).get(key), g.get("aggregates", {}).get(value))
            for g in result.get("groups", [])
        ]
    else:
        pairs = [
            (r.get("data", {}).get(key), r.get("data", {}).get(value))
            for r in result.get("rows", [])
        ]
    return [(k, v) for k, v in pairs if k is not None]


# ── transform functions ──────────────────────────────────────────────────────
# Each fn(series, spec, today) -> {"value": scalar, "series"?: [...], "meta"?: {}}

def _streak(series: list[tuple[Any, Any]], spec: dict, today: str) -> dict:
    """Longest run of consecutive *calendar days* satisfying the predicate,
    ending at (or just before) ``today``. A day is "active" if its value passes
    ``spec.predicate`` (default: value > 0). ``grace_today`` (default True) means
    a not-yet-logged today doesn't break the streak — we start counting from
    yesterday if today has no record."""
    predicate = spec.get("predicate")
    active: set[date] = set()
    for k, v in series:
        d = _to_date(k)
        if d is not None and _passes(v, predicate):
            active.add(d)
    try:
        cursor = date.fromisoformat(today)
    except ValueError:
        cursor = date.today()
    if cursor not in active and spec.get("grace_today", True):
        if (cursor - timedelta(days=1)) in active:
            cursor -= timedelta(days=1)
    n = 0
    while cursor in active:
        n += 1
        cursor -= timedelta(days=1)
    return {"value": n, "unit": spec.get("unit", "day")}


def _growth_rate(series: list[tuple[Any, Any]], spec: dict, today: str) -> dict:
    """``(latest - previous) / previous`` over the last two points of the series
    (e.g. month-over-month / 环比 when grouped by month). Returns None when there
    aren't two points or the previous value is zero/blank. ``as_percent`` (default
    True) scales to a percentage number."""
    vals = [_num(v) for _, v in series]
    vals = [x for x in vals if x is not None]
    if len(vals) < 2 or not vals[-2]:
        return {"value": None}
    rate = (vals[-1] - vals[-2]) / vals[-2]
    if spec.get("as_percent", True):
        rate *= 100.0
    return {"value": round(rate, spec.get("round", 2)),
            "meta": {"latest": vals[-1], "previous": vals[-2],
                     "unit": "%" if spec.get("as_percent", True) else "ratio"}}


def _running_total(series: list[tuple[Any, Any]], spec: dict, today: str) -> dict:
    """Prefix sum over the series → a cumulative series plus the final total.
    Feeds a chart (via ``series``) or a metric (via ``value`` = grand total)."""
    acc = 0.0
    out: list[dict] = []
    for k, v in series:
        acc += _num(v) or 0.0
        out.append({"key": k, "value": round(acc, spec.get("round", 4))})
    return {"value": round(acc, spec.get("round", 4)), "series": out}


def _cumulative_goal(series: list[tuple[Any, Any]], spec: dict, today: str) -> dict:
    """Count of series entries whose value satisfies the predicate — e.g. total
    days a target was met (no consecutiveness requirement, unlike streak)."""
    n = sum(1 for _, v in series if _passes(v, spec.get("predicate")))
    return {"value": n, "unit": spec.get("unit", "day")}


SERIES_TRANSFORMS: dict[str, Callable[[list[tuple[Any, Any]], dict, str], dict]] = {
    "streak": _streak,
    "growth_rate": _growth_rate,
    "running_total": _running_total,
    "cumulative_goal": _cumulative_goal,
}


# ── entry point ──────────────────────────────────────────────────────────────

def apply_transform(result: dict, spec: dict, today: str) -> dict:
    """Apply a component's ``transform`` spec to its resolved ``result``.

    ``spec`` = ``{fn, key?, value?, predicate?, ...}``. Returns a shallow copy of
    ``result`` with an added ``transform`` object ``{fn, value, series?, ...}`` —
    the original ``groups``/``rows`` are preserved so charts still render the base
    data. ``today`` is the server date (ISO ``YYYY-MM-DD``) for time-relative
    folds. Raises ``TransformError`` on an unknown fn / bad spec."""
    if not isinstance(spec, dict):
        raise TransformError("transform must be an object")
    name = str(spec.get("fn") or "").strip().lower()
    fn = SERIES_TRANSFORMS.get(name)
    if fn is None:
        raise TransformError(
            f"unknown transform fn: {spec.get('fn')!r} "
            f"(supported: {', '.join(sorted(SERIES_TRANSFORMS))})"
        )
    series = normalize_series(result, spec.get("key"), spec.get("value"))
    out = fn(series, spec, today)
    merged = dict(result)
    merged["transform"] = {"fn": name, **out}
    return merged
