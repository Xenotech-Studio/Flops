import asyncio
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "browser_visual_lifecycle_under_test",
    Path(__file__).parents[1] / "agent" / "tools" / "browser_visual_lifecycle.py",
)
assert _SPEC and _SPEC.loader
lifecycle = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lifecycle)


class FakeRedis:
    def __init__(self):
        self.sets = {}

    def sadd(self, key, value):
        self.sets.setdefault(key, set()).add(value)

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def srem(self, key, value):
        self.sets.setdefault(key, set()).discard(value)

    def expire(self, key, _ttl):
        return key in self.sets

    def delete(self, key):
        self.sets.pop(key, None)


def test_multidevice_terminal_clear_and_reconnect(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(lifecycle.redis_clients, "redis_client_user", redis)
    delivered = []
    online = {"mac-a"}

    async def send(user, device, payload):
        if device not in online:
            return False
        delivered.append((user, device, payload))
        return True

    lifecycle.bind_sender(send)
    lifecycle.note_target("u", "run-1", "conv", "mac-a")
    lifecycle.note_target("u", "run-1", "conv", "mac-b")
    asyncio.run(lifecycle.clear_run("u", "run-1", "run_done"))
    assert [item[1] for item in delivered] == ["mac-a"]
    assert redis.smembers("browser_visual_clear_pending:u:mac-a")
    assert redis.smembers("browser_visual_clear_pending:u:mac-b")
    assert lifecycle.acknowledge("u", "mac-a", delivered[0][2]["clear_id"])
    assert not redis.smembers("browser_visual_clear_pending:u:mac-a")

    online.add("mac-b")
    asyncio.run(lifecycle.flush_device("u", "mac-b"))
    assert delivered[-1][1] == "mac-b"
    assert delivered[-1][2]["run_id"] == "run-1"
    assert redis.smembers("browser_visual_clear_pending:u:mac-b")
    assert lifecycle.acknowledge("u", "mac-b", delivered[-1][2]["clear_id"])
    assert not redis.smembers("browser_visual_clear_pending:u:mac-b")
