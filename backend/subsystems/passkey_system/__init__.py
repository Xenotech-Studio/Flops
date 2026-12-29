"""Flops Passkeys E2EE vault & trusted-device sync subsystem (Layer 2)."""
from __future__ import annotations

from .api import router
from .data import init_schema

__all__ = ["init_schema", "router"]
