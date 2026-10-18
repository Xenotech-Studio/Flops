import importlib.util
import os
import json

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "cobrowser_bookmark_store",
    os.path.join(_HERE, "..", "agent", "tools", "cobrowser_bookmark_store.py"),
)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        value = self.values.get(key)
        return value.encode() if isinstance(value, str) else value

    def set(self, key, value):
        self.values[key] = value

    def pipeline(self):
        return FakePipe(self)


class FakePipe:
    def __init__(self, redis):
        self.redis = redis
        self.pending = None

    def watch(self, _key):
        pass

    def get(self, key):
        return self.redis.get(key)

    def multi(self):
        pass

    def set(self, key, value):
        self.pending = (key, value)

    def execute(self):
        if self.pending:
            self.redis.set(*self.pending)

    def reset(self):
        self.pending = None


def test_crud_duplicate_url_and_persistence():
    redis = FakeRedis()
    first = S.upsert_bookmark(redis, "u1", url="https://example.com", title="Example")
    same = S.upsert_bookmark(redis, "u1", url="https://example.com", title="Renamed")
    assert same["id"] == first["id"]
    assert S.list_bookmarks(redis, "u1") == [same]

    edited = S.upsert_bookmark(
        redis, "u1", bookmark_id=first["id"], url="https://example.org", title="Moved", folder="later"
    )
    assert edited["createdAt"] == first["createdAt"]
    assert edited["folder"] == "later"
    assert S.list_bookmarks(redis, "u1")[0]["url"] == "https://example.org"
    assert S.delete_bookmark(redis, "u1", first["id"]) is True
    assert S.delete_bookmark(redis, "u1", first["id"]) is False
    assert S.list_bookmarks(redis, "u1") == []


def test_bookmarks_are_user_scoped():
    redis = FakeRedis()
    S.upsert_bookmark(redis, "alice", url="https://a.example", title="A")
    assert len(S.list_bookmarks(redis, "alice")) == 1
    assert S.list_bookmarks(redis, "bob") == []


def test_icon_url_persistence_legacy_and_old_client_updates():
    redis = FakeRedis()
    icon = "https://assets.example/icon-512.png"
    saved = S.upsert_bookmark(redis, "icons", url="https://example.com", icon_url=icon)
    restarted = FakeRedis()
    restarted.values = dict(redis.values)
    assert S.list_bookmarks(restarted, "icons")[0]["iconUrl"] == icon
    assert S.upsert_bookmark(restarted, "icons", url=saved["url"], title="Old client")["iconUrl"] == icon
    assert S.upsert_bookmark(restarted, "icons", url=saved["url"], icon_url="")["iconUrl"] == ""
    for invalid in ("data:image/png;base64,aaa", "file:///etc/passwd", "javascript:alert(1)", "https://user:pass@example.com/i", {"data": "image"}):
        assert S.upsert_bookmark(restarted, "icons", url=saved["url"], icon_url=invalid)["iconUrl"] == ""
    legacy = dict(saved)
    legacy.pop("iconUrl")
    restarted.set(S._key("legacy"), json.dumps([legacy]))
    assert S.list_bookmarks(restarted, "legacy")[0]["iconUrl"] == ""


def test_icon_roundtrip_in_isolated_redis():
    # Root conftest redirects every Redis connection to its temporary Unix socket.
    import redis
    import uuid

    user = "bookmark-icon-test-" + uuid.uuid4().hex
    client = redis.Redis(decode_responses=True)
    saved = S.upsert_bookmark(client, user, url="https://example.test", icon_url="https://example.test/180.png")
    assert json.loads(client.get(S._key(user)))[0]["iconUrl"] == saved["iconUrl"]
    client.close()
    reopened = redis.Redis(decode_responses=True)
    assert S.list_bookmarks(reopened, user) == [saved]
    assert S.delete_bookmark(reopened, user, saved["id"])
    reopened.close()
