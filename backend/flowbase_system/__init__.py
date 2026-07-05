"""FlowBase — lightweight tabular data store for Flops.

Two-layer model: FlowBase (container) → Table (schema'd data table). A FlowBase
maps to one ``flowbase`` node in the FlowDoc tree (which stores only a
``base_id`` pointer); the data itself lives in an isolated SQLite file
(``flowbase.db``), fully decoupled from FlowDoc's Redis/Yjs.

Public surface:
  * ``store`` — DAO for bases / tables / rows / catalog / changesets.
  * ``schema`` — field-def validation + value coercion.
  * ``db`` — isolated connection layer (WAL, busy_timeout, id validation).

The system schema is bootstrapped at import time so any importer (router,
script, test) can call ``store.*`` immediately.
"""
from __future__ import annotations

from flowbase_system import db, schema, store

# Bootstrap system tables on import (idempotent, double-checked lock).
store.init_schema()

__all__ = ["db", "schema", "store"]
