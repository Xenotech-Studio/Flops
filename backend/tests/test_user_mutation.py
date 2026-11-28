from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from infra.sqlite import transaction
from subsystems.auth_system.data import user, user_mutation as mutations


def test_registration_race_and_publication_retry():
    mutations.init_schema()
    uid = "mutation-" + uuid4().hex
    ready = Barrier(2, timeout=5)

    def register(nickname):
        ready.wait()
        try:
            return mutations.mutate_user(
                uid, "create", lambda _: {"id": uid, "nickname": nickname}
            )
        except mutations.UserWriteConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        created = [result for result in executor.map(register, ("first", "second")) if result]
    assert len(created) == 1
    first = created[0]
    assert first.revision == 1
    assert first in mutations.pending_users()

    # Leaving a revision unacknowledged models failure immediately after the
    # SQLite commit. A later worker can still discover the pending work.
    with ThreadPoolExecutor(max_workers=1) as executor:
        assert first in executor.submit(mutations.pending_users).result()

    deleted = mutations.mutate_user(uid, "delete", lambda _: None)
    assert deleted.profile is None
    assert deleted.deletion_archive == first.profile
    recreated = mutations.mutate_user(uid, "create", lambda _: {"id": uid, "k_user_envelope": None})
    assert recreated.revision == 3
    assert mutations.read_user_revision(uid) == recreated
    assert recreated.deletion_archive == first.profile
    assert not mutations.acknowledge_publication(uid, first.revision)
    assert recreated in mutations.pending_users()
    with pytest.raises(mutations.UserWriteConflict):
        mutations.mutate_user(uid, "update", lambda current: current, expected_revision=first.revision)
    assert mutations.acknowledge_publication(uid, recreated.revision)
    assert recreated not in mutations.pending_users()


def test_failed_sql_transaction_leaves_profile_and_pending_revision_unchanged():
    mutations.init_schema()
    uid = "mutation-" + uuid4().hex
    initial = mutations.mutate_user(uid, "create", lambda _: {"id": uid, "k_user_envelope": "original"})
    with pytest.raises(RuntimeError, match="transaction aborted"):
        with transaction(immediate=True):
            mutations.mutate_user(uid, "update", lambda _: {"id": uid, "k_user_envelope": "updated"})
            raise RuntimeError("transaction aborted")
    assert initial in mutations.pending_users()
    assert user.get_user(uid)["k_user_envelope"] == "original"


def test_redis_publication_failure_and_out_of_order_retry(pytestconfig):
    import json

    import redis

    from subsystems.auth_system.user_mirror import publish_user_revision

    client = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=14)
    mutations.init_schema()
    uid = "mirror-" + uuid4().hex
    first = mutations.mutate_user(uid, "create", lambda _: {"id": uid, "nickname": "old"})
    client.set("users:index", "invalid test index")
    with pytest.raises(redis.ResponseError, match="WRONGTYPE"):
        publish_user_revision(client, first)
    assert first in mutations.pending_users()
    assert not client.exists(f"user:{uid}")
    client.delete("users:index")

    deleted = mutations.mutate_user(uid, "delete", lambda _: None)
    current = mutations.mutate_user(uid, "create", lambda _: {"id": uid, "nickname": "new"})
    assert publish_user_revision(client, current)
    assert publish_user_revision(client, deleted)
    assert publish_user_revision(client, first)
    assert json.loads(client.get(f"user:{uid}")) == current.profile
    assert json.loads(client.get(f"user_deleted:{uid}")) == first.profile
    assert client.sismember("users:index", uid)
    assert current not in mutations.pending_users()
