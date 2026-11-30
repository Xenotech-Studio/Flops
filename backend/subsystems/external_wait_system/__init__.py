"""External waits: a website asks Flops to wait for its task (CoBrowser waitForTask)."""
from __future__ import annotations

from . import data
from .api import router, set_hooks
from .data import WaitError, init_schema
from .service import limits, notification_fields

__all__ = ["data", "init_schema", "limits", "notification_fields", "router", "set_hooks", "WaitError"]
