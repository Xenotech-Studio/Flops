"""资源节点重复连接顶替：REGISTER 前摘除同 (user_id,node_id) 僵尸旧连接，避免 ambiguous_resource_node。"""
import asyncio
import inspect
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from subsystems.resource_node_system.manager import ResourceNodeConnection, ResourceNodeHub  # noqa: E402


class _FakeWS:
    def __init__(self):
        self.closed_with = None

    async def close(self, code=None):
        self.closed_with = code


def _authed_conn(user_id, node_id):
    conn = ResourceNodeConnection(_FakeWS())
    conn.user_id = user_id
    conn.node_id = node_id
    return conn


def test_evict_removes_stale_same_user_and_node():
    async def go():
        hub = ResourceNodeHub()
        old = _authed_conn("u1", "rn_x")
        await hub.add(old)
        new = _authed_conn("u1", "rn_x")

        await hub.evict_duplicate_authed_node(new)

        conns = hub.list_connections()
        assert old not in conns
        assert new not in conns  # evict 只摘旧的，add 是调用方自己的事
        assert old.superseded is True
        assert old.ws.closed_with == 4409

    asyncio.run(go())


def test_evict_leaves_other_users_and_other_nodes_untouched():
    async def go():
        hub = ResourceNodeHub()
        other_user = _authed_conn("u2", "rn_x")
        other_node = _authed_conn("u1", "rn_y")
        await hub.add(other_user)
        await hub.add(other_node)
        new = _authed_conn("u1", "rn_x")

        await hub.evict_duplicate_authed_node(new)

        conns = hub.list_connections()
        assert other_user in conns
        assert other_node in conns
        assert other_user.superseded is False
        assert other_node.superseded is False

    asyncio.run(go())


def test_evict_skips_unauthed_or_unknown_node_id():
    async def go():
        hub = ResourceNodeHub()
        old = _authed_conn("u1", "rn_x")
        await hub.add(old)

        anon = ResourceNodeConnection(_FakeWS())  # 未鉴权：user_id 空
        anon.node_id = "rn_x"
        await hub.evict_duplicate_authed_node(anon)
        assert old in hub.list_connections()
        assert old.superseded is False

        legacy = _authed_conn("u1", "unknown")
        await hub.evict_duplicate_authed_node(legacy)
        assert old in hub.list_connections()
        assert old.superseded is False

    asyncio.run(go())


def test_dedup_prevents_ambiguous_capability_match_after_reconnect():
    """核心场景复现：旧连接卡死未清理，新连接 REGISTER 复用同 node_id——
    顶替后按能力路由应只剩一条，不再是 ambiguous_resource_node。"""
    async def go():
        hub = ResourceNodeHub()
        old = _authed_conn("u1", "rn_x")
        old.capabilities = ["resource.wechat"]
        await hub.add(old)

        new = _authed_conn("u1", "rn_x")
        new.capabilities = ["resource.wechat"]
        await hub.evict_duplicate_authed_node(new)
        await hub.add(new)

        conn, err = hub.pick_connection_for_user_capability("u1", "resource.wechat")
        assert err is None
        assert conn is new

    asyncio.run(go())


def test_disconnect_cleanup_gated_by_superseded_flag():
    """api.py 断线清理块靠 conn.superseded 跳过 mark_resource_node_offline——
    被顶替的旧连接迟到的 disconnect 不该把刚上位的新连接冲成 offline。"""
    from subsystems.resource_node_system import api as rn_api

    src = inspect.getsource(rn_api.resource_node_websocket)
    assert "not conn.superseded" in src


def test_register_frame_evicts_before_adding_to_hub():
    from subsystems.resource_node_system import api as rn_api

    src = inspect.getsource(rn_api._handle_register_frame)
    evict_idx = src.index("evict_duplicate_authed_node")
    add_idx = src.index("resource_node_hub.add(conn)")
    assert evict_idx < add_idx
