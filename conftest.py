"""Install database isolation before importing any test or nested conftest."""
from scripts.test_sandbox import TestSandbox

_sandbox = TestSandbox().__enter__()


def pytest_configure(config):
    config._flops_test_redis_socket = _sandbox.socket
    config.add_cleanup(_sandbox.close)
