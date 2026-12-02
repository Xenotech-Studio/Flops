"""Make backend packages importable; root conftest owns database isolation."""
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Match server.py: test the pinned framework, not a separately installed editable checkout.
_FRAMEWORK_SRC = os.path.join(_BACKEND, "flops_agent", "src")
if _FRAMEWORK_SRC not in sys.path:
    sys.path.insert(0, _FRAMEWORK_SRC)
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)
