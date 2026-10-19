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


def test_folders_legacy_move_rename_delete_and_restart():
    redis = FakeRedis()
    legacy = [{"id": "old-1", "url": "https://old.example", "title": "Old"},
              {"id": "old-2", "url": "https://older.example", "folder": "Bookmarks Bar"}]
    redis.set(S._key("probe-folders"), json.dumps(legacy))
    assert all(x["parentFolderId"] is None for x in S.list_bookmarks(redis, "probe-folders"))
    a = S.upsert_bookmark(redis, "probe-folders", record_type="folder", name="A")
    b = S.upsert_bookmark(redis, "probe-folders", record_type="folder", name="B")
    moved = S.upsert_bookmark(redis, "probe-folders", url=legacy[0]["url"], parent_folder_id=a["id"])
    assert moved["id"] == "old-1"
    # An old client editing the title must not clear the new relationship.
    assert S.upsert_bookmark(redis, "probe-folders", url=moved["url"], title="Old client")["parentFolderId"] == a["id"]
    renamed = S.upsert_bookmark(redis, "probe-folders", record_type="folder", bookmark_id=a["id"], name="Renamed")
    assert renamed["createdAt"] == a["createdAt"]
    assert S.upsert_bookmark(redis, "probe-folders", url=moved["url"], parent_folder_id=b["id"])["parentFolderId"] == b["id"]
    assert S.delete_bookmark(redis, "probe-folders", b["id"])
    restarted = FakeRedis(); restarted.values = dict(redis.values)
    items = S.list_bookmarks(restarted, "probe-folders")
    assert len(items) == 3
    assert {x["id"] for x in items if x["type"] == "bookmark"} == {"old-1", "old-2"}
    assert all(x["parentFolderId"] is None for x in items)
    assert next(x for x in items if x["id"] == a["id"])["name"] == "Renamed"


def test_folder_validation_and_nested_children_are_not_lost():
    import pytest
    redis = FakeRedis()
    a = S.upsert_bookmark(redis, "probe-validation", record_type="folder", name="A")
    b = S.upsert_bookmark(redis, "probe-validation", record_type="folder", name="B", parent_folder_id=a["id"])
    for parent in [a["id"], b["id"], "absent"]:
        with pytest.raises(ValueError):
            S.upsert_bookmark(redis, "probe-validation", record_type="folder", bookmark_id=a["id"], name="A", parent_folder_id=parent)
    with pytest.raises(ValueError):
        S.upsert_bookmark(redis, "probe-validation", record_type="folder", name=" ")
    with pytest.raises(ValueError):
        S.upsert_bookmark(redis, "probe-validation", bookmark_id=a["id"], url="https://example.test")
    S.delete_bookmark(redis, "probe-validation", a["id"])
    assert S.list_bookmarks(redis, "probe-validation")[0]["parentFolderId"] is None
    assert S.list_bookmarks(redis, "another-user") == []


def test_folder_transactions_in_isolated_redis():
    import redis
    import uuid
    client = redis.Redis(decode_responses=True)
    user = "probe-folder-test-" + uuid.uuid4().hex
    folder = S.upsert_bookmark(client, user, record_type="folder", name="Nine")
    for i in range(10):
        S.upsert_bookmark(client, user, url=f"https://example.test/{i}", parent_folder_id=folder["id"])
    assert len(S.list_bookmarks(client, user)) == 11
    S.delete_bookmark(client, user, folder["id"])
    items = S.list_bookmarks(client, user)
    assert len(items) == 10 and all(x["parentFolderId"] is None for x in items)
    client.close()
