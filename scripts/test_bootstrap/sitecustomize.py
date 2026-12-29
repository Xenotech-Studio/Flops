"""Keep Python subprocesses inside their parent test's database sandbox."""
import os
import sys

if os.environ.get('FLOPS_TESTING') == '1':
    try:
        from scripts.test_sandbox import install_guards
        install_guards(os.environ['FLOPS_TEST_ROOT'], os.environ['FLOPS_TEST_REDIS_SOCKET'])
        # Spawn and forkserver do not inherit the parent config module.
        try:
            import config
        except ModuleNotFoundError as exc:
            if exc.name != "config":
                raise
            from types import ModuleType
            config = sys.modules["config"] = ModuleType("config")
        config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = os.path.join(os.environ["FLOPS_TEST_ROOT"], "transport-private.pem")
        config.FLOWDOC_API_BASE_URL = ""
    except BaseException:
        # Python normally ignores sitecustomize failures, which would disable isolation.
        sys.stderr.write('Cannot install test database isolation; aborting Python subprocess.\n')
        os._exit(70)
