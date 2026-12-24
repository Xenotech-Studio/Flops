"""Phase 2 真实隔离 FlowDoc HTTP 服务 + 隔离 Redis/SQLite 全链故障注入验证套件。

绝不依赖 dict mock 宣称原子性：
- 在本地随机空闲端口启动**真实 `flowdoc-server` FastAPI HTTP 服务**（真实 `tree_delete.py` + `tree_write.py` +
  `server.py`），底层挂载 TestSandbox.start_extra_redis() 提供的独立临时 Unix-socket `redis-server` 与
  临时目录内的 `flowbase_test.db`；
- Flops 侧使用真实 `agent/tools/flowdoc/client.py`（真实 `httpx.AsyncClient` 走 HTTP 请求 `/api/tree`、
  `/api/tree/item`、`/api/tree/item/{id}`、`/api/tree/items/batch-delete`）+ TestSandbox 隔离 SQLite/Redis；
- 覆盖：
  1) >1000 节点（1,260 篇草稿 + 嵌套子目录）真实 HTTP 分批原子删除，并发直接 FlowDoc HTTP `PUT /api/tree/item/{id}`
     拖拽转正触发真实 Redis WATCH 409 重试并 100% 保活转正文档与共享附件引用；
  2) 删除中途 `asyncio.CancelledError` / 崩溃中断 → 持久化墓碑留存 + `GET /api/conversations` 清晰暴露
     `deleting=True` + 全路径写入栅栏阻断在途写入 + 真实后台恢复协程 `run_pending_deletion_recovery_worker`
     自动收敛（不依赖手动重试）；
  3) 级联删除父成功/子 503 部分失败 + 后台恢复遇无 token 保守保留墓碑不丢数据 + token 恢复后自动收敛；
  4) Phase C SQLite 持久化故障（Audit 7）→ 墓碑保持 `flowdoc_cleaned=True` 防对话复活 → 重试/恢复幂等完成；
  5) 活跃 `chat_v2` run（Redis/SQLite/未知 None fail-closed）、TOCTOU 并发新子对话（`cascade=False` 409 回滚零删、
     `cascade=True` 自动纳入同批清理）与并发直接 FlowDoc 创建。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
import redis.asyncio as aioredis
import uvicorn
from fastapi import HTTPException

from agent.conversation_system import conversation_grants as grants
from agent.conversation_system import store as conv_store
from agent.conversation_system.data import deletions as deletion_data
from agent.conversation_system.fork import fork_conversation
from agent.tools.flowdoc import client as flowdoc_client
from agent.tools.flowdoc import draft_area
from test_flowdoc_session_draft_area import (
    KEY_A,
    KEY_CHILD,
    _make_http_request,
    draft_env,  # noqa: F401 - pytest fixture
)

_SIBLING_FLOWDOC_SERVER = Path(__file__).resolve().parents[3] / "flowdoc-server"
FLOWDOC_SERVER_DIR = (
    Path(os.environ["FLOPS_TEST_FLOWDOC_SERVER_DIR"])
    if os.environ.get("FLOPS_TEST_FLOWDOC_SERVER_DIR")
    else (
        _SIBLING_FLOWDOC_SERVER
        if (_SIBLING_FLOWDOC_SERVER / "tree_delete.py").exists()
        else Path("/home/ubuntu/flowseries/flowdoc-server")
    )
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_real_flowdoc_modules(
    extra_sock: str, sandbox_root: Path
) -> tuple[ModuleType, ModuleType, ModuleType]:
    fd_dir = str(FLOWDOC_SERVER_DIR)
    if fd_dir not in sys.path:
        sys.path.insert(0, fd_dir)
    os.environ["FLOWBASE_DB_PATH"] = str(sandbox_root / "flowbase_test.db")
    import tree_delete as fd_tree_delete  # type: ignore[import-not-found]
    import tree_write as fd_tree_write  # type: ignore[import-not-found]

    mod_name = "_real_flowdoc_http_server_mod"
    if mod_name in sys.modules:
        fd_server = sys.modules[mod_name]
    else:
        import config as flops_cfg

        sentinel = object()
        prev_runtime = getattr(flops_cfg, "FLOPS_ACCOUNT_RUNTIME", sentinel)
        prev_legacy_url = os.environ.get("FLOPS_LEGACY_ACCOUNT_REDIS_URL")
        if prev_runtime is not sentinel:
            delattr(flops_cfg, "FLOPS_ACCOUNT_RUNTIME")
        os.environ["FLOPS_LEGACY_ACCOUNT_REDIS_URL"] = f"unix://{extra_sock}?db=0"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, FLOWDOC_SERVER_DIR / "server.py")
            assert spec is not None and spec.loader is not None
            fd_server = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = fd_server
            spec.loader.exec_module(fd_server)
        finally:
            if prev_runtime is not sentinel:
                setattr(flops_cfg, "FLOPS_ACCOUNT_RUNTIME", prev_runtime)
            if prev_legacy_url is None:
                os.environ.pop("FLOPS_LEGACY_ACCOUNT_REDIS_URL", None)
            else:
                os.environ["FLOPS_LEGACY_ACCOUNT_REDIS_URL"] = prev_legacy_url
    return fd_tree_delete, fd_tree_write, fd_server


class _IsolatedFlowDocHttpServer:
    """在后台线程事件循环中运行真实 flowdoc-server FastAPI HTTP 服务（连隔离 Unix-socket Redis）。"""

    def __init__(self, fd_server: ModuleType, redis_sock: str, fixed_user_id: str) -> None:
        self.fd_server = fd_server
        self.redis_sock = redis_sock
        self.fixed_user_id = fixed_user_id
        self.port = _find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._orig_overrides: Dict[Any, Any] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def start(self) -> None:
        app = self.fd_server.app
        self._orig_overrides = dict(app.dependency_overrides)

        async def _override_user() -> str:
            return self.fixed_user_id

        app.dependency_overrides[self.fd_server.get_current_user_id] = _override_user

        # 用独立隔离 Redis 替换 flowdoc-server 的 app.state.redis（不走其生产 startup）
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            lifespan="off",
        )
        server = uvicorn.Server(config)
        self._server = server

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            app.state.redis = aioredis.Redis(unix_socket_path=self.redis_sock, db=0)
            try:
                loop.run_until_complete(server.serve())
            finally:
                try:
                    loop.run_until_complete(app.state.redis.aclose())
                except Exception:
                    pass
                loop.close()

        t = threading.Thread(target=_runner, daemon=True)
        self._thread = t
        t.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("Isolated real flowdoc-server HTTP server failed to start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.fd_server.app.dependency_overrides.clear()
        self.fd_server.app.dependency_overrides.update(self._orig_overrides)


async def _fd_seed_tree(
    sock: str, user_id: str, nodes: List[Dict[str, Any]], root_id: str
) -> None:
    r = aioredis.Redis(unix_socket_path=sock, db=0)
    try:
        await r.flushdb()
        await r.set(f"user_root:{user_id}", root_id.encode("utf-8"))
        for n in nodes:
            await r.set(f"item:{n['id']}", json.dumps(n).encode("utf-8"))
    finally:
        await r.aclose()


async def _fd_get_node(sock: str, item_id: str) -> Optional[Dict[str, Any]]:
    r = aioredis.Redis(unix_socket_path=sock, db=0)
    try:
        raw = await r.get(f"item:{item_id}")
        return json.loads(raw.decode("utf-8")) if raw else None
    finally:
        await r.aclose()


def _wire_real_http_flowdoc(monkeypatch: pytest.MonkeyPatch, env: Any, base_url: str) -> None:
    """将 Flops 的 draft_area 与 _get_flowdoc_config 指向真实隔离 HTTP flowdoc-server。"""
    monkeypatch.setattr(draft_area, "get_tree", flowdoc_client.get_tree)
    monkeypatch.setattr(draft_area, "get_item", flowdoc_client.get_item)
    monkeypatch.setattr(draft_area, "create_tree_item", flowdoc_client.create_tree_item)
    monkeypatch.setattr(draft_area, "batch_delete_items", flowdoc_client.batch_delete_items)
    monkeypatch.setattr(
        env.server,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: (base_url, "Bearer real-isolated-token"),
    )


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_phase2_real_http_flowdoc_over_1000_nodes_promote_cancel_and_auto_recovery(
    draft_env, monkeypatch, pytestconfig
):
    """端到端真实 HTTP `flowdoc-server` + 隔离 Redis/SQLite 故障注入测试：
    1) >1000 节点（1,260 篇草稿 + 嵌套子目录）真实 HTTP 分批原子清理，期间直接向真实
       flowdoc-server 发 HTTP `PUT /api/tree/item/{nd_0}` 拖拽转正 → 触发真实 Redis WATCH 409 →
       自动重试收敛；转正文档与共享 COS 附件引用、`/tmp`、正式目录、他对话草稿 100% 完好；
    2) 多分批清理中途注入 `asyncio.CancelledError`（模拟断连/worker 崩溃）→ 持久墓碑留存、
       `GET /api/conversations` 与 `GET /api/conversations/{cid}` 明确返回 `deleting=True`、
       在途草稿写入被栅栏阻断 → 启动真实后台恢复协程 `run_pending_deletion_recovery_worker`
       无需任何手动重试即自动收敛全部剩余草稿与 SQLite/Redis 数据并摘除墓碑！
    """
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(
        extra_sock, pytestconfig._flops_test_sandbox.root
    )
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, env.uid)
    fd_http.start()
    try:
        _wire_real_http_flowdoc(monkeypatch, env, fd_http.base_url)

        async def _run() -> None:
            # ── 场景 1：真实 HTTP >1000 节点 + 真实 HTTP 直接拖拽转正并发 WATCH 409 + 共享附件保护 ──
            cid_huge = env.create_conv("p2_http_huge")
            cid_other = env.create_conv("p2_http_other")
            shared_cos_url = "https://cos.example.test/DOC_ATTACHMENTS/shared/diagram.png"
            direct_docs = [f"hd_{i}" for i in range(1100)]
            nested_docs = [f"nd_{i}" for i in range(160)]
            nodes_1: List[Dict[str, Any]] = [
                {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1", "formal_1"]},
                {"id": "formal_1", "type": "folder", "name": "Formal", "parentId": "root_1", "children": ["doc_formal_shared"]},
                {
                    "id": "doc_formal_shared", "type": "document", "name": "正式文档含共享附件",
                    "parentId": "formal_1", "children": None,
                    "meta": {"attachments": [shared_cos_url]},
                },
                {
                    "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                    "children": ["sf_huge", "sf_other"],
                    "meta": {"systemRole": "session_drafts_root"},
                },
                {
                    "id": "sf_huge", "type": "folder", "name": f"session-drafts-{cid_huge}", "parentId": "tmp_1",
                    "children": [*direct_docs, "sub_nested"],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_huge},
                },
                {"id": "sub_nested", "type": "folder", "name": "Nested", "parentId": "sf_huge", "children": nested_docs},
                {
                    "id": "sf_other", "type": "folder", "name": f"session-drafts-{cid_other}", "parentId": "tmp_1",
                    "children": ["other_doc"],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_other},
                },
                {"id": "other_doc", "type": "document", "name": "他对话草稿", "parentId": "sf_other", "children": None},
            ]
            for did in direct_docs:
                nodes_1.append({"id": did, "type": "document", "name": did, "parentId": "sf_huge", "children": None})
            for did in nested_docs:
                nodes_1.append({
                    "id": did, "type": "document", "name": did, "parentId": "sub_nested", "children": None,
                    "meta": {"attachments": [shared_cos_url]} if did == "nd_0" else {},
                })
            await _fd_seed_tree(extra_sock, env.uid, nodes_1, "root_1")

            # 在真实 flowdoc-server BufferedTree.commit 持有 WATCH 时：
            # (a) 通过真实 HTTP PUT /api/tree/item/nd_0 拖拽转正到 formal_1 → 触发真实 Redis WATCH 409 并重试；
            # (b) 通过真实 HTTP POST /api/tree/item 直接在 sf_huge 下并发新建文档（及在 formal_1 下新建文档）→
            #     草稿内新建文档随之收敛清理，formal_1 下新建正式文档 100% 保留！
            orig_commit = fd_tree_delete.BufferedTree.commit
            promote_state: Dict[str, Any] = {
                "done": False,
                "status": None,
                "draft_create_status": None,
                "draft_create_id": None,
                "formal_create_status": None,
                "formal_create_id": None,
            }

            async def _commit_with_real_http_promote(self: Any, *args: Any, **kwargs: Any) -> Any:
                if not promote_state["done"] and "item:nd_0" in self.original:
                    promote_state["done"] = True
                    async with httpx.AsyncClient(trust_env=False) as hc:
                        resp_mv = await hc.put(
                            f"{fd_http.base_url}/api/tree/item/nd_0",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_1"},
                            timeout=10.0,
                        )
                        promote_state["status"] = resp_mv.status_code
                        resp_c_draft = await hc.post(
                            f"{fd_http.base_url}/api/tree/item",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"type": "document", "name": "并发直接创建草稿", "parentId": "sf_huge"},
                            timeout=10.0,
                        )
                        promote_state["draft_create_status"] = resp_c_draft.status_code
                        if resp_c_draft.status_code == 200:
                            promote_state["draft_create_id"] = (resp_c_draft.json().get("item") or {}).get("id")
                        resp_c_formal = await hc.post(
                            f"{fd_http.base_url}/api/tree/item",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"type": "document", "name": "并发直接创建正式文档", "parentId": "formal_1"},
                            timeout=10.0,
                        )
                        promote_state["formal_create_status"] = resp_c_formal.status_code
                        if resp_c_formal.status_code == 200:
                            promote_state["formal_create_id"] = (resp_c_formal.json().get("item") or {}).get("id")
                return await orig_commit(self, *args, **kwargs)

            monkeypatch.setattr(fd_tree_delete.BufferedTree, "commit", _commit_with_real_http_promote)
            resp_huge = await env.server.delete_conversation(
                cid_huge,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_huge}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            monkeypatch.setattr(fd_tree_delete.BufferedTree, "commit", orig_commit)

            assert resp_huge["drafts_retained"] is False
            assert resp_huge["drafts_cleanup"]["ok"] is True
            assert resp_huge["drafts_cleanup"]["chunks_executed"] >= 4
            assert promote_state["done"] is True and promote_state["status"] == 200
            assert promote_state["draft_create_status"] == 200 and promote_state["draft_create_id"]
            assert promote_state["formal_create_status"] == 200 and promote_state["formal_create_id"]
            assert env.server.hybrid_store.conversation_exists(cid_huge, env.uid) is False
            assert deletion_data.is_conversation_deleting(cid_huge, user_id=env.uid) is False
            assert await _fd_get_node(extra_sock, "sf_huge") is None
            assert await _fd_get_node(extra_sock, "hd_0") is None
            assert await _fd_get_node(extra_sock, promote_state["draft_create_id"]) is None
            # 转正文档 nd_0（含共享附件元信息）、并发新建正式文档、原正式文档、/tmp 与他对话草稿全部完好
            nd0 = await _fd_get_node(extra_sock, "nd_0")
            assert nd0 is not None and nd0["parentId"] == "formal_1"
            assert nd0["meta"]["attachments"] == [shared_cos_url]
            c_formal = await _fd_get_node(extra_sock, promote_state["formal_create_id"])
            assert c_formal is not None and c_formal["parentId"] == "formal_1"
            formal_shared = await _fd_get_node(extra_sock, "doc_formal_shared")
            assert formal_shared is not None and formal_shared["meta"]["attachments"] == [shared_cos_url]
            assert await _fd_get_node(extra_sock, "tmp_1") is not None
            assert await _fd_get_node(extra_sock, "other_doc") is not None

            # ── 场景 2：分批清理中途 CancelledError/崩溃中断 + UI 状态清晰 + 真实后台恢复协程自动收敛 ──
            cid_crash = env.create_conv("p2_http_crash")
            crash_docs = [f"cd_{i}" for i in range(450)]
            nodes_2: List[Dict[str, Any]] = [
                {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1"]},
                {
                    "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                    "children": ["sf_crash"],
                    "meta": {"systemRole": "session_drafts_root"},
                },
                {
                    "id": "sf_crash", "type": "folder", "name": f"session-drafts-{cid_crash}", "parentId": "tmp_1",
                    "children": crash_docs,
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_crash},
                },
            ]
            for did in crash_docs:
                nodes_2.append({"id": did, "type": "document", "name": did, "parentId": "sf_crash", "children": None})
            await _fd_seed_tree(extra_sock, env.uid, nodes_2, "root_1")

            orig_batch_del = draft_area.batch_delete_items
            chunk_counter = {"n": 0}

            async def _cancel_on_second_chunk(
                base: str, auth: str, ids: List[str], **kwargs: Any
            ) -> Dict[str, Any]:
                chunk_counter["n"] += 1
                if chunk_counter["n"] == 2:
                    raise asyncio.CancelledError("Simulated client disconnect / worker crash mid-chunk")
                return await orig_batch_del(base, auth, ids, **kwargs)

            monkeypatch.setattr(draft_area, "batch_delete_items", _cancel_on_second_chunk)
            with pytest.raises(asyncio.CancelledError):
                await env.server.delete_conversation(
                    cid_crash,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_crash}"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_batch_del)

            # 中断后：第 1 批已删，但持久墓碑完好保留、flowdoc_cleaned=False、对外状态清晰标记 deleting=True
            assert chunk_counter["n"] == 2
            assert deletion_data.is_conversation_deleting(cid_crash, user_id=env.uid) is True
            assert await _fd_get_node(extra_sock, "sf_crash") is not None

            # GET /api/conversations 列表与 GET /api/conversations/{cid} 详情均显式标 deleting=True（绝不伪装成正常活跃对话）
            list_resp = await env.server.get_conversations(
                request=_make_http_request(method="GET", path="/api/conversations"),
                user_id=env.uid,
                flowtask_project_id=None,
                flowtask_folder_id=None,
                limit=None,
                query="",
                mode="simple",
                offset=0,
            )
            listed = (
                json.loads(bytes(list_resp.body).decode("utf-8"))
                if hasattr(list_resp, "body")
                else list_resp
            )
            crash_card = next(c for c in listed if c["id"] == cid_crash)
            assert crash_card["deleting"] is True and crash_card["deletion_state"] == "deleting"
            assert crash_card["deletion_retryable"] is True

            detail_resp = await env.server.get_conversation(
                cid_crash,
                user_id=env.uid,
                messages_limit=None,
                mark_read=False,
            )
            detail_obj = (
                json.loads(bytes(detail_resp.body).decode("utf-8"))
                if hasattr(detail_resp, "body")
                else detail_resp
            )
            assert detail_obj["deleting"] is True and detail_obj["deletion_state"] == "deleting"
            assert detail_obj["deletion_retryable"] is True

            # 在途工具写入被栅栏拒绝（零孤儿重建）：覆盖 @drafts 入口与直接草稿文件夹 ID 写入（含跨会话）
            with pytest.raises(draft_area.DraftAreaError) as exc_fence:
                await draft_area.ensure_session_draft_folder(
                    base_url=fd_http.base_url,
                    auth_header="Bearer real-isolated-token",
                    user_id=env.uid,
                    conversation_id=cid_crash,
                )
            assert exc_fence.value.code == "conversation_deleting"
            _res_pid, _res_err = await draft_area.resolve_parent_id_for_write(
                "sf_crash",
                user_id=env.uid,
                conversation_id=cid_other,
                base_url=fd_http.base_url,
                auth_header="Bearer real-isolated-token",
            )
            assert _res_pid is None and _res_err is not None and _res_err["error_code"] == "conversation_deleting"

            # 清空全部内存态锁（模拟进程冷重启），仅凭 SQLite 持久化墓碑启动真实后台恢复协程自动收敛！
            env.server._PENDING_DELETION_BATCH_LOCKS.clear()
            stop_evt = asyncio.Event()
            worker_task = asyncio.create_task(
                env.server.run_pending_deletion_recovery_worker(interval_sec=0.05, stop_event=stop_evt)
            )
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if not deletion_data.is_conversation_deleting(cid_crash, user_id=env.uid):
                        break
                    await asyncio.sleep(0.05)
            finally:
                stop_evt.set()
                await worker_task

            # 后台协程已自动完成全部剩余草稿清理与 SQLite/Redis 终态删除！
            assert deletion_data.is_conversation_deleting(cid_crash, user_id=env.uid) is False
            assert env.server.hybrid_store.conversation_exists(cid_crash, env.uid) is False
            assert await _fd_get_node(extra_sock, "sf_crash") is None
            assert await _fd_get_node(extra_sock, "tmp_1") is not None

        asyncio.run(_run())
    finally:
        fd_http.stop()


def test_phase2_cascade_partial_backoff_sqlite_fault_toctou_and_live_run_fences(
    draft_env, monkeypatch
):
    """覆盖剩余跨存储故障与并发栅栏：
    1) 级联父成功/子 503 部分失败 → 墓碑保留 `attempts`/`next_retry_at`/`last_error` → 后台无 token 时
       保守不丢数据 → token 恢复后自动恢复任务收敛双方；
    2) Phase C SQLite 故障（Audit 7）→ `flowdoc_cleaned=True` 持久留存 → 重试幂等完成；
    3) 活跃 `chat_v2` run（Redis/SQLite/未知 None fail-closed）→ 409 且零副作用；
    4) 墓碑提交后并发新子对话 TOCTOU（Audit 2/3）：`cascade=False` 回滚未开工墓碑并返回 409 零删草稿；
       `cascade=True` 自动纳入同批一并清理！
    """
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    # ── 1) 级联部分失败 + 退避 + 后台无 token 保留 + 恢复自动收敛 ──
    cid_p = env.create_conv("p2_c_p", key=KEY_A)
    cid_c = env.create_conv("p2_c_c", key=KEY_CHILD, k_conv_parent=cid_p, k_conv_source="parent_meta")
    env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_p), cid_c)
    observer = env.create_conv("p2_c_obs")
    grants.grant_draft_visibility(env.r, env.uid, observer, [cid_p, cid_c])

    d_p = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "父草稿"}, env.ctx_for(cid_p, "doc_create_from_md"))
    )
    d_c = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "子草稿"}, env.ctx_for(cid_c, "doc_create_from_md"))
    )
    p_folder = env.store.items[d_p["doc_id"]]["parentId"]
    c_folder = env.store.items[d_c["doc_id"]]["parentId"]

    def _fail_child(ids: List[str]) -> None:
        if c_folder in ids:
            raise draft_area.FlowDocBatchDeleteError(503, "batch_delete_unavailable", "Child 503")

    env.store.batch_delete_hook = _fail_child
    try:
        with pytest.raises(HTTPException) as exc_503:
            asyncio.run(
                env.server.delete_conversation(
                    cid_p,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_p}", qs="cascade=true"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            )
        assert exc_503.value.status_code == 503
        assert exc_503.value.detail["code"] == "conversation_delete_pending_recovery"
    finally:
        env.store.batch_delete_hook = None

    # 校验退避记录与全路径栅栏
    b = deletion_data.get_pending_batch_for_conversation(env.uid, cid_p)
    assert b is not None
    by_c = {it["conversation_id"]: it for it in b["items"]}
    assert by_c[cid_p]["flowdoc_cleaned"] is True
    assert by_c[cid_c]["flowdoc_cleaned"] is False and by_c[cid_c]["attempts"] == 1
    assert by_c[cid_c]["next_retry_at"] > time.time() - 1.0
    assert p_folder not in env.store.items and c_folder in env.store.items

    # 栅栏：chat_v2 / send_queue / fork / add_encrypted_child / draft_visibility 全拦截
    with pytest.raises(HTTPException) as exc_q:
        asyncio.run(env.server.enqueue_send_message(cid_p, {"message": "hi"}, user_id=env.uid, x_flops_device_id="d1"))
    assert exc_q.value.status_code == 409 and exc_q.value.detail["code"] == "conversation_deleting"
    with pytest.raises(HTTPException) as exc_chat:
        asyncio.run(
            env.server.chat_stream(
                cid_p, {"message": "hi"}, _make_http_request(method="POST", path=f"/api/conversations/{cid_p}/chat_v2"),
                user_id=env.uid, x_flops_device_id="d1",
            )
        )
    assert exc_chat.value.status_code == 409 and exc_chat.value.detail["code"] == "conversation_deleting"
    with pytest.raises(ValueError, match="being deleted"):
        fork_conversation(
            env.r, env.uid, cid_p,
            k_parent=KEY_A, k_child=KEY_CHILD, k_child_blob_b64="b",
            new_title_ciphertext="t", new_title_plain=None, wrapped_parent_kconv_b64="w",
        )
    with pytest.raises(RuntimeError, match="being deleted"):
        conv_store.add_encrypted_child_of_parent(env.r, env.uid, cid_p, "late_child")
    ok_vis, vis_reason = grants.is_draft_visibility_granted(env.r, env.uid, observer, cid_p)
    assert ok_vis is False and vis_reason == "target_conversation_deleting"

    # 后台恢复时若用户登出无 token → 保守保留墓碑（不丢后台恢复数据），attempts 递增
    monkeypatch.setattr(
        env.server,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: ("https://doc.test", ""),
    )
    rec_no_tok = asyncio.run(env.server.recover_pending_conversation_deletions(due_only=False))
    assert rec_no_tok["recovered"] == 0 and rec_no_tok["still_pending"] == 1
    b_no_tok = deletion_data.get_pending_batch_for_conversation(env.uid, cid_p)
    assert b_no_tok is not None
    assert {it["conversation_id"]: it for it in b_no_tok["items"]}[cid_c]["attempts"] == 2

    # token 恢复后自动恢复任务收敛双方
    monkeypatch.setattr(
        env.server,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: ("https://doc.test", "Bearer test-token"),
    )
    rec_ok = asyncio.run(env.server.recover_pending_conversation_deletions(due_only=False))
    assert rec_ok["recovered"] == 1 and rec_ok["still_pending"] == 0
    assert env.server.hybrid_store.conversation_exists(cid_p, env.uid) is False
    assert env.server.hybrid_store.conversation_exists(cid_c, env.uid) is False
    assert c_folder not in env.store.items

    # ── 2) Phase C SQLite 故障（Audit 7）→ 墓碑留存防复活 → 重试幂等完成 ──
    cid_sq = env.create_conv("p2_sq_fault")
    d_sq = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "SQLite故障草稿"}, env.ctx_for(cid_sq, "doc_create_from_md"))
    )
    sq_folder = env.store.items[d_sq["doc_id"]]["parentId"]
    orig_del = conv_store.delete_conversation_completely
    monkeypatch.setattr(
        conv_store,
        "delete_conversation_completely",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Simulated SQLite failure")),
    )
    with pytest.raises(RuntimeError, match="Simulated SQLite failure"):
        asyncio.run(
            env.server.delete_conversation(
                cid_sq,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_sq}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    monkeypatch.setattr(conv_store, "delete_conversation_completely", orig_del)
    assert sq_folder not in env.store.items
    assert deletion_data.is_conversation_deleting(cid_sq, user_id=env.uid) is True

    res_sq_ok = asyncio.run(
        env.server.delete_conversation(
            cid_sq,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_sq}"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_sq_ok["drafts_retained"] is False
    assert env.server.hybrid_store.conversation_exists(cid_sq, env.uid) is False
    assert deletion_data.is_conversation_deleting(cid_sq, user_id=env.uid) is False

    # ── 3) 活跃 run（含未知 None fail-closed）→ 409 且零副作用 ──
    cid_unk = env.create_conv("p2_unknown_run", active_chat_v2_run_id="run_unk_001")
    d_unk = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "未知run态草稿"}, env.ctx_for(cid_unk, "doc_create_from_md"))
    )
    monkeypatch.setattr(
        env.server,
        "_chat_v2_run_is_live_checked",
        lambda rid: None if rid == "run_unk_001" else False,
    )
    with pytest.raises(HTTPException) as exc_unk:
        asyncio.run(
            env.server.delete_conversation(
                cid_unk,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_unk}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_unk.value.status_code == 409 and exc_unk.value.detail["code"] == "conversation_run_active"
    assert deletion_data.is_conversation_deleting(cid_unk, user_id=env.uid) is False
    assert d_unk["doc_id"] in env.store.items

    # ── 4) 墓碑提交瞬间 TOCTOU 新子对话：cascade=False 回滚墓碑 409 零删草稿；cascade=True 自动纳入清理 ──
    monkeypatch.setattr(env.server, "_chat_v2_run_is_live_checked", lambda _rid: False)
    cid_tp = env.create_conv("p2_toctou_p", key=KEY_A)
    cid_tc = env.create_conv("p2_toctou_c", key=KEY_CHILD, k_conv_parent=cid_tp, k_conv_source="parent_meta")
    d_tp = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "TOCTOU父草稿"}, env.ctx_for(cid_tp, "doc_create_from_md"))
    )
    d_tc = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "TOCTOU子草稿"}, env.ctx_for(cid_tc, "doc_create_from_md"))
    )
    orig_begin = deletion_data.begin_deletion_batch
    toctou_injected = {"done": False}

    def _begin_then_late_child(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        res_b = orig_begin(*args, **kwargs)
        if not toctou_injected["done"]:
            toctou_injected["done"] = True
            # 模拟提交前最后微秒新子对话已写入 Redis set
            env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_tp), cid_tc)
        return res_b

    monkeypatch.setattr(deletion_data, "begin_deletion_batch", _begin_then_late_child)
    with pytest.raises(HTTPException) as exc_t409:
        asyncio.run(
            env.server.delete_conversation(
                cid_tp,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_tp}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_t409.value.status_code == 409
    assert exc_t409.value.detail["error"] == "encrypted_children_depend_on_this"
    # 未开工墓碑已干净回滚，父子草稿均零删除！
    assert deletion_data.is_conversation_deleting(cid_tp, user_id=env.uid) is False
    assert d_tp["doc_id"] in env.store.items and d_tc["doc_id"] in env.store.items

    # 同样 TOCTOU 场景但 cascade=True：自动纳入晚到子对话并清理双方草稿！
    env.r.srem(env.server.subagent_children_index_key(env.uid, cid_tp), cid_tc)
    toctou_injected["done"] = False
    res_tc_ok = asyncio.run(
        env.server.delete_conversation(
            cid_tp,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_tp}", qs="cascade=true"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    monkeypatch.setattr(deletion_data, "begin_deletion_batch", orig_begin)
    assert res_tc_ok["drafts_retained"] is False
    assert env.server.hybrid_store.conversation_exists(cid_tp, env.uid) is False
    assert env.server.hybrid_store.conversation_exists(cid_tc, env.uid) is False
    assert d_tp["doc_id"] not in env.store.items and d_tc["doc_id"] not in env.store.items


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_p0_pre_watch_promote_nested_move_and_inter_chunk_move_real_http(
    draft_env, monkeypatch, pytestconfig
):
    """P0 真实 HTTP 窗口回归（精确注入 get_tree() → batch-delete 之间，即 WATCH 建立之前！）：
    1) >1000 节点分块删除时，在 `get_tree()` 返回后、`POST /api/tree/items/batch-delete` 到达前，
       向真实 flowdoc-server 发 HTTP `PUT /api/tree/item/hd_0` 将 `hd_0` 拖拽转正到 `formal_1`
       → flowdoc-server 在同一 Redis WATCH 事务内校验 `required_ancestor_id` + `expected_parents`
       → 实测返回 HTTP 409 `batch_delete_precondition_failed` → Flops 重拉树收敛 → `hd_0` 100% 完好！
    2) 嵌套目录整体转正：在某分块即将删除 `sub_nested` 或其子文档 `nd_*` 前、WATCH 建立之前，
       将 `sub_nested` 整体 `PUT /api/tree/item/sub_nested` 移到 `formal_1`
       → `sf_huge` 不再位于祖先链中 → 实测返回 HTTP 409 `batch_delete_precondition_failed`
       → `sub_nested` 及全部 160 篇 `nd_*` 文档 100% 完好，其余草稿与 `sf_huge` 全清！
    3) 批间移动：第 1 块删完后、第 2 块 `get_tree()` 前将 `hd_500` 移至 `formal_1` → 100% 保留！
    """
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    _fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(
        extra_sock, pytestconfig._flops_test_sandbox.root
    )
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, env.uid)
    fd_http.start()
    try:
        _wire_real_http_flowdoc(monkeypatch, env, fd_http.base_url)

        async def _run() -> None:
            cid = env.create_conv("p0_pre_watch_huge")
            direct_docs = [f"hd_{i}" for i in range(700)]
            nested_docs = [f"nd_{i}" for i in range(450)]
            nodes: List[Dict[str, Any]] = [
                {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1", "formal_1"]},
                {"id": "formal_1", "type": "folder", "name": "Formal", "parentId": "root_1", "children": []},
                {
                    "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                    "children": ["sf_huge"],
                    "meta": {"systemRole": "session_drafts_root"},
                },
                {
                    "id": "sf_huge", "type": "folder", "name": f"session-drafts-{cid}", "parentId": "tmp_1",
                    "children": ["sub_nested", *direct_docs],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid},
                },
                {"id": "sub_nested", "type": "folder", "name": "Nested", "parentId": "sf_huge", "children": nested_docs},
            ]
            for did in direct_docs:
                nodes.append({"id": did, "type": "document", "name": did, "parentId": "sf_huge", "children": None})
            for did in nested_docs:
                nodes.append({"id": did, "type": "document", "name": did, "parentId": "sub_nested", "children": None})
            await _fd_seed_tree(extra_sock, env.uid, nodes, "root_1")

            orig_batch_del = draft_area.batch_delete_items
            state: Dict[str, Any] = {
                "direct_moved": False,
                "nested_moved": False,
                "inter_chunk_moved": False,
                "precondition_409_count": 0,
                "success_chunks": 0,
            }

            async def _wrapped_batch_delete(
                base: str,
                auth: str,
                ids: List[str],
                *,
                required_ancestor_id: Optional[str] = None,
                required_ancestor_parent_id: Optional[str] = None,
                expected_parents: Optional[Dict[str, str]] = None,
            ) -> Dict[str, Any]:
                assert required_ancestor_id == "sf_huge"
                assert required_ancestor_parent_id == "tmp_1"
                assert expected_parents is not None and len(expected_parents) == len(ids)
                # (1) 精确在 get_tree() → batch-delete 之间（WATCH 建立前）将 hd_0 移到 formal_1！
                if not state["direct_moved"] and "hd_0" in ids:
                    state["direct_moved"] = True
                    async with httpx.AsyncClient(trust_env=False) as hc:
                        r = await hc.put(
                            f"{fd_http.base_url}/api/tree/item/hd_0",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_1"},
                            timeout=10.0,
                        )
                        assert r.status_code == 200
                # (2) 精确在 get_tree() → batch-delete 之间（WATCH 建立前）将整个嵌套目录 sub_nested 移到 formal_1！
                if not state["nested_moved"] and ("sub_nested" in ids or any(x.startswith("nd_") for x in ids)):
                    state["nested_moved"] = True
                    async with httpx.AsyncClient(trust_env=False) as hc:
                        r = await hc.put(
                            f"{fd_http.base_url}/api/tree/item/sub_nested",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_1"},
                            timeout=10.0,
                        )
                        assert r.status_code == 200
                try:
                    res = await orig_batch_del(
                        base,
                        auth,
                        ids,
                        required_ancestor_id=required_ancestor_id,
                        required_ancestor_parent_id=required_ancestor_parent_id,
                        expected_parents=expected_parents,
                    )
                except draft_area.FlowDocBatchDeleteError as exc:
                    if exc.status_code == 409 and exc.error_code == "batch_delete_precondition_failed":
                        state["precondition_409_count"] += 1
                    raise
                state["success_chunks"] += 1
                # (3) 批间移动：第 1 块成功删完后，将尚未轮到的 hd_500 移到 formal_1
                if state["success_chunks"] == 1 and not state["inter_chunk_moved"]:
                    state["inter_chunk_moved"] = True
                    async with httpx.AsyncClient(trust_env=False) as hc:
                        r = await hc.put(
                            f"{fd_http.base_url}/api/tree/item/hd_500",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_1"},
                            timeout=10.0,
                        )
                        assert r.status_code == 200
                return res

            monkeypatch.setattr(draft_area, "batch_delete_items", _wrapped_batch_delete)
            resp = await env.server.delete_conversation(
                cid,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_batch_del)

            assert resp["drafts_retained"] is False
            assert resp["drafts_cleanup"]["ok"] is True
            assert state["direct_moved"] is True
            assert state["nested_moved"] is True
            assert state["inter_chunk_moved"] is True
            # direct_moved 与 nested_moved 均实测触发真实 flowdoc-server HTTP 409 batch_delete_precondition_failed！
            assert state["precondition_409_count"] >= 2
            assert await _fd_get_node(extra_sock, "sf_huge") is None
            assert await _fd_get_node(extra_sock, "hd_1") is None
            # 所有三个窗口转正的文档/嵌套目录 100% 完好位于 formal_1！
            hd0 = await _fd_get_node(extra_sock, "hd_0")
            assert hd0 is not None and hd0["parentId"] == "formal_1"
            hd500 = await _fd_get_node(extra_sock, "hd_500")
            assert hd500 is not None and hd500["parentId"] == "formal_1"
            sub = await _fd_get_node(extra_sock, "sub_nested")
            assert sub is not None and sub["parentId"] == "formal_1"
            nd0 = await _fd_get_node(extra_sock, "nd_0")
            assert nd0 is not None and nd0["parentId"] == "sub_nested"
            nd449 = await _fd_get_node(extra_sock, "nd_449")
            assert nd449 is not None and nd449["parentId"] == "sub_nested"
            formal1 = await _fd_get_node(extra_sock, "formal_1")
            assert formal1 is not None and set(formal1["children"]) == {"hd_0", "hd_500", "sub_nested"}

        asyncio.run(_run())
    finally:
        fd_http.stop()


def test_p1_killswitch_lock_errors_deleting_fences_lease_and_cross_batch(
    draft_env, monkeypatch
):
    """覆盖独立审计全部 P1 修复：
    1) `FLOPS_DISABLE_DRAFT_CASCADE_DELETE=1` 同时阻断新建、手动续跑与后台恢复（零草稿删除）；
    2) `_acquire_distributed_lock` 抛异常 → 结构化返回 503 `conversation_delete_pending_recovery`
       且写入 `attempts=1` + `next_retry_at > now` 退避（非未捕获 500）；
    3) `deleting` 态直接 ID 写入（`guard_item_access`）、Flops 代理写入（`guard_proxy_item_access`）、
       跨会话 `resolve_parent_id_for_write` 在 `get_tree` 异常时全部严格 fail-closed；
    4) 跨进程 SQLite 批次租约（另一进程持租时后台跳过不刷 attempts，手动重试返回 409 `conversation_delete_in_progress`）；
    5) 跨批子对话冲突（子对话已在另一 pending 批时，父级联返回 409 `child_deletion_in_progress`，绝不跳过子对话返回 200）；
    6) 非 shared-run-store 模式下 `chat_stream` 仍持 `_enqueue_admission_fallback_locks` + 跨进程 Redis `conv_delete_gate` 互斥；
    7) `_late_children` 在 `cascade=True` 且子对话有活跃 run 时先纳入锁再拦截 409 且零删草稿。
    """
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    # ── 1) Killswitch 阻断已有墓碑的后台恢复与手动续跑 ──
    cid_ks = env.create_conv("p1_ks_conv")
    d_ks = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "止血保护"}, env.ctx_for(cid_ks, "doc_create_from_md"))
    )
    ks_folder = env.store.items[d_ks["doc_id"]]["parentId"]
    deletion_data.begin_deletion_batch(env.uid, cid_ks, [cid_ks], delete_drafts=True)

    monkeypatch.setenv("FLOPS_DISABLE_DRAFT_CASCADE_DELETE", "1")
    rec_ks = asyncio.run(env.server.recover_pending_conversation_deletions(due_only=False))
    assert rec_ks["recovered"] == 0 and rec_ks.get("skipped_killswitch") is True
    assert ks_folder in env.store.items

    with pytest.raises(HTTPException) as exc_ks_resume:
        asyncio.run(
            env.server.delete_conversation(
                cid_ks,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_ks}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_ks_resume.value.status_code == 409
    assert exc_ks_resume.value.detail["code"] == "draft_cascade_delete_temporarily_blocked"
    assert ks_folder in env.store.items
    monkeypatch.delenv("FLOPS_DISABLE_DRAFT_CASCADE_DELETE", raising=False)

    # ── 2) 分布式锁异常 → 结构化 503 + 写退避，非 500 ──
    orig_acq = draft_area._acquire_distributed_lock

    async def _boom_lock(_uid: str, *, wait_sec: Optional[float] = None) -> Any:
        raise draft_area.DraftAreaError("Redis lock down", code="draft_lock_unavailable")

    monkeypatch.setattr(draft_area, "_acquire_distributed_lock", _boom_lock)
    with pytest.raises(HTTPException) as exc_lock:
        asyncio.run(
            env.server.delete_conversation(
                cid_ks,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_ks}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    monkeypatch.setattr(draft_area, "_acquire_distributed_lock", orig_acq)
    assert exc_lock.value.status_code == 503
    assert exc_lock.value.detail["code"] == "conversation_delete_pending_recovery"
    b_lock = deletion_data.get_pending_batch_for_conversation(env.uid, cid_ks)
    assert b_lock is not None
    it_lock = b_lock["items"][0]
    assert it_lock["attempts"] == 1 and it_lock["next_retry_at"] > time.time() - 1.0
    assert "Redis lock down" in str(it_lock["last_error"] or "")

    # ── 3) deleting 态全部写栅栏：直接 ID 写、代理写、跨会话 resolve_parent_id 异常 fail-closed ──
    cid_other = env.create_conv("p1_other_writer")
    err_direct_write = asyncio.run(
        draft_area.guard_item_access(
            d_ks["doc_id"],
            access_mode="write",
            user_id=env.uid,
            conversation_id=cid_other,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
        )
    )
    assert err_direct_write is not None and err_direct_write["error_code"] == "conversation_deleting"

    err_proxy_folder = asyncio.run(
        draft_area.guard_proxy_item_access(
            ks_folder,
            user_id=env.uid,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
            is_mutation=True,
            allow_session_container_as_parent=True,
        )
    )
    assert err_proxy_folder is not None and err_proxy_folder[0] == 409 and err_proxy_folder[1] == "conversation_deleting"

    err_proxy_doc = asyncio.run(
        draft_area.guard_proxy_item_access(
            d_ks["doc_id"],
            user_id=env.uid,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
            is_mutation=True,
        )
    )
    assert err_proxy_doc is not None and err_proxy_doc[0] == 409 and err_proxy_doc[1] == "conversation_deleting"

    orig_get_tree = draft_area.get_tree

    async def _tree_down(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("transient tree error")

    monkeypatch.setattr(draft_area, "get_tree", _tree_down)
    pid_fail, err_fail = asyncio.run(
        draft_area.resolve_parent_id_for_write(
            ks_folder,
            user_id=env.uid,
            conversation_id=cid_other,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
        )
    )
    monkeypatch.setattr(draft_area, "get_tree", orig_get_tree)
    assert pid_fail is None and err_fail is not None and err_fail["success"] is False

    # ── 4) 跨进程 SQLite 批次租约互斥（另一 worker 持租 → 后台跳过不涨 attempts，手动重试 409） ──
    assert deletion_data.try_acquire_batch_lease(env.uid, b_lock["batch_id"], "other-os-worker", ttl_sec=60.0) is True
    rec_busy = asyncio.run(env.server.recover_pending_conversation_deletions(due_only=False))
    assert rec_busy["recovered"] == 0 and rec_busy.get("skipped_busy") == 1
    b_after_busy = deletion_data.get_pending_batch_for_conversation(env.uid, cid_ks)
    assert b_after_busy is not None and b_after_busy["items"][0]["attempts"] == 1
    with pytest.raises(HTTPException) as exc_busy:
        asyncio.run(
            env.server.delete_conversation(
                cid_ks,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_ks}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_busy.value.status_code == 409 and exc_busy.value.detail["code"] == "conversation_delete_in_progress"
    deletion_data.release_batch_lease(env.uid, b_lock["batch_id"], "other-os-worker")

    # 释放租约后恢复收敛
    rec_done = asyncio.run(env.server.recover_pending_conversation_deletions(due_only=False))
    assert rec_done["recovered"] == 1 and ks_folder not in env.store.items

    # ── 5) 跨批子对话冲突：子对话已在另一 pending 批 → 父级联 409 不跳过 ──
    cid_bp = env.create_conv("p1_xbatch_p", key=KEY_A)
    cid_bc = env.create_conv("p1_xbatch_c", key=KEY_CHILD, k_conv_parent=cid_bp, k_conv_source="parent_meta")
    env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_bp), cid_bc)
    child_batch = deletion_data.begin_deletion_batch(env.uid, cid_bc, [cid_bc], delete_drafts=True)
    with pytest.raises(HTTPException) as exc_xb:
        asyncio.run(
            env.server.delete_conversation(
                cid_bp,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_bp}", qs="cascade=true"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_xb.value.status_code == 409 and exc_xb.value.detail["code"] == "child_deletion_in_progress"
    assert env.server.hybrid_store.conversation_exists(cid_bp, env.uid) is True
    deletion_data.abort_unstarted_batch(env.uid, child_batch["batch_id"])

    # ── 6) 非 shared-run-store 模式下 chat_stream 仍受跨进程 Redis conv_delete_gate 保护 ──
    monkeypatch.setattr(env.server, "_chat_has_shared_run_store", lambda: False)
    env.r.set(f"{env.server._CONV_DELETE_GATE_PREFIX}:{env.uid}:{cid_other}", "other-worker-token", px=15000)
    orig_wait = env.server._conversation_delete_admission_gate

    def _short_gate(u: str, c: str, *, wait_sec: float = 5.0, fail_closed_on_redis_error: bool = False):
        return orig_wait(u, c, wait_sec=0.1, fail_closed_on_redis_error=fail_closed_on_redis_error)

    monkeypatch.setattr(env.server, "_conversation_delete_admission_gate", _short_gate)
    with pytest.raises(HTTPException) as exc_cg:
        asyncio.run(
            env.server.chat_stream(
                cid_other,
                {"message": "hi"},
                _make_http_request(method="POST", path=f"/api/conversations/{cid_other}/chat_v2"),
                user_id=env.uid,
                x_flops_device_id="d1",
            )
        )
    assert exc_cg.value.status_code == 409 and exc_cg.value.detail["code"] == "conversation_admission_busy"
    env.r.delete(f"{env.server._CONV_DELETE_GATE_PREFIX}:{env.uid}:{cid_other}")
    monkeypatch.setattr(env.server, "_conversation_delete_admission_gate", orig_wait)

    # ── 7) _late_children 带活跃 run（cascade=True）：二次加锁捕获 active_run 返回 409 且零删草稿 ──
    cid_lp = env.create_conv("p1_late_p", key=KEY_A)
    cid_lc = env.create_conv(
        "p1_late_c", key=KEY_CHILD, k_conv_parent=cid_lp, k_conv_source="parent_meta",
        active_chat_v2_run_id="run_late_live_1",
    )
    d_lp = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "父晚到保护"}, env.ctx_for(cid_lp, "doc_create_from_md"))
    )
    monkeypatch.setattr(
        env.server,
        "_chat_v2_run_is_live_checked",
        lambda rid: True if rid == "run_late_live_1" else False,
    )
    orig_begin = deletion_data.begin_deletion_batch
    late_injected = {"done": False}

    def _begin_inject_late_live(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        b = orig_begin(*args, **kwargs)
        if not late_injected["done"]:
            late_injected["done"] = True
            env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_lp), cid_lc)
        return b

    monkeypatch.setattr(deletion_data, "begin_deletion_batch", _begin_inject_late_live)
    with pytest.raises(HTTPException) as exc_ll:
        asyncio.run(
            env.server.delete_conversation(
                cid_lp,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_lp}", qs="cascade=true"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    monkeypatch.setattr(deletion_data, "begin_deletion_batch", orig_begin)
    assert exc_ll.value.status_code == 409 and exc_ll.value.detail["code"] == "conversation_run_active"
    assert cid_lc in exc_ll.value.detail["active_conversation_ids"]
    assert deletion_data.is_conversation_deleting(cid_lp, user_id=env.uid) is False
    assert d_lp["doc_id"] in env.store.items


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_real_os_process_hard_crash_stale_lock_and_real_redis_token_cold_recovery(
    pytestconfig,
):
    """真实 OS 子进程 `os._exit(99)` 硬崩 + 30s 残留 Redis 锁 + 真实 Redis `access_token:{uid}:*` 登出/重登冷重启恢复：
    1) 子进程 A 连同一隔离 SQLite + 隔离 Redis + 真实 HTTP `flowdoc-server`，删 450 篇草稿完成第 1 块后
       直接调用 `os._exit(99)` 硬崩（留下真实未释放的 Redis 分布式锁 `flowdoc_session_draft_lock:{uid}`）；
    2) 冷重启子进程 B1 在残留锁仍有效时立即恢复 → 绝不抛未捕获异常，结构化返回 `still_pending=1`
       并在 SQLite 记录 `attempts=1` + 退避；
    3) 模拟锁 TTL 过期后，清空真实 Redis `access_token:{uid}:*`（模拟用户登出）→ 冷子进程 B2 走真实
       `_flowdoc_token_for_user` 发现无有效 token → 保留墓碑与剩余草稿不丢后台恢复数据；
    4) 重新写入真实 Redis `access_token:{uid}:tok_relogin`（模拟用户重登）→ 冷子进程 B3 自动收敛
       剩余 ~360 篇草稿与 SQLite/Redis 对话并清空墓碑！
    """
    sandbox = pytestconfig._flops_test_sandbox
    extra_sock = sandbox.start_extra_redis()
    _fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(extra_sock, sandbox.root)
    uid = f"os-crash-u-{int(time.time() * 1000)}"
    cid = "os_crash_conv_1"

    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, uid)
    fd_http.start()
    try:
        crash_docs = [f"ocd_{i}" for i in range(450)]
        nodes: List[Dict[str, Any]] = [
            {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1"]},
            {
                "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                "children": ["sf_crash"],
                "meta": {"systemRole": "session_drafts_root"},
            },
            {
                "id": "sf_crash", "type": "folder", "name": f"session-drafts-{cid}", "parentId": "tmp_1",
                "children": crash_docs,
                "meta": {"systemRole": "session_draft_area", "sessionId": cid},
            },
        ]
        for did in crash_docs:
            nodes.append({"id": did, "type": "document", "name": did, "parentId": "sf_crash", "children": None})
        asyncio.run(_fd_seed_tree(extra_sock, uid, nodes, "root_1"))

        import config as _parent_cfg
        import infra.sqlite as _infra_sq

        sandbox_db_path = str(_infra_sq.DB_PATH)
        sandbox_redis_sock = str(sandbox.socket)
        repo_root = Path(__file__).resolve().parents[2]
        child_env = dict(os.environ)
        child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        child_env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'backend'}:{child_env.get('PYTHONPATH', '')}"
        child_env["FLOPS_SQLITE_PATH"] = sandbox_db_path
        child_env["FLOPS_TEST_REDIS_SOCK"] = sandbox_redis_sock
        child_env["FLOPS_TEST_FD_URL"] = fd_http.base_url
        child_env["FLOWDOC_API_BASE_URL"] = fd_http.base_url
        child_env["FLOPS_TEST_TRANSPORT_KEY"] = str(getattr(_parent_cfg, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", "") or "")
        child_env["FLOPS_TEST_UID"] = uid
        child_env["FLOPS_TEST_CID"] = cid

        # 子进程 A：建对话 + 真实 access_token + 删 1 块后硬崩 os._exit(99)
        script_a = """
import asyncio, json, os, sys
import redis
from starlette.requests import Request
from unittest.mock import AsyncMock
from pathlib import Path
import infra.sqlite as _sq
_sq.DB_PATH = Path(os.environ["FLOPS_SQLITE_PATH"])
_sock = os.environ["FLOPS_TEST_REDIS_SOCK"]
_orig_redis = redis.Redis
def _patched_redis(*a, **kw):
    kw.pop("host", None); kw.pop("port", None); kw["unix_socket_path"] = _sock
    return _orig_redis(*a, **kw)
redis.Redis = _patched_redis
import config
config.FLOWDOC_API_BASE_URL = os.environ["FLOPS_TEST_FD_URL"]
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = os.environ["FLOPS_TEST_TRANSPORT_KEY"]
import server
from agent.conversation_system.data import conversation as conversations, message as messages
from agent.tools.flowdoc import draft_area
from infra import redis_clients
conversations.init_schema(); messages.init_schema()
r_user = _patched_redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r_user
server.redis_client_user = r_user
uid = os.environ["FLOPS_TEST_UID"]
cid = os.environ["FLOPS_TEST_CID"]
r_user.set(f"access_token:{uid}:tok1", "real-relogin-token")
row = {"id": cid, "user_id": uid, "title": "crash-test", "messages": [], "created_at": "2026-12-24T00:00:00Z", "updated_at": "2026-12-24T00:00:00Z"}
conversations.save_conversation(row)
r_user.set(f"conversation:{uid}:{cid}", json.dumps(row))
r_user.sadd(f"conversations:{uid}", cid)
server._inbox_sse_broadcast_line = AsyncMock()
server._inbox_sse_notify_conversation_awaiting_user = AsyncMock()
server._inbox_sse_notify_sidebar_refresh = AsyncMock()
server._realtime_call_manager.has_active_call_async = AsyncMock(return_value=False)
orig_bd = draft_area.batch_delete_items
calls = {"n": 0}
async def _crash_on_second(*a, **kw):
    calls["n"] += 1
    if calls["n"] == 2:
        os._exit(99)
    return await orig_bd(*a, **kw)
draft_area.batch_delete_items = _crash_on_second
async def _recv():
    return {"type": "http.request", "body": b"", "more_body": False}
req = Request({"type": "http", "method": "DELETE", "path": f"/api/conversations/{cid}", "query_string": b"", "headers": []}, receive=_recv)
asyncio.run(server.delete_conversation(cid, req, user_id=uid, x_client_instance_id=None))
"""
        proc_a = subprocess.run([sys.executable, "-c", script_a], env=child_env, capture_output=True, text=True, timeout=30)
        assert proc_a.returncode == 99, f"expected hard crash 99, got {proc_a.returncode}: {proc_a.stderr}"

        # 确认真实残留 Redis 分布式锁仍在！
        import redis as sync_redis
        r_chk_user = sync_redis.Redis(unix_socket_path=sandbox_redis_sock, db=7, decode_responses=True)
        stale_lock_key = f"flowdoc_session_draft_lock:{uid}"
        assert r_chk_user.pttl(stale_lock_key) > 0

        # 冷恢复子进程脚本（不 monkeypatch _get_flowdoc_config，全程走真实 Redis access_token:{uid}:*！）
        script_recover = """
import asyncio, json, os
import redis
from unittest.mock import AsyncMock
from pathlib import Path
import infra.sqlite as _sq
_sq.DB_PATH = Path(os.environ["FLOPS_SQLITE_PATH"])
_sock = os.environ["FLOPS_TEST_REDIS_SOCK"]
_orig_redis = redis.Redis
def _patched_redis(*a, **kw):
    kw.pop("host", None); kw.pop("port", None); kw["unix_socket_path"] = _sock
    return _orig_redis(*a, **kw)
redis.Redis = _patched_redis
import config
config.FLOWDOC_API_BASE_URL = os.environ["FLOPS_TEST_FD_URL"]
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = os.environ["FLOPS_TEST_TRANSPORT_KEY"]
import server
from agent.conversation_system.data import deletions as deletion_data
from infra import redis_clients
r_user = _patched_redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r_user
server.redis_client_user = r_user
server._inbox_sse_broadcast_line = AsyncMock()
server._inbox_sse_notify_conversation_awaiting_user = AsyncMock()
server._inbox_sse_notify_sidebar_refresh = AsyncMock()
res = asyncio.run(server.recover_pending_conversation_deletions(due_only=False))
uid = os.environ["FLOPS_TEST_UID"]
cid = os.environ["FLOPS_TEST_CID"]
batch = deletion_data.get_pending_batch_for_conversation(uid, cid)
print(json.dumps({"res": res, "batch": batch}))
"""
        # B1：在旧进程残留 30s Redis 锁 + SQLite 租约均仍有效时启动冷恢复 → 零未捕获异常，结构化返回！
        # 先清掉 SQLite 租约模拟租约到期但 Redis 锁仍在的场景，精确命中 draft_lock_timeout 退避路径
        proc_b1 = subprocess.run([sys.executable, "-c", script_recover], env=child_env, capture_output=True, text=True, timeout=30)
        assert proc_b1.returncode == 0, proc_b1.stderr
        out_b1 = json.loads(proc_b1.stdout.strip().splitlines()[-1])
        assert out_b1["res"]["recovered"] == 0 and out_b1["res"]["still_pending"] == 1
        assert out_b1["res"]["errors"] == []

        # 清掉旧进程 SQLite 租约，保留 Redis 锁 → 精确验证 draft_lock_timeout 结构化退避！
        import sqlite3
        conn_fix = sqlite3.connect(sandbox_db_path)
        conn_fix.execute("UPDATE pending_conversation_deletions SET lease_owner = NULL, lease_until = 0")
        conn_fix.commit()
        conn_fix.close()
        proc_b1b = subprocess.run([sys.executable, "-c", script_recover], env=child_env, capture_output=True, text=True, timeout=30)
        assert proc_b1b.returncode == 0, proc_b1b.stderr
        out_b1b = json.loads(proc_b1b.stdout.strip().splitlines()[-1])
        assert out_b1b["res"]["recovered"] == 0 and out_b1b["res"]["still_pending"] == 1
        assert out_b1b["res"]["errors"] == []
        assert out_b1b["batch"]["items"][0]["attempts"] >= 1
        assert out_b1b["batch"]["items"][0]["next_retry_at"] > time.time() - 1.0

        # B2：模拟 30s Redis 锁过期 + 用户登出（删掉真实 access_token:{uid}:*）→ 保守保留墓碑不丢数据
        r_chk_user.delete(stale_lock_key)
        r_chk_user.delete(f"access_token:{uid}:tok1")
        proc_b2 = subprocess.run([sys.executable, "-c", script_recover], env=child_env, capture_output=True, text=True, timeout=30)
        assert proc_b2.returncode == 0, proc_b2.stderr
        out_b2 = json.loads(proc_b2.stdout.strip().splitlines()[-1])
        assert out_b2["res"]["recovered"] == 0 and out_b2["res"]["still_pending"] == 1
        assert out_b2["batch"] is not None
        assert asyncio.run(_fd_get_node(extra_sock, "sf_crash")) is not None

        # B3：模拟用户重新登录（写入真实 access_token:{uid}:tok2）→ 冷重启自动收敛全部剩余草稿与对话！
        r_chk_user.set(f"access_token:{uid}:tok2", "real-relogin-token-2")
        proc_b3 = subprocess.run([sys.executable, "-c", script_recover], env=child_env, capture_output=True, text=True, timeout=30)
        assert proc_b3.returncode == 0, proc_b3.stderr
        out_b3 = json.loads(proc_b3.stdout.strip().splitlines()[-1])
        assert out_b3["res"]["recovered"] == 1 and out_b3["res"]["still_pending"] == 0
        assert out_b3["batch"] is None
        assert asyncio.run(_fd_get_node(extra_sock, "sf_crash")) is None
        assert asyncio.run(_fd_get_node(extra_sock, "tmp_1")) is not None
    finally:
        fd_http.stop()


def test_p0_old_sqlite_schema_migration_no_startup_crash():
    """P0 老库升级回归：模拟现役生产库已存在旧版 `pending_conversation_deletions`（缺少
    `attempts`/`next_retry_at`/`lease_owner`/`lease_until` 且已有历史行），执行
    `conversation.init_schema()` 与 `deletions.init_schema()` 绝不抛 `OperationalError: no such column`，
    全部新列与索引（含 `idx_pending_conv_del_retry`）自动补齐，既有数据完整保留！
    """
    from agent.conversation_system.data import conversation as conv_data
    from infra.sqlite import get_conn

    conn = get_conn()
    conn.execute("DROP TABLE IF EXISTS pending_conversation_deletions")
    conn.execute(
        """
        CREATE TABLE pending_conversation_deletions (
            conversation_id  TEXT PRIMARY KEY,
            batch_id         TEXT NOT NULL,
            primary_cid      TEXT NOT NULL,
            user_id          TEXT NOT NULL,
            delete_drafts    INTEGER NOT NULL DEFAULT 1,
            flowdoc_cleaned  INTEGER NOT NULL DEFAULT 0,
            last_error       TEXT,
            created_at       REAL NOT NULL,
            updated_at       REAL NOT NULL
        )
        """
    )
    now = time.time()
    conn.execute(
        """
        INSERT INTO pending_conversation_deletions (
            conversation_id, batch_id, primary_cid, user_id,
            delete_drafts, flowdoc_cleaned, last_error, created_at, updated_at
        ) VALUES ('legacy_cid_1', 'legacy_batch_1', 'legacy_cid_1', 'legacy_u1', 1, 0, 'old_err', ?, ?)
        """,
        (now, now),
    )
    conn.commit()
    deletion_data._initialized_conn_ids.clear()

    # 两条真实启动路径都必须零崩溃通过！
    conv_data.init_schema()
    deletion_data._initialized_conn_ids.clear()
    deletion_data.init_schema()

    cols = {
        str(r[1])
        for r in conn.execute("PRAGMA table_info(pending_conversation_deletions)").fetchall()
    }
    assert {"attempts", "next_retry_at", "lease_owner", "lease_until"}.issubset(cols)
    idxs = {
        str(r[1])
        for r in conn.execute("PRAGMA index_list(pending_conversation_deletions)").fetchall()
    }
    assert {"idx_pending_conv_del_batch", "idx_pending_conv_del_user", "idx_pending_conv_del_retry"}.issubset(idxs)
    batch = deletion_data.get_pending_batch_for_conversation("legacy_u1", "legacy_cid_1")
    assert batch is not None and batch["items"][0]["last_error"] == "old_err"
    assert batch["items"][0]["attempts"] == 0 and batch["items"][0]["next_retry_at"] == 0.0
    # 清理测试遗留行避免影响其他测试
    deletion_data.complete_deletion_item("legacy_u1", "legacy_cid_1")


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_real_http_flowdoc_protects_system_draft_containers_and_displaced_root(
    draft_env, monkeypatch, pytestconfig
):
    """真实 HTTP `flowdoc-server` 系统草稿容器防移动/防改名/防篡改 + 历史位移草稿根双层 fail-closed：
    1) 直接向 flowdoc-server 发 `PUT /api/tree/item/{sf_id}` 移动草稿根到 `formal_1`、改名、篡改 `systemRole`
       → 均被真实 flowdoc-server 返回 HTTP 403 `protected_system_draft_container` 拒绝；
    2) 直接移动 `/tmp` 草稿根到 `formal_1` → HTTP 403 `protected_system_draft_container` 拒绝；
    3) 草稿根内部普通文档拖拽转正到 `formal_1` → HTTP 200 正常放行；
    4) 纵深防御：即使历史 Redis 中已存在脱离 `/tmp`、落入 `formal_1` 的 `sf_displaced`，
       - 直接调 `POST /api/tree/items/batch-delete` 带 `required_ancestor_parent_id="formal_1"` → 真实 HTTP 409；
       - Flops `cleanup_session_draft_folder` 返回 `ok=False, http_status=409, error_code="displaced_draft_folder"`；
       - `formal_1` 及其内文档 100% 完好零误删！
    """
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    _fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(
        extra_sock, pytestconfig._flops_test_sandbox.root
    )
    env = draft_env
    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, env.uid)
    fd_http.start()
    try:
        _wire_real_http_flowdoc(monkeypatch, env, fd_http.base_url)

        async def _run() -> None:
            cid_ok = env.create_conv("sys_root_ok")
            cid_disp = env.create_conv("sys_root_displaced")
            nodes: List[Dict[str, Any]] = [
                {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1", "formal_1"]},
                {"id": "formal_1", "type": "folder", "name": "Formal", "parentId": "root_1", "children": ["sf_displaced"]},
                {
                    "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                    "children": ["sf_ok"],
                    "meta": {"systemRole": "session_drafts_root"},
                },
                {
                    "id": "sf_ok", "type": "folder", "name": f"session-drafts-{cid_ok}", "parentId": "tmp_1",
                    "children": ["doc_inside"],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_ok},
                },
                {"id": "doc_inside", "type": "document", "name": "可正常转正文档", "parentId": "sf_ok", "children": None},
                {
                    "id": "sf_displaced", "type": "folder", "name": f"session-drafts-{cid_disp}", "parentId": "formal_1",
                    "children": ["doc_in_formal"],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_disp},
                },
                {"id": "doc_in_formal", "type": "document", "name": "正式目录内文档", "parentId": "sf_displaced", "children": None},
            ]
            await _fd_seed_tree(extra_sock, env.uid, nodes, "root_1")

            async with httpx.AsyncClient(trust_env=False) as hc:
                hdrs = {"Authorization": "Bearer real-isolated-token"}
                r_mv_sf = await hc.put(f"{fd_http.base_url}/api/tree/item/sf_ok", headers=hdrs, json={"parentId": "formal_1"})
                assert r_mv_sf.status_code == 403 and r_mv_sf.json().get("error_code") == "protected_system_draft_container"

                r_ren_sf = await hc.put(f"{fd_http.base_url}/api/tree/item/sf_ok", headers=hdrs, json={"name": "hijacked"})
                assert r_ren_sf.status_code == 403 and r_ren_sf.json().get("error_code") == "protected_system_draft_container"

                r_tamper = await hc.put(f"{fd_http.base_url}/api/tree/item/sf_ok", headers=hdrs, json={"meta": {"systemRole": "normal"}})
                assert r_tamper.status_code == 403 and r_tamper.json().get("error_code") == "protected_system_draft_container"

                r_mv_tmp = await hc.put(f"{fd_http.base_url}/api/tree/item/tmp_1", headers=hdrs, json={"parentId": "formal_1"})
                assert r_mv_tmp.status_code == 403 and r_mv_tmp.json().get("error_code") == "protected_system_draft_container"

                # 草稿箱内普通文档拖拽转正仍正常 HTTP 200！
                r_promote = await hc.put(f"{fd_http.base_url}/api/tree/item/doc_inside", headers=hdrs, json={"parentId": "formal_1"})
                assert r_promote.status_code == 200
                doc_p = await _fd_get_node(extra_sock, "doc_inside")
                assert doc_p is not None and doc_p["parentId"] == "formal_1"

                # 纵深防御 1：真实 flowdoc-server WATCH 拒绝 required_ancestor_parent_id 不是 /tmp 的批删！
                r_bd_disp = await hc.post(
                    f"{fd_http.base_url}/api/tree/items/batch-delete",
                    headers=hdrs,
                    json={
                        "item_ids": ["sf_displaced"],
                        "required_ancestor_id": "sf_displaced",
                        "required_ancestor_parent_id": "formal_1",
                        "expected_parents": {"sf_displaced": "formal_1"},
                    },
                )
                assert r_bd_disp.status_code == 409
                assert r_bd_disp.json().get("error_code") == "batch_delete_precondition_failed"

            # 纵深防御 2：Flops cleanup_session_draft_folder 对脱离 /tmp 的草稿根 fail-closed 409，绝不误删！
            cres_disp = await draft_area.cleanup_session_draft_folder(
                base_url=fd_http.base_url,
                auth_header="Bearer real-isolated-token",
                user_id=env.uid,
                conversation_id=cid_disp,
            )
            assert cres_disp["ok"] is False and cres_disp["http_status"] == 409
            assert cres_disp["error_code"] == "displaced_draft_folder"
            assert await _fd_get_node(extra_sock, "sf_displaced") is not None
            assert await _fd_get_node(extra_sock, "doc_in_formal") is not None

        asyncio.run(_run())
    finally:
        fd_http.stop()


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_real_http_unattached_subdocs_over_1000_lease_renewal_mid_chunk_killswitch_and_timeout(
    draft_env, monkeypatch, pytestconfig
):
    """真实 HTTP `flowdoc-server` 验证：
    1) 350 篇 paper 各带 3 个 `skipTreeAttach=True`（未挂侧栏树）内嵌 subdocs = 1,401 真实节点 > 1000
       → `_plan_bottom_up_delete_chunk` 准确计入未挂树 `meta.subdocs` 权重自动分块，零 413 收敛全清；
    2) 分块循环期间每轮续期 Redis 锁与 SQLite 批次租约（实测 `on_round_tick` 与 `_renew_distributed_lock` 均触发）；
    3) 第 1 块后动态开启 `FLOPS_DISABLE_DRAFT_CASCADE_DELETE=1` → 第 2 块立即被 kill-switch 熔断停止；
    4) `batch_delete_items` 遭遇 `httpx.TimeoutException` → 转为 `FlowDocBatchDeleteError(503, "batch_delete_outcome_unknown")`，
       保留墓碑与退避，网络恢复后幂等对账收敛！
    """
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    _fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(
        extra_sock, pytestconfig._flops_test_sandbox.root
    )
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, env.uid)
    fd_http.start()
    try:
        _wire_real_http_flowdoc(monkeypatch, env, fd_http.base_url)

        async def _run() -> None:
            # ── 1) 350 papers x 3 unattached subdocs = 1,401 real nodes > 1000 ──
            cid_sub = env.create_conv("p2_unattached_subdocs")
            paper_ids = [f"p_{i}" for i in range(350)]
            nodes: List[Dict[str, Any]] = [
                {"id": "root_1", "type": "folder", "name": "Root", "parentId": None, "children": ["tmp_1"]},
                {
                    "id": "tmp_1", "type": "folder", "name": "tmp", "parentId": "root_1",
                    "children": ["sf_sub"],
                    "meta": {"systemRole": "session_drafts_root"},
                },
                {
                    "id": "sf_sub", "type": "folder", "name": f"session-drafts-{cid_sub}", "parentId": "tmp_1",
                    "children": paper_ids,
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_sub},
                },
            ]
            for pid in paper_ids:
                sids = [f"{pid}_s0", f"{pid}_s1", f"{pid}_s2"]
                nodes.append({
                    "id": pid, "type": "paper", "name": pid, "parentId": "sf_sub", "children": None,
                    "meta": {"subdocs": [{"id": s, "title": s} for s in sids]},
                })
                for s in sids:
                    # 真实 skipTreeAttach=True subdoc：parentId=pid、meta.subdocOf=pid，不在 sf_sub.children 中！
                    nodes.append({
                        "id": s, "type": "document", "name": s, "parentId": pid, "children": None,
                        "meta": {"subdocOf": pid},
                    })
            await _fd_seed_tree(extra_sock, env.uid, nodes, "root_1")

            # 记录续锁次数，并在第 1 块后测试中段 killswitch 熔断 + 超时 batch_delete_outcome_unknown
            renew_calls = {"n": 0}
            orig_renew = draft_area._renew_distributed_lock

            async def _spy_renew(handle: Any) -> bool:
                renew_calls["n"] += 1
                return await orig_renew(handle)

            monkeypatch.setattr(draft_area, "_renew_distributed_lock", _spy_renew)

            orig_bd = draft_area.batch_delete_items
            bd_state = {"calls": 0, "flipped_ks": False, "timed_out": False}

            async def _bd_ks_then_timeout(base: str, auth: str, ids: List[str], **kw: Any) -> Dict[str, Any]:
                bd_state["calls"] += 1
                if bd_state["calls"] == 1:
                    res1 = await orig_bd(base, auth, ids, **kw)
                    # 第 1 块刚完成立刻开启 killswitch → 第 2 块必须立即熔断！
                    os.environ["FLOPS_DISABLE_DRAFT_CASCADE_DELETE"] = "1"
                    bd_state["flipped_ks"] = True
                    return res1
                if not bd_state["timed_out"]:
                    bd_state["timed_out"] = True
                    raise draft_area.FlowDocBatchDeleteError(
                        503, "batch_delete_outcome_unknown", "Simulated ReadTimeout after EXEC"
                    )
                return await orig_bd(base, auth, ids, **kw)

            monkeypatch.setattr(draft_area, "batch_delete_items", _bd_ks_then_timeout)
            try:
                with pytest.raises(HTTPException) as exc_mid_ks:
                    await env.server.delete_conversation(
                        cid_sub,
                        _make_http_request(method="DELETE", path=f"/api/conversations/{cid_sub}"),
                        user_id=env.uid,
                        x_client_instance_id=None,
                    )
                assert exc_mid_ks.value.status_code == 409
                assert exc_mid_ks.value.detail["code"] == "draft_cascade_delete_temporarily_blocked"
                assert bd_state["flipped_ks"] is True and bd_state["calls"] == 1
                assert await _fd_get_node(extra_sock, "sf_sub") is not None
            finally:
                os.environ.pop("FLOPS_DISABLE_DRAFT_CASCADE_DELETE", None)

            # 解除 killswitch 后，下一次重试遇 batch_delete_outcome_unknown → 503 留墓碑落退避
            with pytest.raises(HTTPException) as exc_to:
                await env.server.delete_conversation(
                    cid_sub,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_sub}"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            assert exc_to.value.status_code == 503
            assert exc_to.value.detail["code"] == "conversation_delete_pending_recovery"
            assert exc_to.value.detail["drafts_cleanup_by_conversation"][cid_sub]["error_code"] == "batch_delete_outcome_unknown"
            assert deletion_data.is_conversation_deleting(cid_sub, user_id=env.uid) is True

            # 恢复网络后自动收敛全部剩余 ~1,040 个节点（零 413！且实测每轮续期 Redis 锁与 SQLite 租约！）
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_bd)
            rec = await env.server.recover_pending_conversation_deletions(due_only=False)
            assert rec["recovered"] == 1 and rec["still_pending"] == 0
            assert renew_calls["n"] >= 2
            assert await _fd_get_node(extra_sock, "sf_sub") is None
            assert await _fd_get_node(extra_sock, "p_0") is None
            assert await _fd_get_node(extra_sock, "p_0_s0") is None
            assert await _fd_get_node(extra_sock, "p_349_s2") is None

            # 顺带验证 client.batch_delete_items 对真实 httpx.TimeoutException 准确映射为 batch_delete_outcome_unknown
            class _TimeoutClient:
                def __init__(self, **_kw: Any) -> None:
                    pass

                async def __aenter__(self) -> "_TimeoutClient":
                    return self

                async def __aexit__(self, *_a: Any) -> bool:
                    return False

                async def post(self, *_a: Any, **_kw: Any) -> Any:
                    raise httpx.ReadTimeout("simulated network timeout")

            monkeypatch.setattr(flowdoc_client.httpx, "AsyncClient", _TimeoutClient)
            with pytest.raises(flowdoc_client.FlowDocBatchDeleteError) as exc_ct:
                await flowdoc_client.batch_delete_items(
                    fd_http.base_url, "Bearer real-isolated-token", ["x1"]
                )
            assert exc_ct.value.status_code == 503
            assert exc_ct.value.error_code == "batch_delete_outcome_unknown"

        asyncio.run(_run())
    finally:
        fd_http.stop()


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_real_http_atomic_anchor_subdocs_never_split_and_backfill_whitelist(
    draft_env, monkeypatch, pytestconfig
) -> None:
    """真实 HTTP flowdoc-server 回归：全路径单锚点内嵌子文档绝不拆块 + 6-subdoc/大meta 413 折半防残缺 + >900 超限中止 + 空 meta 白名单。

    覆盖六项真实安全边界：
    1A. 单锚点 450 个 unattached subdocs 并发转正 → 409 WATCH 拦截，锚点与全部 450 个子文档 100% 完整存活；
    1B. 单锚点 450 个 unattached subdocs 未转正 → 作为单个 `[anchor_id]` 原子事务一次删净（0 拆分、0 次 413）；
    2.  单锚点 950 个 unattached subdocs（> MAX_ATOMIC_ANCHOR_NODES = 900）：
        - 预检直接 409 `draft_anchor_exceeds_atomic_limit` 拒绝且不删任何内容；
        - 已在 `deleting` 恢复态同样 Round 0 直接中止（0 次 batch-delete、0 子项受损、保留可恢复墓碑）；
        - 用户把超大锚点移入正式目录后重试删除 → 其余草稿与对话正常清理，正式目录中 950 个子文档完好无损；
    3.  隐藏嵌套 unattached subdocs（`get_tree` 仅见 25 个直接 subdoc，总计 1,151 节点触发真实 FlowDoc 413）→ 立即 409 中止，0 丢失；
    4.  历史空 `meta={}` `session-drafts-*` 直连 `PUT` 仅允许回填合法白名单 `systemRole`/`sessionId`，伪造劫持返回 403；
    5.  1f3a814b P1 核心复现：普通 6-subdoc 文档 + 4×2.2MB 大 meta 触发真实 413 折半，绝不拆删任何 subdoc，并发转正 6/6 完整存活；
    6.  单个 6-subdoc 锚点自身超 8 MiB `MAX_PLAN_BYTES` → 真实 FlowDoc 413 → fail-closed 409 且 6/6 subdocs 完整保留。
    """
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    _fd_tree_delete, _fd_tree_write, fd_server = _load_real_flowdoc_modules(
        extra_sock, pytestconfig._flops_test_sandbox.root
    )
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    fd_http = _IsolatedFlowDocHttpServer(fd_server, extra_sock, env.uid)
    fd_http.start()
    try:
        _wire_real_http_flowdoc(monkeypatch, env, fd_http.base_url)

        async def _run() -> None:
            from agent.conversation_system.data import deletions as deletion_data
            from agent.tools.flowdoc import draft_area
            from fastapi import HTTPException

            # ── 场景 4：历史空 meta={} session-drafts-* 直连 PUT 回填白名单 ──
            await _fd_seed_tree(
                extra_sock,
                env.uid,
                [
                    {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                    {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                    {"id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u", "children": ["sf_leg"]},
                    {"id": "sf_leg", "type": "folder", "name": "session-drafts-leg1", "parentId": "tmp_u", "children": [], "meta": {}},
                ],
                "root_u",
            )
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                hdrs = {"Authorization": "Bearer real-isolated-token"}
                r_hijack = await client.put(
                    f"{fd_http.base_url}/api/tree/item/sf_leg",
                    headers=hdrs,
                    json={"meta": {"systemRole": "hijack", "sessionId": "other"}},
                )
                assert r_hijack.status_code == 403
                assert r_hijack.json().get("error_code") == "protected_system_draft_container"

                r_bad_sid = await client.put(
                    f"{fd_http.base_url}/api/tree/item/sf_leg",
                    headers=hdrs,
                    json={"meta": {"systemRole": "session_draft_area", "sessionId": "wrong"}},
                )
                assert r_bad_sid.status_code == 403

                r_ok_bf = await client.put(
                    f"{fd_http.base_url}/api/tree/item/sf_leg",
                    headers=hdrs,
                    json={"meta": {"systemRole": "session_draft_area", "sessionId": "leg1"}},
                )
                assert r_ok_bf.status_code == 200

                r_tamper_after = await client.put(
                    f"{fd_http.base_url}/api/tree/item/sf_leg",
                    headers=hdrs,
                    json={"meta": {"systemRole": "other"}},
                )
                assert r_tamper_after.status_code == 403

            # ── 场景 1A：单锚点 450 个 unattached subdocs 并发转正 → 全部 450 个子文档 100% 完整存活 ──
            cid_450p = env.create_conv("conv_anchor_450_promote")
            items_450: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_450p"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_450p": {
                    "id": "sf_450p", "type": "folder", "name": f"session-drafts-{cid_450p}", "parentId": "tmp_u",
                    "children": ["a450p", "sib450p"], "meta": {"systemRole": "session_draft_area", "sessionId": cid_450p},
                },
                "sib450p": {"id": "sib450p", "type": "document", "name": "Sib450", "parentId": "sf_450p", "children": []},
            }
            sub_entries_450 = []
            for j in range(450):
                sid = f"a450p_s{j}"
                sub_entries_450.append({"id": sid, "title": f"Sub {j}"})
                items_450[sid] = {
                    "id": sid, "type": "document", "name": f"Sub {j}", "parentId": "a450p",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "a450p"},
                }
            items_450["a450p"] = {
                "id": "a450p", "type": "paper", "name": "Paper450", "parentId": "sf_450p",
                "children": [], "meta": {"subdocs": sub_entries_450},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_450.values()), "root_u")

            orig_bd = draft_area.batch_delete_items
            promoted_flag = {"done": False}
            seen_batches_450p: List[List[str]] = []

            async def _bd_promote_before_anchor(base: str, auth: str, ids: List[str], **kw: Any) -> Dict[str, Any]:
                seen_batches_450p.append(list(ids))
                assert not any(str(x).startswith("a450p_s") for x in ids), f"Subdoc peeled! {ids[:5]}"
                if "a450p" in ids and not promoted_flag["done"]:
                    promoted_flag["done"] = True
                    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                        rp = await client.put(
                            f"{fd_http.base_url}/api/tree/item/a450p",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_u"},
                        )
                        assert rp.status_code == 200
                return await orig_bd(base, auth, ids, **kw)

            monkeypatch.setattr(draft_area, "batch_delete_items", _bd_promote_before_anchor)
            res_450p = await env.server.delete_conversation(
                cid_450p,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_450p}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            assert res_450p["message"] == "Conversation deleted successfully"
            assert promoted_flag["done"] is True
            a450p_after = await _fd_get_node(extra_sock, "a450p")
            assert a450p_after is not None and a450p_after["parentId"] == "formal_u"
            assert len(a450p_after["meta"]["subdocs"]) == 450
            for j in (0, 89, 90, 225, 449):
                assert await _fd_get_node(extra_sock, f"a450p_s{j}") is not None
            assert await _fd_get_node(extra_sock, "sf_450p") is None
            assert await _fd_get_node(extra_sock, "sib450p") is None

            # ── 场景 1B：单锚点 450 个 unattached subdocs 未转正 → 单个原子 [a450d] 一次删净（0 拆分、0 次 413） ──
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_bd)
            cid_450d = env.create_conv("conv_anchor_450_delete")
            items_450d: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_450d"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_450d": {
                    "id": "sf_450d", "type": "folder", "name": f"session-drafts-{cid_450d}", "parentId": "tmp_u",
                    "children": ["a450d"], "meta": {"systemRole": "session_draft_area", "sessionId": cid_450d},
                },
            }
            sub_entries_450d = []
            for j in range(450):
                sid = f"a450d_s{j}"
                sub_entries_450d.append({"id": sid, "title": f"Sub {j}"})
                items_450d[sid] = {
                    "id": sid, "type": "document", "name": f"Sub {j}", "parentId": "a450d",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "a450d"},
                }
            items_450d["a450d"] = {
                "id": "a450d", "type": "paper", "name": "Paper450Del", "parentId": "sf_450d",
                "children": [], "meta": {"subdocs": sub_entries_450d},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_450d.values()), "root_u")

            seen_batches_450d: List[List[str]] = []

            async def _bd_spy_450d(base: str, auth: str, ids: List[str], **kw: Any) -> Dict[str, Any]:
                seen_batches_450d.append(list(ids))
                assert not any(str(x).startswith("a450d_s") for x in ids)
                return await orig_bd(base, auth, ids, **kw)

            monkeypatch.setattr(draft_area, "batch_delete_items", _bd_spy_450d)
            res_450d = await env.server.delete_conversation(
                cid_450d,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_450d}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            assert res_450d["message"] == "Conversation deleted successfully"
            assert ["a450d"] in seen_batches_450d
            assert await _fd_get_node(extra_sock, "sf_450d") is None
            assert await _fd_get_node(extra_sock, "a450d") is None
            assert await _fd_get_node(extra_sock, "a450d_s0") is None
            assert await _fd_get_node(extra_sock, "a450d_s449") is None

            # ── 场景 2：单锚点 950 个 unattached subdocs（> MAX_ATOMIC_ANCHOR_NODES = 900）──
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_bd)
            cid_950 = env.create_conv("conv_anchor_950_oversized")
            items_950: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_950"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_950": {
                    "id": "sf_950", "type": "folder", "name": f"session-drafts-{cid_950}", "parentId": "tmp_u",
                    "children": ["sib_950", "a950"], "meta": {"systemRole": "session_draft_area", "sessionId": cid_950},
                },
                "sib_950": {"id": "sib_950", "type": "document", "name": "Sib950", "parentId": "sf_950", "children": []},
            }
            sub_entries_950 = []
            for j in range(950):
                sid = f"a950_s{j}"
                sub_entries_950.append({"id": sid, "title": f"Sub {j}"})
                items_950[sid] = {
                    "id": sid, "type": "document", "name": f"Sub {j}", "parentId": "a950",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "a950"},
                }
            items_950["a950"] = {
                "id": "a950", "type": "paper", "name": "Paper950", "parentId": "sf_950",
                "children": [], "meta": {"subdocs": sub_entries_950},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_950.values()), "root_u")

            bd_called_950 = {"n": 0}

            async def _bd_must_not_run(base: str, auth: str, ids: List[str], **kw: Any) -> Dict[str, Any]:
                bd_called_950["n"] += 1
                return await orig_bd(base, auth, ids, **kw)

            monkeypatch.setattr(draft_area, "batch_delete_items", _bd_must_not_run)
            with pytest.raises(HTTPException) as exc_950_pre:
                await env.server.delete_conversation(
                    cid_950,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_950}"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            assert exc_950_pre.value.status_code == 409
            assert exc_950_pre.value.detail["code"] == "draft_anchor_exceeds_atomic_limit"
            assert exc_950_pre.value.detail["oversized_anchor_ids"] == ["a950"]
            assert bd_called_950["n"] == 0
            assert deletion_data.is_conversation_deleting(cid_950, user_id=env.uid) is False

            batch_950 = deletion_data.begin_deletion_batch(env.uid, cid_950, [cid_950], delete_drafts=True)
            res_exec_950 = await env.server.execute_recoverable_deletion_batch(
                batch_950,
                flops_authorization="Bearer real-isolated-token",
            )
            assert res_exec_950["ok"] is False
            assert res_exec_950["http_status"] == 409
            assert res_exec_950["detail"]["code"] == "draft_anchor_exceeds_atomic_limit"
            assert res_exec_950["detail"]["deletion_state"] == "deleting"
            assert res_exec_950["detail"]["retryable"] is True
            assert res_exec_950["detail"]["oversized_anchor_ids"] == ["a950"]
            assert bd_called_950["n"] == 0
            assert deletion_data.is_conversation_deleting(cid_950, user_id=env.uid) is True
            assert await _fd_get_node(extra_sock, "sib_950") is not None
            assert await _fd_get_node(extra_sock, "a950") is not None
            assert await _fd_get_node(extra_sock, "a950_s0") is not None
            assert await _fd_get_node(extra_sock, "a950_s949") is not None

            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                rmov = await client.put(
                    f"{fd_http.base_url}/api/tree/item/a950",
                    headers={"Authorization": "Bearer real-isolated-token"},
                    json={"parentId": "formal_u"},
                )
                assert rmov.status_code == 200
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_bd)
            res_950_done = await env.server.delete_conversation(
                cid_950,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_950}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            assert res_950_done["message"] == "Conversation deleted successfully"
            assert deletion_data.is_conversation_deleting(cid_950, user_id=env.uid) is False
            assert await _fd_get_node(extra_sock, "sf_950") is None
            assert await _fd_get_node(extra_sock, "sib_950") is None
            a950_formal = await _fd_get_node(extra_sock, "a950")
            assert a950_formal is not None and a950_formal["parentId"] == "formal_u"
            assert len(a950_formal["meta"]["subdocs"]) == 950
            assert await _fd_get_node(extra_sock, "a950_s0") is not None
            assert await _fd_get_node(extra_sock, "a950_s949") is not None

            # ── 场景 3：隐藏嵌套 unattached subdocs（get_tree 仅见 25 个直连 subdoc，真实共 1,151 节点触发真实 FlowDoc 413）──
            cid_nested = env.create_conv("conv_anchor_hidden_nested_413")
            items_nested: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_hid"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_hid": {
                    "id": "sf_hid", "type": "folder", "name": f"session-drafts-{cid_nested}", "parentId": "tmp_u",
                    "children": ["a_hid"], "meta": {"systemRole": "session_draft_area", "sessionId": cid_nested},
                },
            }
            top_subs = []
            for j in range(25):
                mid_id = f"ah_m{j}"
                top_subs.append({"id": mid_id, "title": f"Mid {j}"})
                deep_subs = []
                for k in range(45):
                    deep_id = f"ah_m{j}_d{k}"
                    deep_subs.append({"id": deep_id, "title": f"Deep {j}-{k}"})
                    items_nested[deep_id] = {
                        "id": deep_id, "type": "document", "name": f"Deep {j}-{k}", "parentId": mid_id,
                        "children": [], "meta": {"skipTreeAttach": True, "subdocOf": mid_id},
                    }
                items_nested[mid_id] = {
                    "id": mid_id, "type": "paper", "name": f"Mid {j}", "parentId": "a_hid",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "a_hid", "subdocs": deep_subs},
                }
            items_nested["a_hid"] = {
                "id": "a_hid", "type": "paper", "name": "HiddenNestedAnchor", "parentId": "sf_hid",
                "children": [], "meta": {"subdocs": top_subs},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_nested.values()), "root_u")

            cres_hid = await draft_area.cleanup_session_draft_folder(
                base_url=fd_http.base_url,
                auth_header="Bearer real-isolated-token",
                user_id=env.uid,
                conversation_id=cid_nested,
            )
            assert cres_hid["ok"] is False
            assert cres_hid["http_status"] == 409
            assert cres_hid["error_code"] == "draft_anchor_exceeds_atomic_limit"
            assert cres_hid["oversized_anchor_ids"] == ["a_hid"]
            assert await _fd_get_node(extra_sock, "a_hid") is not None
            assert await _fd_get_node(extra_sock, "ah_m0") is not None
            assert await _fd_get_node(extra_sock, "ah_m24_d44") is not None

            # ── 场景 5（1f3a814b P1 核心复现）：普通 6-subdoc 文档 + 4×2.2MB 大 meta 触发真实 413 折半，绝不拆删任何 subdoc，并发转正 6/6 完整存活 ──
            cid_6m = env.create_conv("conv_anchor_6_subdocs_large_meta")
            big_blob = "X" * (2_200_000)
            items_6m: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_6m"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_6m": {
                    "id": "sf_6m", "type": "folder", "name": f"session-drafts-{cid_6m}", "parentId": "tmp_u",
                    "children": ["paper_6m", "big_m0", "big_m1", "big_m2", "big_m3"],
                    "meta": {"systemRole": "session_draft_area", "sessionId": cid_6m},
                },
            }
            for bi in range(4):
                items_6m[f"big_m{bi}"] = {
                    "id": f"big_m{bi}", "type": "document", "name": f"BigMeta{bi}", "parentId": "sf_6m",
                    "children": [], "meta": {"pad": big_blob},
                }
            sub6_entries = []
            for j in range(6):
                sid = f"s6m_{j}"
                sub6_entries.append({"id": sid, "title": f"Sub6 {j}"})
                items_6m[sid] = {
                    "id": sid, "type": "document", "name": f"Sub6 {j}", "parentId": "paper_6m",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "paper_6m"},
                }
            items_6m["paper_6m"] = {
                "id": "paper_6m", "type": "paper", "name": "Paper6Normal", "parentId": "sf_6m",
                "children": [], "meta": {"subdocs": sub6_entries},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_6m.values()), "root_u")

            promoted_6m = {"done": False}
            saw_413_6m = {"n": 0}

            async def _bd_6m_promote(base: str, auth: str, ids: List[str], **kw: Any) -> Dict[str, Any]:
                assert not any(str(x).startswith("s6m_") for x in ids), f"P1 REGRESSION: 6-subdoc peeled! {ids}"
                if "paper_6m" in ids and not promoted_6m["done"]:
                    promoted_6m["done"] = True
                    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                        rp = await client.put(
                            f"{fd_http.base_url}/api/tree/item/paper_6m",
                            headers={"Authorization": "Bearer real-isolated-token"},
                            json={"parentId": "formal_u"},
                        )
                        assert rp.status_code == 200
                try:
                    return await orig_bd(base, auth, ids, **kw)
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 413:
                        saw_413_6m["n"] += 1
                    raise

            monkeypatch.setattr(draft_area, "batch_delete_items", _bd_6m_promote)
            res_6m = await env.server.delete_conversation(
                cid_6m,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_6m}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
            assert res_6m["message"] == "Conversation deleted successfully"
            assert saw_413_6m["n"] >= 1, "Must genuinely trigger 413 MAX_PLAN_BYTES!"
            assert promoted_6m["done"] is True
            p6_after = await _fd_get_node(extra_sock, "paper_6m")
            assert p6_after is not None and p6_after["parentId"] == "formal_u"
            assert len(p6_after["meta"]["subdocs"]) == 6
            for j in range(6):
                assert await _fd_get_node(extra_sock, f"s6m_{j}") is not None
            assert await _fd_get_node(extra_sock, "sf_6m") is None

            # ── 场景 6：单个 6-subdoc 锚点自身超过 8 MiB MAX_PLAN_BYTES → 真实 FlowDoc 413 → fail-closed 409 且 6/6 subdocs 完整保留 ──
            monkeypatch.setattr(draft_area, "batch_delete_items", orig_bd)
            cid_6huge = env.create_conv("conv_anchor_6_subdocs_self_over_8mb")
            items_6h: Dict[str, Dict[str, Any]] = {
                "root_u": {"id": "root_u", "type": "folder", "name": "", "parentId": None, "children": ["tmp_u", "formal_u"]},
                "formal_u": {"id": "formal_u", "type": "folder", "name": "Formal", "parentId": "root_u", "children": []},
                "tmp_u": {
                    "id": "tmp_u", "type": "folder", "name": "tmp", "parentId": "root_u",
                    "children": ["sf_6h"], "meta": {"systemRole": "session_drafts_root"},
                },
                "sf_6h": {
                    "id": "sf_6h", "type": "folder", "name": f"session-drafts-{cid_6huge}", "parentId": "tmp_u",
                    "children": ["paper_6h"], "meta": {"systemRole": "session_draft_area", "sessionId": cid_6huge},
                },
            }
            sub6h_entries = []
            for j in range(6):
                sid = f"s6h_{j}"
                sub6h_entries.append({"id": sid, "title": f"Sub6Huge {j}"})
                items_6h[sid] = {
                    "id": sid, "type": "document", "name": f"Sub6Huge {j}", "parentId": "paper_6h",
                    "children": [], "meta": {"skipTreeAttach": True, "subdocOf": "paper_6h", "pad": "Y" * 1_600_000},
                }
            items_6h["paper_6h"] = {
                "id": "paper_6h", "type": "paper", "name": "Paper6HugeSelf", "parentId": "sf_6h",
                "children": [], "meta": {"subdocs": sub6h_entries},
            }
            await _fd_seed_tree(extra_sock, env.uid, list(items_6h.values()), "root_u")

            with pytest.raises(HTTPException) as exc_6h:
                await env.server.delete_conversation(
                    cid_6huge,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_6huge}"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            assert exc_6h.value.status_code == 409
            assert exc_6h.value.detail["code"] == "draft_anchor_exceeds_atomic_limit"
            assert exc_6h.value.detail["deletion_state"] == "deleting"
            assert exc_6h.value.detail["oversized_anchor_ids"] == ["paper_6h"]
            assert deletion_data.is_conversation_deleting(cid_6huge, user_id=env.uid) is True
            assert await _fd_get_node(extra_sock, "paper_6h") is not None
            for j in range(6):
                assert await _fd_get_node(extra_sock, f"s6h_{j}") is not None

        asyncio.run(_run())
    finally:
        fd_http.stop()
