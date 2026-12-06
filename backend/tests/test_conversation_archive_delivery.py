"""Run the multi-process delivery case with its own guarded SQLite file."""

import os
import subprocess
import sys
from pathlib import Path

_BOOTSTRAP = """
import os, sys, types
from pathlib import Path

import pytest

config = types.ModuleType("config")
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(Path(os.environ["FLOPS_TEST_ROOT"]) / "transport-private.pem")
sys.modules["config"] = config
raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", sys.argv[1]]))
"""


def test_archive_delivery_across_processes(tmp_path):
    case = Path(__file__).with_name("conversation_archive_delivery_case.py")
    env = {**os.environ, "FLOPS_SQLITE_PATH": str(tmp_path / "archive.sqlite")}
    result = subprocess.run(
        [sys.executable, "-c", _BOOTSTRAP, str(case)],
        env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
