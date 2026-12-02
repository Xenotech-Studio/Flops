"""Run the pinned flops_agent framework suite as part of `pytest backend/tests`.

The framework keeps its own tests in backend/flops_agent/tests. They cannot share
a pytest process with the product suite (their conftest and the product's
database-isolation guard conflict), so they run here in a child process against
the submodule's `src/`, not whatever flops-agent happens to be pip-installed.
"""
import os
import subprocess
import sys
from pathlib import Path

FRAMEWORK = Path(__file__).resolve().parents[1] / "flops_agent"


def test_framework_suite_passes():
    env = dict(os.environ)
    src = str(FRAMEWORK / "src")
    env["PYTHONPATH"] = src + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=FRAMEWORK, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
