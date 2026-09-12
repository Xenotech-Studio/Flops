import importlib
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_transport_key_sets_flops_default_without_reading_key(monkeypatch):
    monkeypatch.delenv("TRANSPORT_PRIVATE_KEY_PATH", raising=False)

    import infra.transport_key as cfg  # noqa: E402

    importlib.reload(cfg)

    assert os.environ["TRANSPORT_PRIVATE_KEY_PATH"] == "/home/ubuntu/secrets/transport.priv"


def test_transport_key_preserves_explicit_override(monkeypatch):
    monkeypatch.setenv("TRANSPORT_PRIVATE_KEY_PATH", "/tmp/custom-transport.priv")

    import infra.transport_key as cfg  # noqa: E402

    importlib.reload(cfg)

    assert os.environ["TRANSPORT_PRIVATE_KEY_PATH"] == "/tmp/custom-transport.priv"


def test_request_keys_direct_import_sets_transport_path(monkeypatch):
    monkeypatch.delenv("TRANSPORT_PRIVATE_KEY_PATH", raising=False)
    repo = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.pop("TRANSPORT_PRIVATE_KEY_PATH", None)
    env["PYTHONPATH"] = (
        f"{repo / 'backend'}:{repo / 'backend' / 'flops_agent' / 'src'}"
        + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os; "
                "import agent.conversation_system.request_keys; "
                "print(os.environ.get('TRANSPORT_PRIVATE_KEY_PATH'))"
            ),
        ],
        cwd=str(repo),
        env=env,
        check=True,
        text=True,
        capture_output=True,
    )

    assert result.stdout.strip() == "/home/ubuntu/secrets/transport.priv"
