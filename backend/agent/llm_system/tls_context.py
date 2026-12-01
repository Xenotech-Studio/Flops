"""Process-wide TLS context for outbound LLM HTTP clients.

``httpx.AsyncClient()`` builds a fresh ``ssl.SSLContext`` on every
construction, which reloads the certifi CA bundle (~60 ms of synchronous
work here). The LLM streaming path creates one client per request, so that
cost landed directly on the event loop for every model call.

An ``SSLContext`` is not bound to an event loop and is safe to share across
threads once configured, so one lazily built instance serves the main loop
and the background steward loops alike.
"""

from __future__ import annotations

import ssl
import threading
from typing import Optional

import httpx

_lock = threading.Lock()
_context: Optional[ssl.SSLContext] = None


def shared_ssl_context() -> ssl.SSLContext:
    """Return the shared default-verification context, building it once."""
    global _context
    context = _context
    if context is None:
        with _lock:
            context = _context
            if context is None:
                # trust_env=False matches the clients this serves: they ignore
                # SSL_CERT_FILE / SSL_CERT_DIR just like they ignore proxy env.
                context = httpx.create_ssl_context(trust_env=False)
                _context = context
    return context
