"""The published backend contract and JS artifact must match the pinned core."""
import subprocess
import sys
from pathlib import Path


def test_protocol_publication_is_current():
    root = Path(__file__).parents[2]
    subprocess.run([sys.executable, str(root / 'scripts/sync_flowdoc_protocol.py'), '--check'], check=True)
