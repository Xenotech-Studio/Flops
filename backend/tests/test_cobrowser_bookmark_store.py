import importlib.util
import os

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
