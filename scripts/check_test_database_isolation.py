"""Run the database safety gate inside isolation, including from a staged export."""
import os
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from scripts.test_sandbox import TestSandbox

if __name__ == '__main__':
    os.chdir(os.environ.get('FLOPS_CHECK_ROOT', str(REPO)))
    with TestSandbox():
        import pytest
        raise SystemExit(pytest.main([
            'backend/tests/test_database_isolation.py',
            'backend/tests/test_redis_isolation.py',
            'backend/tests/test_admin_llm_analytics.py',
            '-k', 'not test_admin_api_passes_the_authenticated_users_timezone',
            '-q',
        ]))
