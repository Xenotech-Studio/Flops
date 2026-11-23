"""Online cobrowser Auto proxy preference schemes, share tokens, and per-user activation."""
from __future__ import annotations

from .api import router
from .data import init_schema

__all__ = ["init_schema", "router"]
