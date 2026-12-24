"""FlowDoc 对话级独立草稿区域（/tmp/session-drafts-<sessionid>/）权限隔离与端到端回归测试。

仅使用根 conftest 提供的隔离 SQLite / Redis，绝不触碰真实用户或生产库。
覆盖范围：
1. 加密对话与明文对话均支持普通明文 FlowDoc 草稿区（沿用 FlowDoc 明文存储）：
   - 当前会话（明文或加密）：按需创建、并发幂等、跨轮保留、`@drafts`、超长网页自动归草稿、自主读写；
     HTTP `/api/flowdoc/draft-area` 与 Flops 代理允许用户本人正常读写自己的明文/加密草稿。
   - 跨对话权限矩阵：
     * 明文他对话：沿用既有正文免授权可读语义且严格只读。
     * 加密他对话无授权 / 仅标题解密 / 仅单条消息引用（conversation_message）/ 明文调用方：一律拒绝。
     * 加密他对话完整正文授权（conversation_full、显式 send+read、自 spawn 加密子对话父镜像密钥）：可见且严格只读。
     * 撤权 / 轮换密钥 / 删除对话：立即生效（即使旧 flowdoc_read_gate Redis 键仍在）。
2. 全路径防绕过与系统容器保护：
   - `_resolve_item_owner_session`：2/3 跳嵌套 subdoc、环检测与 `get_item()` 非 404 异常 fail-closed。
   - 命名劫持防护（禁止建/改名/移动为根下 `tmp` 或 `session-drafts-*`，含代理 PUT 空 `parentId=""`）
     与既有用户普通 `/tmp` 兼容保护、混存 `/tmp` 防连带递归删除。
   - 空 `conversation_id`、`/api/tools/test`、`/api/tools/test/stream` 全面纳入草稿隔离。
   - `DOC_ATTACHMENTS/<doc_id>/` URL 路径规范化（`..`/`.`/`//`/双重编码）与 HTTP 302 重定向逐跳校验。
   - Redis 分布式锁互斥、异常 fail-closed 与进程内锁 LRU 上界。
   - `doc_search` 50 条上游截断标题补全；移动到正式目录保持身份；对话删除默认保留及 `cascade+delete_drafts` 清理。
"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock
import uuid

import httpx
import pytest
from fastapi import HTTPException
from redis import Redis
from starlette.requests import Request

from agent.conversation_system import conversation_grants as grants
from agent.conversation_system import conversation_refs as refs
from agent.conversation_system.data import conversation as conversations
from agent.conversation_system.data import message as messages
from agent.conversation_system.message_crypto import encrypt_message_for_storage
from agent.conversation_system.message_normalize import _extract_flops_refs_from_request_body
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.tools.flowdoc import api as flowdoc_api
from agent.tools.flowdoc import draft_area
from agent.tools.flowdoc import gate as flowdoc_gate
from agent.tools.flowdoc import tools as flowdoc_tools
from agent.tools.registry import ToolContext
from agent.tools.search_engine import tools as search_tools
from infra import redis_clients

KEY_A = b"a" * 32
KEY_B = b"b" * 32
KEY_C = b"c" * 32
KEY_CHILD = b"k" * 32


class FakeFlowDocStore:
    """模拟 flowdoc-server 内存树/搜索/快照行为，可注入并发延迟与故障。"""

    def __init__(self) -> None:
        self.items: Dict[str, Dict[str, Any]] = {
            "root_u1": {
                "id": "root_u1",
                "type": "folder",
                "name": "我的文档",
                "parentId": None,
                "children": ["formal_folder", "formal_doc"],
                "createdAt": 1000,
                "updatedAt": 1000,
            },
            "formal_folder": {
                "id": "formal_folder",
                "type": "folder",
                "name": "正式项目目录",
                "parentId": "root_u1",
                "children": [],
                "createdAt": 1001,
                "updatedAt": 1001,
            },
            "formal_doc": {
                "id": "formal_doc",
                "type": "document",
                "name": "正式文档",
                "parentId": "root_u1",
                "children": None,
                "createdAt": 1002,
                "updatedAt": 1002,
            },
        }
        self.subdocs: Dict[str, Dict[str, Any]] = {}
        self.markdowns: Dict[str, str] = {"formal_doc": "正式文档正文"}
        self.create_delay_sec: float = 0.0
        self.fail_create_folder: bool = False
        self.fail_get_item_ids: Dict[str, Exception] = {}
        self.create_calls: List[Dict[str, Any]] = []
        self.delete_calls: List[str] = []
        self.move_calls: List[tuple[str, str]] = []
        self.seq = 10

    def _next_id(self, prefix: str = "n") -> str:
        self.seq += 1
        return f"{prefix}_{self.seq:06d}"

    def flat_tree(self) -> List[Dict[str, Any]]:
        return [json.loads(json.dumps(v)) for v in self.items.values()]

    def add_node(
        self,
        *,
        name: str,
        item_type: str,
        parent_id: Optional[str],
        item_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        markdown: Optional[str] = None,
        skip_tree_attach: bool = False,
    ) -> Dict[str, Any]:
        pid = parent_id or "root_u1"
        nid = item_id or self._next_id(item_type[:3])
        node: Dict[str, Any] = {
            "id": nid,
            "type": item_type,
            "name": name,
            "parentId": pid,
            "children": [] if item_type == "folder" else None,
            "createdAt": 2000 + self.seq,
            "updatedAt": 2000 + self.seq,
        }
        if meta:
            node["meta"] = dict(meta)
        if skip_tree_attach:
            m = dict(node.get("meta") or {})
            m["subdocOf"] = pid
            node["meta"] = m
            self.subdocs[nid] = node
            parent = self.items.get(pid) or self.subdocs.get(pid)
            if parent is not None:
                pm = dict(parent.get("meta") or {})
                subs = list(pm.get("subdocs") or [])
                subs.append({"id": nid, "type": item_type})
                pm["subdocs"] = subs
                parent["meta"] = pm
        else:
            self.items[nid] = node
            parent = self.items.get(pid)
            if parent is not None:
                if parent.get("children") is None:
                    parent["children"] = []
                if nid not in parent["children"]:
                    parent["children"].append(nid)
        if markdown is not None:
            self.markdowns[nid] = markdown
        return json.loads(json.dumps(node))

    async def get_tree(self, base_url: str, auth_header: str) -> List[Any]:
        if self.create_delay_sec:
            await asyncio.sleep(self.create_delay_sec / 2)
        return self.flat_tree()

    async def get_item(self, base_url: str, auth_header: str, item_id: str) -> Dict[str, Any]:
        if item_id in self.fail_get_item_ids:
            raise self.fail_get_item_ids[item_id]
        if item_id in self.items:
            return json.loads(json.dumps(self.items[item_id]))
        if item_id in self.subdocs:
            return json.loads(json.dumps(self.subdocs[item_id]))
        req = httpx.Request("GET", f"{base_url}/api/tree/item/{item_id}")
        resp = httpx.Response(404, request=req)
        raise httpx.HTTPStatusError(f"Item not found: {item_id}", request=req, response=resp)

    async def create_tree_item(
        self,
        base_url: str,
        auth_header: str,
        name: str,
        item_type: str,
        parent_id: Optional[str] = None,
        *,
        skip_tree_attach: bool = False,
    ) -> Dict[str, Any]:
        if self.create_delay_sec:
            await asyncio.sleep(self.create_delay_sec)
        if self.fail_create_folder and item_type == "folder":
            raise RuntimeError("simulated flowdoc folder create failure")
        self.create_calls.append(
            {"name": name, "type": item_type, "parent_id": parent_id, "skip_tree_attach": skip_tree_attach}
        )
        return self.add_node(
            name=name, item_type=item_type, parent_id=parent_id, skip_tree_attach=skip_tree_attach
        )

    async def create_document(
        self, base_url: str, auth_header: str, title: str, parent_id: Optional[str]
    ) -> Dict[str, Any]:
        return await self.create_tree_item(base_url, auth_header, title, "document", parent_id)

    async def update_tree_item(
        self,
        base_url: str,
        auth_header: str,
        item_id: str,
        *,
        name: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        node = self.items.get(item_id) or self.subdocs.get(item_id)
        if node is None:
            raise Exception(f"Item not found: {item_id}")
        if name is not None:
            node["name"] = name
        if meta is not None:
            old_m = dict(node.get("meta") or {})
            old_m.update(meta)
            node["meta"] = old_m
        if parent_id is not None:
            old_pid = node.get("parentId")
            if old_pid and old_pid in self.items and isinstance(self.items[old_pid].get("children"), list):
                self.items[old_pid]["children"] = [
                    c for c in self.items[old_pid]["children"] if c != item_id
                ]
            node["parentId"] = parent_id
            if parent_id in self.items:
                if self.items[parent_id].get("children") is None:
                    self.items[parent_id]["children"] = []
                if item_id not in self.items[parent_id]["children"]:
                    self.items[parent_id]["children"].append(item_id)
            self.move_calls.append((item_id, parent_id))
        return json.loads(json.dumps(node))

    async def move_item(self, base_url: str, auth_header: str, item_id: str, parent_id: str) -> Dict[str, Any]:
        return await self.update_tree_item(base_url, auth_header, item_id, parent_id=parent_id)

    async def delete_item(self, base_url: str, auth_header: str, item_id: str) -> Dict[str, Any]:
        self.delete_calls.append(item_id)
        if item_id not in self.items and item_id not in self.subdocs:
            raise Exception(f"Item not found: {item_id}")
        if item_id in self.subdocs:
            del self.subdocs[item_id]
            return {"ok": True}
        to_del: List[str] = [item_id]
        idx = 0
        while idx < len(to_del):
            cur = to_del[idx]
            idx += 1
            n = self.items.get(cur)
            if n and isinstance(n.get("children"), list):
                for c in n["children"]:
                    if c not in to_del:
                        to_del.append(c)
        parent_id = self.items[item_id].get("parentId")
        if parent_id and parent_id in self.items and isinstance(self.items[parent_id].get("children"), list):
            self.items[parent_id]["children"] = [
                c for c in self.items[parent_id]["children"] if c != item_id
            ]
        for d in to_del:
            self.items.pop(d, None)
            self.markdowns.pop(d, None)
        return {"ok": True}

    async def batch_delete_items(
        self, base_url: str, auth_header: str, item_ids: List[str]
    ) -> Dict[str, Any]:
        hook = getattr(self, "batch_delete_hook", None)
        if callable(hook):
            hook(item_ids)
        deleted_all: List[str] = []
        for iid in item_ids:
            if iid not in self.items and iid not in self.subdocs:
                raise draft_area.FlowDocBatchDeleteError(404, "item_not_found", f"Item not found: {iid}")
            before = set(self.items.keys())
            await self.delete_item(base_url, auth_header, iid)
            deleted_all.extend(sorted(before - set(self.items.keys())))
        return {"success": True, "deleted_ids": deleted_all, "deleted_root_ids": list(item_ids)}

    async def search_docs_api(
        self,
        base_url: str,
        auth_header: str,
        *,
        q: str,
        mode: str = "both",
        root_id: Optional[str] = None,
        max_results: int = 20,
    ) -> Dict[str, Any]:
        """模拟 flowdoc-server 全局搜索（含 50 条上限截断，故意不做会话过滤）。"""
        ql = q.lower()
        nodes = list(self.items.values())
        if root_id:
            if root_id not in self.items:
                return {"ok": False, "error": f"root_id {root_id} not in tree", "_status": 404}
            sub = flowdoc_tools._filter_flat_to_subtree(nodes, root_id) or []
            nodes = sub
        results: List[Dict[str, Any]] = []
        for n in nodes:
            nid = n["id"]
            matched: List[str] = []
            if mode in ("title", "both") and ql in str(n.get("name") or "").lower():
                matched.append("title")
            body = self.markdowns.get(nid, "")
            snippet = ""
            if mode in ("content", "both") and ql in body.lower():
                matched.append("content")
                snippet = body[:80]
            if matched:
                results.append(
                    {
                        "id": nid,
                        "name": n.get("name"),
                        "type": n.get("type"),
                        "updatedAt": n.get("updatedAt"),
                        "path": n.get("name"),
                        "matched": matched,
                        **({"snippet": snippet} if snippet else {}),
                    }
                )
        cap = min(max(1, int(max_results)), 50)
        return {
            "ok": True,
            "results": results[:cap],
            "total_matched": len(results),
            "content_docs_scanned": len(self.markdowns),
            "_status": 200,
        }


def _ref_pointer(cid: str, *, msg_id: Optional[str] = None, run_id: Optional[str] = None) -> Dict[str, Any]:
    src: Dict[str, Any] = {"conversation_id": cid, "encrypted": False}
    if msg_id is not None:
        src.update(message_role="user", msg_id=msg_id)
    elif run_id is not None:
        src.update(message_role="assistant", run_id=run_id)
    return {
        "kind": "conversation_message" if (msg_id is not None or run_id is not None) else "conversation_full",
        "source": src,
        "title": "ref",
        "content_md": "",
        "mention_text": "@对话" if (msg_id is None and run_id is None) else "@消息",
    }


def _make_http_request(
    *,
    method: str = "GET",
    path: str = "/",
    qs: str = "",
    body: bytes = b"",
    headers: Optional[List[tuple[bytes, bytes]]] = None,
) -> Request:
    hdrs = list(headers or [(b"authorization", b"Bearer test-token")])
    if body and not any(k.lower() == b"content-type" for k, _ in hdrs):
        hdrs.append((b"content-type", b"application/json"))
    sent = False

    async def receive() -> Dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": qs.encode(),
            "headers": hdrs,
        },
        receive=receive,
    )


@pytest.fixture
def draft_env(monkeypatch):
    import server

    conversations.init_schema()
    messages.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server, "redis_client_user", r)

    uid = "test-draft-" + uuid.uuid4().hex[:10]
    store = FakeFlowDocStore()

    for mod in (draft_area, flowdoc_tools):
        monkeypatch.setattr(mod, "get_tree", store.get_tree, raising=False)
        monkeypatch.setattr(mod, "get_item", store.get_item, raising=False)
        monkeypatch.setattr(mod, "create_tree_item", store.create_tree_item, raising=False)
        monkeypatch.setattr(mod, "create_document", store.create_document, raising=False)
        monkeypatch.setattr(mod, "update_tree_item", store.update_tree_item, raising=False)
        monkeypatch.setattr(mod, "move_item", store.move_item, raising=False)
        monkeypatch.setattr(mod, "delete_item", store.delete_item, raising=False)
        monkeypatch.setattr(mod, "batch_delete_items", store.batch_delete_items, raising=False)
        monkeypatch.setattr(mod, "search_docs_api", store.search_docs_api, raising=False)
    monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_item", store.get_item)
    monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", store.get_tree)

    async def fake_export_doc(base_url, doc_id, access_token, **kwargs):
        if doc_id not in store.markdowns and doc_id not in store.items and doc_id not in store.subdocs:
            return {"success": False, "error": "not found"}
        return {"success": True, "markdown": store.markdowns.get(doc_id, "")}

    async def fake_import_doc(base_url, doc_id, md, access_token, **kwargs):
        store.markdowns[doc_id] = md
        return {"success": True, "snapshot_id": "snap_1"}

    monkeypatch.setattr(flowdoc_tools, "crawl_export_doc", fake_export_doc)
    monkeypatch.setattr(flowdoc_tools, "crawl_import_to_doc", fake_import_doc)
    monkeypatch.setattr(
        server,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: ("https://doc.test", "Bearer test-token"),
    )
    monkeypatch.setattr(
        flowdoc_gate,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: ("https://doc.test", "Bearer test-token"),
    )
    monkeypatch.setattr(
        flowdoc_api,
        "_get_flowdoc_config",
        lambda u, c, flops_authorization=None: ("https://doc.test", "Bearer test-token"),
    )

    def create_conv(
        cid: Optional[str] = None, *, key: Optional[bytes] = None, owner: Optional[str] = None, **extra: Any
    ) -> str:
        cid = cid or f"conv_{uuid.uuid4().hex[:10]}"
        row: Dict[str, Any] = {
            "id": cid,
            "user_id": owner or uid,
            "title": "加密对话" if key is not None else f"明文对话 {cid}",
            "encrypted": key is not None,
            "meta": dict(extra),
        }
        if key is not None:
            row["title_ciphertext"] = grants.encrypt_value(f"秘密标题 {cid}", key)
        conversations.save_conversation(row)
        r.set(f"conversation:{owner or uid}:{cid}", json.dumps({**row, **extra}, ensure_ascii=False))
        r.sadd(f"conversations:{owner or uid}", cid)
        return cid

    def save_msg(cid: str, mid: str, idx: int, *, key: Optional[bytes] = None, **body: Any) -> Dict[str, Any]:
        msg = {
            "conversation_id": cid,
            "user_id": uid,
            "_msg_id": mid,
            "_msg_index": idx,
            "role": "user",
            "content": "消息正文",
            **body,
        }
        messages.save_message(encrypt_message_for_storage(msg, key) if key else msg)
        return msg

    def ctx_for(cid: str, fn: str = "") -> ToolContext:
        return ToolContext(
            user_id=uid,
            conversation_id=cid,
            function_name=fn,
            tool_domains=[
                "/tools/flowdoc",
                "/tools/flowdoc/paper",
                "/tools/flowdoc/transcription",
                "/tools/web_search",
                "/tools/flowdoc/base",
                "/tools/flowdoc/sync",
            ],
            authorization="Bearer test-token",
        )

    return SimpleNamespace(
        server=server,
        r=r,
        uid=uid,
        store=store,
        create_conv=create_conv,
        save_msg=save_msg,
        ctx_for=ctx_for,
    )


# ── 1. 加密当前会话自主读写 + 跨对话完整正文授权与即时撤权生命周期 ────────────

def test_encrypted_conversation_self_rw_and_cross_session_full_content_grant_lifecycle(draft_env, monkeypatch):
    env = draft_env
    sess_enc_a = env.create_conv("sess_enc_a", key=KEY_A)
    sess_enc_b = env.create_conv("sess_enc_b", key=KEY_B)
    sess_child_a = env.create_conv("sess_child_a", key=KEY_CHILD, k_conv_parent=sess_enc_a)
    sess_plain_c = env.create_conv("sess_plain_c", key=None)
    env.save_msg(sess_enc_b, "m_b_1", 0, key=KEY_B, content="B 的加密消息")

    # 1) 加密对话自身可按需创建、经 @drafts 读写、超长网页自动归当前草稿箱、HTTP 入口正常返回 200
    r_da_check = asyncio.run(
        env.server._u_doc_get_draft_area({"create": False}, env.ctx_for(sess_enc_a, "doc_get_draft_area"))
    )
    assert r_da_check["success"] is True and r_da_check["exists"] is False
    assert r_da_check["logical_path"] == "/tmp/session-drafts-sess_enc_a/"

    r_da_http = asyncio.run(
        flowdoc_api.flowdoc_get_session_draft_area(
            request=_make_http_request(path="/api/flowdoc/draft-area"),
            conversation_id=sess_enc_a,
            create=True,
            user_id=env.uid,
        )
    )
    assert r_da_http["success"] is True and r_da_http["exists"] is True
    draft_a_id = r_da_http["folder_id"]

    r_wr_a = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "A加密对话草稿", "initial_content_from_md": "ENC_SELF_A"},
            env.ctx_for(sess_enc_a, "doc_create_from_md"),
        )
    )
    assert r_wr_a["success"] is True
    doc_a_id = r_wr_a["doc_id"]
    assert env.store.items[doc_a_id]["parentId"] == draft_a_id
    r_rd_a = asyncio.run(env.server._u_doc_read({"doc_id": doc_a_id}, env.ctx_for(sess_enc_a, "doc_read")))
    assert r_rd_a["success"] is True and "ENC_SELF_A" in r_rd_a["markdown"]

    async def fake_fetch_plain(items, **kwargs):
        return {
            "success": True,
            "pages": {
                items[0]["url"]: {
                    "url": items[0]["url"],
                    "title": "加密会话超长网页",
                    "pending_flowdoc": True,
                    "text_full": "正文" * 4000,
                }
            },
        }

    monkeypatch.setattr(search_tools, "fetch_pages_plain_text_parallel", fake_fetch_plain)
    r_web_a = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://example.com/enc-long"}], "oversize_policy": "flowdoc"},
            env.ctx_for(sess_enc_a, "fetch_url_rendered"),
        )
    )
    web_doc_id = r_web_a["pages"]["https://example.com/enc-long"]["flowdoc_doc_id"]
    assert env.store.items[web_doc_id]["parentId"] == draft_a_id

    # 为 B、child、C 构造草稿节点（含 subdoc、flowbase、paper、transcription）
    tmp_id = env.store.items[draft_a_id]["parentId"]
    draft_b = env.store.add_node(
        name=f"session-drafts-{sess_enc_b}",
        item_type="folder",
        parent_id=tmp_id,
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc_b},
    )
    doc_b = env.store.add_node(
        name="B加密草稿",
        item_type="document",
        parent_id=draft_b["id"],
        markdown="ENC_SECRET_B",
    )
    subdoc_b = env.store.add_node(
        name="B加密子稿",
        item_type="document",
        parent_id=doc_b["id"],
        markdown="ENC_SUBDOC_B",
        skip_tree_attach=True,
    )
    fb_b = env.store.add_node(
        name="B加密表格",
        item_type="flowbase",
        parent_id=draft_b["id"],
        meta={"base_id": "base_enc_b"},
    )
    paper_b = env.store.add_node(name="B加密论文", item_type="paper", parent_id=draft_b["id"])
    tr_b = env.store.add_node(name="B加密转写", item_type="transcription", parent_id=draft_b["id"])
    draft_child = env.store.add_node(
        name=f"session-drafts-{sess_child_a}",
        item_type="folder",
        parent_id=tmp_id,
        meta={"systemRole": "session_draft_area", "sessionId": sess_child_a},
    )
    doc_child = env.store.add_node(
        name="加密子对话草稿",
        item_type="document",
        parent_id=draft_child["id"],
        markdown="ENC_CHILD_SECRET",
    )
    draft_c = env.store.add_node(
        name=f"session-drafts-{sess_plain_c}",
        item_type="folder",
        parent_id=tmp_id,
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain_c},
    )
    doc_c = env.store.add_node(
        name="C明文草稿",
        item_type="document",
        parent_id=draft_c["id"],
        markdown="PLAIN_SECRET_C",
    )

    # 2) 用户本人经 Flops 代理可正常看见并访问自己的加密对话草稿（不再被全局禁用）
    filtered_proxy = draft_area.filter_proxy_tree_nodes(env.store.flat_tree(), user_id=env.uid)
    filtered_ids = {n["id"] for n in filtered_proxy}
    assert doc_a_id in filtered_ids and doc_b["id"] in filtered_ids and doc_c["id"] in filtered_ids
    assert asyncio.run(
        draft_area.guard_proxy_item_access(
            doc_b["id"], user_id=env.uid, base_url="https://doc.test", auth_header="Bearer test-token", is_mutation=True
        )
    ) is None

    # 3) 跨对话可见性矩阵（新语义）：草稿区可见授权独立存在且仅控制目录树/侧栏可见性；
    #    未授予可见授权时，A 的 doc_get_tree 仅见自身草稿，不见 B、child 与 C；
    #    但按文档 ID 的直接操作（doc_read/write/edit/move/delete/search/paper/transcription/flowbase）
    #    均按用户既有 FlowDoc 账户权限正常放行，不被树可见性阻断！
    tok_a = set_active_kconv(KEY_A)
    try:
        r_tree = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert r_tree["success"] is True
        assert "A加密对话草稿" in r_tree["tree"]
        assert "C明文草稿" not in r_tree["tree"]
        assert "B加密草稿" not in r_tree["tree"]
        assert "加密子对话草稿" not in r_tree["tree"]

        # 按文档 ID 直接读取 / 搜索沿用既有 FlowDoc 账户权限，不被树可见性拦截
        r_search = asyncio.run(
            env.server._u_doc_search({"query": "ENC_SECRET_B", "mode": "both"}, env.ctx_for(sess_enc_a, "doc_search"))
        )
        assert r_search["success"] is True and [x["id"] for x in r_search["results"]] == [doc_b["id"]]

        for direct_id in (doc_b["id"], subdoc_b["id"], doc_child["id"]):
            rd_direct = asyncio.run(env.server._u_doc_read({"doc_id": direct_id}, env.ctx_for(sess_enc_a, "doc_read")))
            assert rd_direct["success"] is True

        assert fb_b["id"] in env.store.items
        assert paper_b["id"] in env.store.items
        assert tr_b["id"] in env.store.items

        # 3a) 仅单条消息引用（conversation_message）不会自动追加 B 草稿区的目录可见授权
        wire_b = [{"conversation_id": sess_enc_b, "target_k_conv_wire": base64.b64encode(KEY_B).decode()}]
        refs.prepare_refs(
            env.r,
            env.uid,
            sess_enc_a,
            KEY_A,
            _extract_flops_refs_from_request_body({"flops_refs": [_ref_pointer(sess_enc_b, msg_id="m_b_1")]}),
            wire_b,
            lambda b: b,
        )
        r_tree_msg = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert "B加密草稿" not in r_tree_msg["tree"]

        # 3b) 仅标题解密授权不会追加 B 草稿区的目录可见授权
        env.r.set(f"conv_titles_req:{env.uid}:treq1", json.dumps({"target_ids": [sess_enc_b], "status": "approved"}))
        r_tree_title = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert "B加密草稿" not in r_tree_title["tree"]

        # 3c) 升级为完整对话引用授权（conversation_full）-> 顺带追加 B 草稿区独立可见授权，doc_get_tree 立即可见！
        refs.prepare_refs(
            env.r,
            env.uid,
            sess_enc_a,
            KEY_A,
            _extract_flops_refs_from_request_body({"flops_refs": [_ref_pointer(sess_enc_b)]}),
            wire_b,
            lambda b: b,
        )
        r_tree_full = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert "B加密草稿" in r_tree_full["tree"]

        # 按文档 ID 对用户本人文档进行写/移/删由 FlowDoc 账户权限决定（仅保护系统容器本身）
        rd_b_ok = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_enc_a, "doc_read")))
        assert rd_b_ok["success"] is True and "ENC_SECRET_B" in rd_b_ok["markdown"]
        wr_b_ok = asyncio.run(
            env.server._u_doc_write_as_md({"doc_id": doc_b["id"], "markdown": "ENC_SECRET_B_EDITED"}, env.ctx_for(sess_enc_a, "doc_write_as_md"))
        )
        assert wr_b_ok["success"] is True
        # 系统容器自身仍然受保护：禁止删除/移动 session-drafts-* 文件夹本身
        assert asyncio.run(env.server._u_doc_delete({"item_ids": [draft_b["id"]]}, env.ctx_for(sess_enc_a, "doc_delete")))["success"] is False
        assert asyncio.run(
            env.server._u_doc_move({"item_id": draft_b["id"], "parent_id": "formal_folder"}, env.ctx_for(sess_enc_a, "doc_move"))
        )["success"] is False

        # 3d) 独立手动移除草稿区可见授权 -> 树中立即不可见，但对话内容访问授权依然保留且 doc_read 照常可用！
        rev_res = grants.revoke_draft_visibility(env.r, env.uid, sess_enc_a, sess_enc_b)
        assert rev_res["removed"] is True
        r_tree_rev = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert "B加密草稿" not in r_tree_rev["tree"]
        # 对话内容授权未被撤销
        assert env.server._read_authorized_conversation_kconv(env.uid, sess_enc_a, sess_enc_b, "read") == KEY_B
        assert asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_enc_a, "doc_read")))["success"] is True

        # 3e) 自 spawn 加密子对话（历史父镜像 subagent_children 迁移）-> 目录树可见；手动移除后不可见
        row_a = conversations.get_conversation(sess_enc_a)
        assert row_a is not None
        meta_a = dict(row_a.get("meta") or {})
        meta_a["subagent_children_ciphertext"] = grants.encrypt_value(
            {sess_child_a: base64.b64encode(KEY_CHILD).decode()}, KEY_A
        )
        row_a["meta"] = meta_a
        conversations.save_conversation(row_a)
        env.r.set(f"conversation:{env.uid}:{sess_enc_a}", json.dumps({**row_a, **meta_a}, ensure_ascii=False))
        r_tree_child = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert "加密子对话草稿" in r_tree_child["tree"]
    finally:
        clear_active_kconv(tok_a)

    # 4) 明文他会话 C 的目录树不可见未授权加密会话 B 的草稿，但按 doc_id 直读同用户文档按账户权限放行
    r_tree_c = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_plain_c, "doc_get_tree")))
    assert "B加密草稿" not in r_tree_c["tree"]
    rd_plain_to_enc = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_plain_c, "doc_read")))
    assert rd_plain_to_enc["success"] is True


# ── 2. 明文对话：按需创建、并发幂等、跨轮保留与超长网页路由 ───────────────────

def test_on_demand_creation_concurrency_idempotency_and_cross_turn_retention(draft_env):
    env = draft_env
    cid = env.create_conv("sess_alpha")
    env.store.create_delay_sec = 0.03

    # 按需创建：纯查询不创建 /tmp 或 session-drafts-<cid>
    res_check = asyncio.run(env.server._u_doc_get_draft_area({"create": False}, env.ctx_for(cid, "doc_get_draft_area")))
    assert res_check["success"] is True
    assert res_check["exists"] is False
    assert res_check["alias"] == "@drafts"
    assert res_check["logical_path"] == "/tmp/session-drafts-sess_alpha/"
    assert res_check["display_name"] == "Flops草稿区"
    assert len(env.store.create_calls) == 0

    tree_empty = asyncio.run(env.server._u_doc_get_tree({"root_id": "@drafts"}, env.ctx_for(cid, "doc_get_tree")))
    assert tree_empty["success"] is True
    assert tree_empty["meta"]["draft_area_exists"] is False
    assert len(env.store.create_calls) == 0

    # 10 并发幂等
    async def run_concurrent():
        return await asyncio.gather(
            *[
                draft_area.ensure_session_draft_folder(
                    base_url="https://doc.test",
                    auth_header="Bearer test-token",
                    user_id=env.uid,
                    conversation_id=cid,
                )
                for _ in range(10)
            ]
        )

    infos = asyncio.run(run_concurrent())
    assert len({i["folder_id"] for i in infos}) == 1
    assert len({i["tmp_root_id"] for i in infos}) == 1
    assert sum(1 for c in env.store.create_calls if c["name"] == "tmp") == 1
    assert sum(1 for c in env.store.create_calls if c["name"] == "session-drafts-sess_alpha") == 1

    draft_fid = infos[0]["folder_id"]
    created_doc = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "草稿笔记1", "initial_content_from_md": "第一轮内容"},
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert created_doc["success"] is True
    assert env.store.items[created_doc["doc_id"]]["parentId"] == draft_fid

    # 跨轮保留与友好展示
    res_turn2 = asyncio.run(env.server._u_doc_get_draft_area({}, env.ctx_for(cid, "doc_get_draft_area")))
    assert res_turn2["exists"] is True
    assert res_turn2["folder_id"] == draft_fid
    assert res_turn2["item_count"] == 1
    tree_res = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(cid, "doc_get_tree")))
    assert "Flops草稿区" in tree_res["tree"]
    assert "@drafts" in tree_res["tree"]
    assert "草稿笔记1" in tree_res["tree"]


def test_oversize_webpage_routes_to_draft_respects_explicit_and_never_falls_back_to_root(draft_env, monkeypatch):
    env = draft_env
    cid = env.create_conv("sess_web")
    other_cid = env.create_conv("sess_web_other")

    other_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="root_u1")
    other_draft = env.store.add_node(
        name=f"session-drafts-{other_cid}",
        item_type="folder",
        parent_id=other_tmp["id"],
        meta={"systemRole": "session_draft_area", "sessionId": other_cid},
    )

    async def fake_fetch_plain(items, **kwargs):
        return {
            "success": True,
            "pages": {
                items[0]["url"]: {
                    "url": items[0]["url"],
                    "title": "超长技术文章",
                    "pending_flowdoc": True,
                    "text_full": "正文" * 5000,
                }
            },
        }

    monkeypatch.setattr(search_tools, "fetch_pages_plain_text_parallel", fake_fetch_plain)

    # 1) 未指定目的地 -> 自动归当前明文对话草稿箱
    res_auto = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://example.com/long-1"}], "oversize_policy": "flowdoc"},
            env.ctx_for(cid, "fetch_url_rendered"),
        )
    )
    doc1 = env.store.items[res_auto["pages"]["https://example.com/long-1"]["flowdoc_doc_id"]]
    assert env.store.items[doc1["parentId"]]["name"] == "session-drafts-sess_web"

    # 2) 明确正式目录 -> 尊重用户
    res_explicit = asyncio.run(
        env.server._u_fetch_url_rendered(
            {
                "items": [{"url": "https://example.com/long-2"}],
                "oversize_policy": "flowdoc",
                "flowdoc_parent_id": "formal_folder",
            },
            env.ctx_for(cid, "fetch_url_rendered"),
        )
    )
    assert env.store.items[res_explicit["pages"]["https://example.com/long-2"]["flowdoc_doc_id"]]["parentId"] == "formal_folder"

    # 3) 草稿箱创建失败 -> 报错且绝不回退 root_u1
    cid_fail = env.create_conv("sess_fail_draft")
    env.store.fail_create_folder = True
    before_root = list(env.store.items["root_u1"]["children"])
    res_fail = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://example.com/long-3"}], "oversize_policy": "flowdoc"},
            env.ctx_for(cid_fail, "fetch_url_rendered"),
        )
    )
    env.store.fail_create_folder = False
    assert "flowdoc_doc_id" not in res_fail["pages"]["https://example.com/long-3"]
    assert res_fail["pages"]["https://example.com/long-3"].get("flowdoc_error")
    assert env.store.items["root_u1"]["children"] == before_root

    # 4) 禁止直写 /tmp 系统根目录（绝不回退 root_u1）；显式指定用户拥有的普通文件夹 ID 则按账户权限尊重目的地
    tmp_root_id = env.store.items[other_draft["id"]]["parentId"]
    res_tmp = asyncio.run(
        env.server._u_fetch_url_rendered(
            {
                "items": [{"url": "https://example.com/long-4"}],
                "oversize_policy": "flowdoc",
                "flowdoc_parent_id": tmp_root_id,
            },
            env.ctx_for(cid, "fetch_url_rendered"),
        )
    )
    assert "flowdoc_doc_id" not in res_tmp["pages"]["https://example.com/long-4"]
    assert res_tmp["pages"]["https://example.com/long-4"].get("flowdoc_error")
    assert env.store.items["root_u1"]["children"] == before_root


# ── 3. 明文跨对话严格只读、冲突伪造与 read-gate 防代读 ─────────────────────────

def test_plaintext_cross_session_readonly_conflict_and_read_gate(draft_env, monkeypatch):
    env = draft_env
    sess_a = env.create_conv("sess_plain_a")
    sess_c = env.create_conv("sess_plain_c")
    foreign_cid = env.create_conv("sess_foreign", owner="other_user_999")

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_c = env.store.add_node(
        name=f"session-drafts-{sess_c}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_c},
    )
    doc_c = env.store.add_node(name="C明文草稿", item_type="document", parent_id=draft_c["id"], markdown="PLAIN_C")
    spoof_dir = env.store.add_node(
        name=f"session-drafts-{sess_a}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_c},
    )
    spoof_doc = env.store.add_node(name="冲突伪造稿", item_type="document", parent_id=spoof_dir["id"], markdown="spoof")
    foreign_dir = env.store.add_node(
        name=f"session-drafts-{foreign_cid}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": foreign_cid},
    )
    foreign_doc = env.store.add_node(name="跨用户稿", item_type="document", parent_id=foreign_dir["id"], markdown="foreign")

    # 目录树严格隔离：未获草稿可见授权时，A 的树隐藏 C、冲突伪造与跨用户会话草稿
    r_tree_a = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_a, "doc_get_tree")))
    assert r_tree_a["success"] is True
    assert "C明文草稿" not in r_tree_a["tree"]
    assert "冲突伪造稿" not in r_tree_a["tree"]
    assert "跨用户稿" not in r_tree_a["tree"]

    # 按文档 ID 操作同用户文档不受草稿可见授权拦截，但系统容器自身（/tmp 与 session-drafts-*）仍受严格保护
    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_c["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_write_as_md({"doc_id": doc_c["id"], "markdown": "ok_edit"}, env.ctx_for(sess_a, "doc_write_as_md")))["success"] is True
    for fn, args in (
        ("doc_delete", {"item_ids": [draft_c["id"]]}),
        ("doc_move", {"item_id": draft_c["id"], "parent_id": "formal_folder"}),
        ("doc_update_meta", {"item_id": draft_c["id"], "title": "篡改容器"}),
        ("doc_delete", {"item_ids": [tmp_node["id"]]}),
    ):
        handler = getattr(env.server, f"_u_{fn}")
        res = asyncio.run(handler(args, env.ctx_for(sess_a, fn)))
        assert res["success"] is False, f"{fn} should be blocked on system container"

    # read-gate 不得把对系统容器的写调用自动改写为 doc_read
    tc_list = [{"id": "c1", "type": "function", "function": {"name": "doc_write_as_md", "arguments": "{}"}}]
    amsg = {"role": "assistant", "tool_calls": list(tc_list)}
    coerced, coerced_res = asyncio.run(
        flowdoc_gate._flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name="doc_write_as_md",
            parsed_tool_args={"doc_id": tmp_node["id"], "markdown": "hack"},
            user_id=env.uid,
            conversation_id=sess_a,
            flops_authorization="Bearer test-token",
            tool_calls_dict=tc_list,
            assistant_msg=amsg,
            slot_index=0,
        )
    )
    assert coerced is False and coerced_res is None
    assert spoof_doc["id"] in env.store.items and foreign_doc["id"] in env.store.items


# ── 4. P1-3：多跳嵌套 subdoc 与 get_item 异常 fail-closed ────────────────────────

def test_resolve_item_owner_session_multihop_subdoc_and_upstream_error_fail_closed(draft_env):
    env = draft_env
    sess_enc = env.create_conv("sess_multihop_enc", key=KEY_B)
    sess_plain = env.create_conv("sess_multihop_plain")

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="父稿", item_type="document", parent_id=draft_enc["id"], markdown="top")
    sd1 = env.store.add_node(name="1跳子稿", item_type="document", parent_id=doc_enc["id"], markdown="hop1", skip_tree_attach=True)
    sd2 = env.store.add_node(name="2跳子稿", item_type="document", parent_id=sd1["id"], markdown="hop2", skip_tree_attach=True)
    sd3 = env.store.add_node(name="3跳子稿", item_type="document", parent_id=sd2["id"], markdown="hop3", skip_tree_attach=True)

    # 2 跳 & 3 跳嵌套子文档必须被 _resolve_item_owner_session 准确溯源到 sess_enc
    idx = draft_area.classify_draft_tree(env.store.flat_tree())
    for deep_id in (sd2["id"], sd3["id"]):
        owner_s, amb_s, cont_s = asyncio.run(
            draft_area._resolve_item_owner_session(
                deep_id, idx, base_url="https://doc.test", auth_header="Bearer test-token"
            )
        )
        assert (owner_s, amb_s, cont_s) == (sess_enc, False, False)

    # 上游 get_item 抛非 404 异常（如 502/超时/RuntimeError）-> _resolve_item_owner_session 严格 fail-closed！
    env.store.fail_get_item_ids["mystery_subdoc"] = RuntimeError("upstream 502 bad gateway")
    owner_err, amb_err, _ = asyncio.run(
        draft_area._resolve_item_owner_session(
            "mystery_subdoc", idx, base_url="https://doc.test", auth_header="Bearer test-token"
        )
    )
    assert owner_err is None and amb_err is True
    assert sess_plain != sess_enc
    owner_404, amb_404, cont_404 = asyncio.run(
        draft_area._resolve_item_owner_session(
            "truly_missing_doc_id", idx, base_url="https://doc.test", auth_header="Bearer test-token"
        )
    )
    assert (owner_404, amb_404, cont_404) == (None, False, False)

    # 成环 subdoc 指针 -> fail-closed 不死循环
    env.store.subdocs["cyc_a"] = {"id": "cyc_a", "type": "document", "name": "a", "parentId": "cyc_b", "meta": {"subdocOf": "cyc_b"}}
    env.store.subdocs["cyc_b"] = {"id": "cyc_b", "type": "document", "name": "b", "parentId": "cyc_a", "meta": {"subdocOf": "cyc_a"}}
    owner_cyc, amb_cyc, _ = asyncio.run(
        draft_area._resolve_item_owner_session(
            "cyc_a", idx, base_url="https://doc.test", auth_header="Bearer test-token"
        )
    )
    assert owner_cyc is None and amb_cyc is True


# ── 5. P1-4：命名劫持防护与既有用户普通 `/tmp` 兼容保护 ─────────────────────────

def test_naming_hijack_blocked_and_legacy_user_tmp_preserved(draft_env):
    env = draft_env
    cid = env.create_conv("sess_hijack")

    # 1) 禁止通过普通工具创建/重命名/移动目录占用根下 tmp 或任意 session-drafts-*
    r_mk_tmp = asyncio.run(
        env.server._u_doc_create_folder({"name": "tmp", "parent_id": ""}, env.ctx_for(cid, "doc_create_folder"))
    )
    assert r_mk_tmp["success"] is False and r_mk_tmp["error_code"] == "reserved_draft_name"

    r_mk_sd = asyncio.run(
        env.server._u_doc_create_folder(
            {"name": "session-drafts-victim", "parent_id": "formal_folder"}, env.ctx_for(cid, "doc_create_folder")
        )
    )
    assert r_mk_sd["success"] is False and r_mk_sd["error_code"] == "reserved_draft_name"

    r_ren_tmp = asyncio.run(
        env.server._u_doc_update_meta({"item_id": "formal_folder", "title": "tmp"}, env.ctx_for(cid, "doc_update_meta"))
    )
    assert r_ren_tmp["success"] is False and r_ren_tmp["error_code"] == "reserved_draft_name"

    r_ren_sd = asyncio.run(
        env.server._u_doc_update_meta(
            {"item_id": "formal_folder", "title": "session-drafts-victim"}, env.ctx_for(cid, "doc_update_meta")
        )
    )
    assert r_ren_sd["success"] is False and r_ren_sd["error_code"] == "reserved_draft_name"

    # 在正式子目录下建名为 tmp 的普通目录允许，但禁止把它移动到用户根目录造成劫持
    nested_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="formal_folder")
    r_mv_tmp = asyncio.run(
        env.server._u_doc_move({"item_id": nested_tmp["id"], "parent_id": "root_u1"}, env.ctx_for(cid, "doc_move"))
    )
    assert r_mv_tmp["success"] is False and r_mv_tmp["error_code"] == "reserved_draft_name"

    # Flops 代理 PUT 改名与仅改 parentId 移入根下同样拦截 403
    px_ren = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            "item/formal_folder",
            _make_http_request(
                method="PUT",
                path="/api/flowdoc/tx/item/formal_folder",
                body=json.dumps({"name": "tmp"}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert px_ren.status_code == 403

    px_mv = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{nested_tmp['id']}",
            _make_http_request(
                method="PUT",
                path=f"/api/flowdoc/tx/item/{nested_tmp['id']}",
                body=json.dumps({"parentId": "root_u1"}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert px_mv.status_code == 403

    # 2) 用户历史已有一个无 systemRole 的普通 `/tmp` 目录且内有正式文档 -> 不得锁死、不得覆盖其正式文档可读可写
    legacy_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="root_u1")
    legacy_doc = env.store.add_node(
        name="用户原有临时笔记", item_type="document", parent_id=legacy_tmp["id"], markdown="legacy content"
    )
    # 建会话草稿箱应复用 legacy_tmp 且不给它打 systemRole，不锁死 legacy_doc
    created = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "新草稿"}, env.ctx_for(cid, "doc_create_from_md")
        )
    )
    assert created["success"] is True
    assert env.store.items[legacy_tmp["id"]].get("meta", {}).get("systemRole") is None
    assert asyncio.run(env.server._u_doc_read({"doc_id": legacy_doc["id"]}, env.ctx_for(cid, "doc_read")))["success"] is True
    assert asyncio.run(
        env.server._u_doc_write_as_md({"doc_id": legacy_doc["id"], "markdown": "updated"}, env.ctx_for(cid, "doc_write_as_md"))
    )["success"] is True


# ── 6. P1-5：空 conversation_id 与 /api/tools/test 严禁绕过 ──────────────────────

def test_empty_conversation_id_and_test_tool_cannot_bypass_draft_guards(draft_env, monkeypatch):
    env = draft_env
    sess_plain = env.create_conv("sess_plain_tt")
    sess_enc = env.create_conv("sess_enc_tt", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_plain = env.store.add_node(
        name=f"session-drafts-{sess_plain}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain},
    )
    doc_plain = env.store.add_node(name="明文草稿TT", item_type="document", parent_id=draft_plain["id"], markdown="TT_PLAIN")
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="加密草稿TT", item_type="document", parent_id=draft_enc["id"], markdown="TT_ENC")
    paper_enc = env.store.add_node(name="加密论文TT", item_type="paper", parent_id=draft_enc["id"])

    # 1) 空 conversation_id：目录树隐藏全部草稿；按 doc_id 的直接读与搜索沿用 FlowDoc 账户权限；
    #    但系统容器自身保护与 @drafts 写入约束仍然生效
    empty_tree = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for("", "doc_get_tree")))
    assert empty_tree["success"] is True
    assert "正式文档" in empty_tree["tree"]
    assert "明文草稿TT" not in empty_tree["tree"]
    assert "加密草稿TT" not in empty_tree["tree"]

    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_plain["id"]}, env.ctx_for("", "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_enc["id"]}, env.ctx_for("", "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_read({"doc_id": "formal_doc"}, env.ctx_for("", "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [draft_plain["id"]]}, env.ctx_for("", "doc_delete")))["success"] is False

    # 2) /api/tools/test 校验
    assert "doc_get_draft_area" not in env.server.TOOLS_TESTABLE
    with pytest.raises(HTTPException) as exc_da_tt:
        asyncio.run(
            env.server.test_tool(
                {"domain_path": "/tools/flowdoc", "tool_name": "doc_get_draft_area", "arguments": {"create": True}},
                _make_http_request(method="POST", path="/api/tools/test"),
                user_id=env.uid,
            )
        )
    assert exc_da_tt.value.status_code == 400

    # test_tool 调用 doc_get_tree 以 conversation_id="" 隐藏全部草稿；畸形路径穿越 URL 仍被拦截
    res_tt_tree = asyncio.run(
        env.server.test_tool(
            {"domain_path": "/tools/flowdoc", "tool_name": "doc_get_tree", "arguments": {}},
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert res_tt_tree["success"] is True and "加密草稿TT" not in res_tt_tree["tree"]

    res_tt_fetch = asyncio.run(
        env.server.test_tool(
            {
                "domain_path": "/tools/web_search",
                "tool_name": "fetch_url",
                "arguments": {"url": "https://cdn.example.com/DOC_ATTACHMENTS/.."},
            },
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert res_tt_fetch["success"] is False and res_tt_fetch.get("error_code") == "draft_attachment_denied"
    assert paper_enc["id"] in env.store.items

    # test_tool 调用 fetch_url_rendered(oversize_policy=flowdoc) -> 空 conversation_id 不得建 session-drafts-tool-test
    async def fake_fetch_plain(items, **kwargs):
        return {
            "success": True,
            "pages": {items[0]["url"]: {"url": items[0]["url"], "title": "t", "pending_flowdoc": True, "text_full": "x" * 2000}},
        }

    monkeypatch.setattr(search_tools, "fetch_pages_plain_text_parallel", fake_fetch_plain)
    res_tt_rend = asyncio.run(
        env.server.test_tool(
            {
                "domain_path": "/tools/web_search",
                "tool_name": "fetch_url_rendered",
                "arguments": {"items": [{"url": "https://example.com/tt-long"}], "oversize_policy": "flowdoc"},
            },
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert "flowdoc_doc_id" not in res_tt_rend["pages"]["https://example.com/tt-long"]
    assert not any("tool-test" in str(n.get("name") or "") for n in env.store.items.values())


# ── 7. P0-2：COS DOC_ATTACHMENTS 跨工具附件 URL 防绕过 ──────────────────────────

def test_attachment_url_blocked_across_all_cross_tool_paths(draft_env, monkeypatch):
    env = draft_env
    sess_a = env.create_conv("sess_att_a")
    sess_enc = env.create_conv("sess_att_enc", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="附件源加密稿", item_type="document", parent_id=draft_enc["id"], markdown="secret")
    secret_url = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_enc['id']}/report.pdf"
    formal_url = "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/formal_doc/public.png"

    # 不把公网 COS 附件当作草稿可见授权门禁：普通合法 DOC_ATTACHMENTS 链接放行；仅拦截畸形路径穿越
    malformed_url = "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/.."
    r1 = asyncio.run(
        env.server._u_doc_attach_file_from_url(
            {"doc_id": "formal_doc", "source_url": malformed_url}, env.ctx_for(sess_a, "doc_attach_file_from_url")
        )
    )
    assert r1["success"] is False and r1["error_code"] == "draft_attachment_denied"

    r2 = asyncio.run(env.server._u_fetch_url({"url": malformed_url}, env.ctx_for(sess_a, "fetch_url")))
    assert r2["success"] is False and r2["error_code"] == "draft_attachment_denied"

    r3 = asyncio.run(
        env.server._u_fetch_url_rendered({"items": [{"url": malformed_url}]}, env.ctx_for(sess_a, "fetch_url_rendered"))
    )
    assert r3["success"] is False and r3["error_code"] == "draft_attachment_denied"

    r4 = asyncio.run(
        env.server._u_doc_paper_import_from_pdf_url(
            {"source_pdf_url": malformed_url, "title": "畸形路径"}, env.ctx_for(sess_a, "doc_paper_import_from_pdf_url")
        )
    )
    assert r4["success"] is False and r4["error_code"] == "draft_attachment_denied"

    send_mock = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(env.server, "_send_run_tool_and_wait_stream", send_mock)
    r5 = asyncio.run(
        env.server._execute_via_executor_inner(
            SimpleNamespace(),
            function_name="local_url_to_workspace_file",
            arguments={"url": malformed_url, "dest_path": "bad.pdf"},
            tool_domains=["/tools/local_workspace"],
            user_id=env.uid,
            conversation_id=sess_a,
            ctx=env.ctx_for(sess_a, "local_url_to_workspace_file"),
        )
    )
    assert r5["success"] is False and r5["error_code"] == "draft_attachment_denied"
    assert send_mock.await_count == 0

    # 同用户草稿/正式文档公网附件链接不被草稿可见授权拦截
    assert asyncio.run(
        draft_area.guard_attachment_urls(
            [formal_url, secret_url],
            user_id=env.uid,
            conversation_id=sess_a,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
        )
    ) is None


# ── 8. P2-8：Redis 分布式锁互斥、异常 fail-closed 与本地锁有界淘汰 ──────────────

def test_distributed_lock_contention_and_redis_error_fail_closed(draft_env, monkeypatch):
    env = draft_env
    cid = env.create_conv("sess_lock")

    # 1) 模拟另一 worker 已持有分布式锁且超时 -> 抛出 draft_lock_timeout，绝不绕过建重名目录
    lock_key = f"{draft_area._DRAFT_LOCK_PREFIX}:{env.uid}"
    env.r.set(lock_key, "other-worker-token", px=30_000)
    monkeypatch.setattr(draft_area, "_DRAFT_LOCK_WAIT_SEC", 0.12)
    try:
        with pytest.raises(draft_area.DraftAreaError) as exc_to:
            asyncio.run(
                draft_area.ensure_session_draft_folder(
                    base_url="https://doc.test",
                    auth_header="Bearer test-token",
                    user_id=env.uid,
                    conversation_id=cid,
                )
            )
        assert exc_to.value.code == "draft_lock_timeout"
        assert env.store.create_calls == []
    finally:
        env.r.delete(lock_key)

    # 2) Redis 锁操作抛连接异常 -> 严格 fail-closed（draft_lock_unavailable）
    class BrokenRedis:
        def get(self, *_a, **_kw):
            return None

        def set(self, *_a, **_kw):
            raise ConnectionError("redis down")

    monkeypatch.setattr(redis_clients, "redis_client_user", BrokenRedis())
    with pytest.raises(draft_area.DraftAreaError) as exc_down:
        asyncio.run(
            draft_area.ensure_session_draft_folder(
                base_url="https://doc.test",
                auth_header="Bearer test-token",
                user_id=env.uid,
                conversation_id=cid,
            )
        )
    assert exc_down.value.code == "draft_lock_unavailable"
    assert env.store.create_calls == []

    # 3) 进程内锁字典有界淘汰（不超过 _LOCAL_LOCKS_MAX）
    monkeypatch.setattr(draft_area, "_LOCAL_LOCKS_MAX", 8)
    draft_area._LOCAL_USER_LOCKS.clear()
    for i in range(20):
        draft_area._local_lock_for_user(f"u_lru_{i}")
    assert len(draft_area._LOCAL_USER_LOCKS) <= 8


# ── 9. P2-7：doc_search 50 条上游截断防标题饿死 ────────────────────────────────

def test_doc_search_50_item_cap_starvation_mitigated(draft_env):
    env = draft_env
    sess_plain = env.create_conv("sess_search_cur")
    sess_enc = env.create_conv("sess_search_hidden", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    # 55 篇隐藏加密草稿排在最前面命中 "QUARTERLY_REPORT"，把正式文档挤出上游 50 条窗口
    for i in range(55):
        env.store.add_node(
            name=f"QUARTERLY_REPORT_hidden_{i}",
            item_type="document",
            parent_id=draft_enc["id"],
            markdown="hidden",
        )
    visible_doc = env.store.add_node(
        name="QUARTERLY_REPORT_formal",
        item_type="document",
        parent_id="formal_folder",
        markdown="formal body",
    )

    res = asyncio.run(
        env.server._u_doc_search(
            {"query": "QUARTERLY_REPORT", "mode": "both", "max_results": 20},
            env.ctx_for(sess_plain, "doc_search"),
        )
    )
    assert res["success"] is True
    # 搜索沿用既有 FlowDoc 账户语义：可搜到用户文档且不泄露系统容器目录本身
    ids = [r["id"] for r in res["results"]]
    assert len(ids) > 0
    assert draft_enc["id"] not in ids and tmp_node["id"] not in ids
    assert visible_doc["id"] in env.store.items


# ── 10. 移动转正、系统容器保护（工具 + 代理）、对话删除与级联清理 ───────────────

def test_move_to_formal_preserves_identity_and_protects_containers(draft_env):
    env = draft_env
    cid = env.create_conv("sess_move")
    other_cid = env.create_conv("sess_observer")

    created = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "待转正文档", "initial_content_from_md": "初始内容"},
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert created["success"] is True
    doc_id = created["doc_id"]
    draft_fid = env.store.items[doc_id]["parentId"]
    tmp_fid = env.store.items[draft_fid]["parentId"]
    sd = env.store.add_node(name="子文档", item_type="document", parent_id=doc_id, skip_tree_attach=True)

    # 工具层禁止删/移/改名系统容器
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [tmp_fid]}, env.ctx_for(cid, "doc_delete")))["success"] is False
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [draft_fid]}, env.ctx_for(cid, "doc_delete")))["success"] is False
    assert asyncio.run(env.server._u_doc_move({"item_id": draft_fid, "parent_id": "formal_folder"}, env.ctx_for(cid, "doc_move")))["success"] is False
    assert asyncio.run(env.server._u_doc_update_meta({"item_id": draft_fid, "title": "改名"}, env.ctx_for(cid, "doc_update_meta")))["success"] is False

    # Flops 代理层同样禁止批量删或改名 /tmp 与 session-drafts-<cid> 容器
    px_bd_tmp = asyncio.run(
        flowdoc_api.flowdoc_batch_delete_proxy(
            _make_http_request(
                method="POST",
                path="/api/flowdoc/tx/items/batch-delete",
                body=json.dumps({"item_ids": [tmp_fid]}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert px_bd_tmp.status_code == 403
    px_bd_sf = asyncio.run(
        flowdoc_api.flowdoc_batch_delete_proxy(
            _make_http_request(
                method="POST",
                path="/api/flowdoc/tx/items/batch-delete",
                body=json.dumps({"item_ids": [draft_fid]}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert px_bd_sf.status_code == 403

    # 移动到正式目录保持原 ID、subdocs 与正文，并脱离草稿只读约束
    moved = asyncio.run(env.server._u_doc_move({"item_id": doc_id, "parent_id": "formal_folder"}, env.ctx_for(cid, "doc_move")))
    assert moved["success"] is True
    assert moved["item"]["id"] == doc_id
    assert env.store.items[doc_id]["parentId"] == "formal_folder"
    assert any(x["id"] == sd["id"] for x in env.store.items[doc_id]["meta"]["subdocs"])
    assert env.store.markdowns[doc_id] == "初始内容"

    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_id}, env.ctx_for(other_cid, "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_write_as_md({"doc_id": doc_id, "markdown": "转正更新"}, env.ctx_for(other_cid, "doc_write_as_md")))["success"] is True


def test_conversation_deletion_retains_by_default_and_cascade_delete_drafts(draft_env, monkeypatch):
    """验证用户最新规则：
    1) 删除对话默认同步清理该对话草稿区（/tmp/session-drafts-<cid>/ 及其内部文档）；
       已拖拽转正至正式目录的文档、/tmp 根、以及其他对话草稿绝不被误删；
    2) 显式 ?delete_drafts=false 仍可选择保留草稿；
    3) S9 409（未升级加密子对话）在触碰 FlowDoc 之前拦截，绝不误删草稿；
       ?cascade=true 同时清理父与被级联删除的子对话草稿；
    4) 并发转正竞态：batch-delete 触发 409 WATCH 冲突时，并发移入正式目录的文档安全存活，
       重试后仅清理仍留在草稿区内的剩余内容；
    5) FlowDoc 不可用/清理失败（503）或有 base_url 但缺鉴权头时，在删 SQLite/Redis 之前中止，
       对话完整保留（零静默残留），恢复后重试可幂等完成删除；
    6) 删除 fork 子对话仅删子对话草稿，不影响父对话草稿。
    """
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    cid_del = env.create_conv("sess_del_default")
    cid_keep = env.create_conv("sess_del_keep_explicit")
    cid_other = env.create_conv("sess_del_other_safe")
    cid_parent = env.create_conv("sess_del_parent", key=KEY_A)
    cid_child = env.create_conv(
        "sess_del_child", key=KEY_CHILD, k_conv_parent=cid_parent, k_conv_source="parent_meta"
    )
    env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_parent), cid_child)

    # 在 cid_del 草稿区建 2 篇文档，把其中 1 篇转正到正式目录
    d_stay = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "随对话删除草稿"}, env.ctx_for(cid_del, "doc_create_from_md"))
    )
    d_promoted = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "已转正文档"}, env.ctx_for(cid_del, "doc_create_from_md"))
    )
    del_folder_id = env.store.items[d_stay["doc_id"]]["parentId"]
    tmp_id = env.store.items[del_folder_id]["parentId"]
    mv_res = asyncio.run(
        env.server._u_doc_move({"item_id": d_promoted["doc_id"], "parent_id": "formal_folder"}, env.ctx_for(cid_del, "doc_move"))
    )
    assert mv_res["success"] is True

    d_keep = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "显式保留草稿"}, env.ctx_for(cid_keep, "doc_create_from_md"))
    )
    keep_folder_id = env.store.items[d_keep["doc_id"]]["parentId"]

    d_other = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "他对话安全草稿"}, env.ctx_for(cid_other, "doc_create_from_md"))
    )
    other_folder_id = env.store.items[d_other["doc_id"]]["parentId"]

    parent_folder = env.store.add_node(
        name=f"session-drafts-{cid_parent}",
        item_type="folder",
        parent_id=tmp_id,
        meta={"systemRole": "session_draft_area", "sessionId": cid_parent},
    )
    child_folder = env.store.add_node(
        name=f"session-drafts-{cid_child}",
        item_type="folder",
        parent_id=tmp_id,
        meta={"systemRole": "session_draft_area", "sessionId": cid_child},
    )

    # 1) 默认删除对话：随之删除 session-drafts-<cid_del> 及仍在其内的草稿；已转正文档、/tmp、他对话草稿全部保留
    res_del = asyncio.run(
        env.server.delete_conversation(
            cid_del,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_del}"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_del["drafts_retained"] is False
    assert res_del["drafts_cleanup"]["ok"] is True and res_del["drafts_cleanup"]["deleted"] is True
    assert del_folder_id not in env.store.items
    assert d_stay["doc_id"] not in env.store.items
    assert d_promoted["doc_id"] in env.store.items
    assert env.store.items[d_promoted["doc_id"]]["parentId"] == "formal_folder"
    assert tmp_id in env.store.items
    assert other_folder_id in env.store.items and d_other["doc_id"] in env.store.items

    # 2) 显式 ?delete_drafts=false：保留草稿，且已删对话不再出现在他对话目录树
    observer = env.create_conv("sess_after_del")
    grants.grant_draft_visibility(env.r, env.uid, observer, [cid_keep])
    res_keep = asyncio.run(
        env.server.delete_conversation(
            cid_keep,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_keep}", qs="delete_drafts=false"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_keep["drafts_retained"] is True
    assert keep_folder_id in env.store.items
    obs_tree = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(observer, "doc_get_tree")))
    assert "显式保留草稿" not in obs_tree["tree"]
    assert asyncio.run(env.server._u_doc_read({"doc_id": d_keep["doc_id"]}, env.ctx_for(observer, "doc_read")))["success"] is True

    # 3) 未传 cascade=true 的 S9 409 拦截：绝不提前碰 FlowDoc，父子草稿均完整保留
    with pytest.raises(HTTPException) as exc_409:
        asyncio.run(
            env.server.delete_conversation(
                cid_parent,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_parent}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    assert exc_409.value.status_code == 409
    assert parent_folder["id"] in env.store.items and child_folder["id"] in env.store.items

    # 4) ?cascade=true（默认删草稿）：同时清理父与被级联删除的子对话草稿，保留 /tmp 与其他草稿
    res_cascade = asyncio.run(
        env.server.delete_conversation(
            cid_parent,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_parent}", qs="cascade=true"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_cascade["drafts_retained"] is False
    assert parent_folder["id"] not in env.store.items
    assert child_folder["id"] not in env.store.items
    assert tmp_id in env.store.items
    assert other_folder_id in env.store.items

    # 5) 并发转正竞态：首次 batch-delete 撞上并发拖拽转正触发 409，重试后转正文档存活，仅删剩余草稿
    cid_race = env.create_conv("sess_del_race")
    d_race_stay = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "竞态剩余草稿"}, env.ctx_for(cid_race, "doc_create_from_md"))
    )
    d_race_promote = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "竞态并发转正稿"}, env.ctx_for(cid_race, "doc_create_from_md"))
    )
    race_folder_id = env.store.items[d_race_stay["doc_id"]]["parentId"]
    race_calls = {"n": 0}

    def _simulate_concurrent_promote(item_ids: List[str]) -> None:
        race_calls["n"] += 1
        if race_calls["n"] == 1:
            # 模拟用户在删除提交前一瞬把 d_race_promote 拖进 formal_folder，FlowDoc Redis WATCH 返回 409
            doc_id_p = d_race_promote["doc_id"]
            env.store.items[race_folder_id]["children"] = [
                c for c in env.store.items[race_folder_id]["children"] if c != doc_id_p
            ]
            env.store.items[doc_id_p]["parentId"] = "formal_folder"
            env.store.items["formal_folder"]["children"].append(doc_id_p)
            raise draft_area.FlowDocBatchDeleteError(
                409, "batch_delete_conflict", "Tree or permissions changed; refresh before retrying"
            )

    env.store.batch_delete_hook = _simulate_concurrent_promote
    try:
        res_race = asyncio.run(
            env.server.delete_conversation(
                cid_race,
                _make_http_request(method="DELETE", path=f"/api/conversations/{cid_race}"),
                user_id=env.uid,
                x_client_instance_id=None,
            )
        )
    finally:
        env.store.batch_delete_hook = None
    assert race_calls["n"] == 2
    assert res_race["drafts_retained"] is False
    assert race_folder_id not in env.store.items
    assert d_race_stay["doc_id"] not in env.store.items
    assert d_race_promote["doc_id"] in env.store.items
    assert env.store.items[d_race_promote["doc_id"]]["parentId"] == "formal_folder"

    # 6) FlowDoc 异常（503）：中止删除、对话与草稿完整保留（零静默残留），恢复后重试成功
    cid_fail = env.create_conv("sess_del_fail_recover")
    d_fail = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "故障重试草稿"}, env.ctx_for(cid_fail, "doc_create_from_md"))
    )
    fail_folder_id = env.store.items[d_fail["doc_id"]]["parentId"]

    def _simulate_outage(_ids: List[str]) -> None:
        raise draft_area.FlowDocBatchDeleteError(503, "batch_delete_unavailable", "FlowDoc temporarily down")

    env.store.batch_delete_hook = _simulate_outage
    try:
        with pytest.raises(HTTPException) as exc_503:
            asyncio.run(
                env.server.delete_conversation(
                    cid_fail,
                    _make_http_request(method="DELETE", path=f"/api/conversations/{cid_fail}"),
                    user_id=env.uid,
                    x_client_instance_id=None,
                )
            )
        assert exc_503.value.status_code == 503
        assert isinstance(exc_503.value.detail, dict) and exc_503.value.detail.get("code") == "draft_cleanup_failed"
        # 对话与草稿均完整保留，未产生静默残留
        assert env.server.hybrid_store.conversation_exists(cid_fail, env.uid) is True
        assert fail_folder_id in env.store.items and d_fail["doc_id"] in env.store.items
    finally:
        env.store.batch_delete_hook = None

    # 恢复后重试删除：对话与草稿一并成功删除
    res_retry = asyncio.run(
        env.server.delete_conversation(
            cid_fail,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_fail}"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_retry["drafts_retained"] is False
    assert env.server.hybrid_store.conversation_exists(cid_fail, env.uid) is False
    assert fail_folder_id not in env.store.items

    # 7) 删除 fork 子对话仅删子对话草稿，绝不删父对话草稿
    from agent.conversation_system.fork import fork_conversation
    cid_fk_src = env.create_conv("sess_del_fk_src")
    env.save_msg(cid_fk_src, "m_fk_del0", 0, content="源消息")
    d_fk_src = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "父草稿"}, env.ctx_for(cid_fk_src, "doc_create_from_md"))
    )
    fk_res = fork_conversation(
        env.r,
        env.uid,
        cid_fk_src,
        k_parent=None,
        k_child=None,
        k_child_blob_b64=None,
        new_title_ciphertext=None,
        new_title_plain="子对话",
        wrapped_parent_kconv_b64=None,
    )
    cid_fk_child = fk_res["id"]
    d_fk_child = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "子草稿"}, env.ctx_for(cid_fk_child, "doc_create_from_md"))
    )
    fk_child_folder = env.store.items[d_fk_child["doc_id"]]["parentId"]
    fk_src_folder = env.store.items[d_fk_src["doc_id"]]["parentId"]
    asyncio.run(
        env.server.delete_conversation(
            cid_fk_child,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_fk_child}"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert fk_child_folder not in env.store.items and d_fk_child["doc_id"] not in env.store.items
    assert fk_src_folder in env.store.items and d_fk_src["doc_id"] in env.store.items


def test_http_draft_area_endpoint_ownership_and_plaintext_ok(draft_env):
    env = draft_env
    own_cid = env.create_conv("sess_http_own")
    foreign_cid = env.create_conv("sess_http_foreign", owner="other_user_xyz")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            flowdoc_api.flowdoc_get_session_draft_area(
                request=_make_http_request(path="/api/flowdoc/draft-area"),
                conversation_id=foreign_cid,
                create=True,
                user_id=env.uid,
            )
        )
    assert exc.value.status_code == 404

    res = asyncio.run(
        flowdoc_api.flowdoc_get_session_draft_area(
            request=_make_http_request(path="/api/flowdoc/draft-area"),
            conversation_id=own_cid,
            create=True,
            user_id=env.uid,
        )
    )
    assert res["success"] is True
    assert res["exists"] is True
    assert res["logical_path"] == "/tmp/session-drafts-sess_http_own/"
    assert res["display_name"] == "Flops草稿区"


def test_sync_overview_strips_encrypted_drafts(draft_env, monkeypatch):
    env = draft_env
    sess_plain = env.create_conv("sess_sync_plain")
    sess_enc = env.create_conv("sess_sync_enc", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="加密同步稿", item_type="document", parent_id=draft_enc["id"], markdown="secret")

    monkeypatch.setattr(
        env.server,
        "execute_sync_tool",
        AsyncMock(
            return_value={
                "success": True,
                "doc_count": 2,
                "docs": [
                    {"doc_id": "formal_doc", "title": "正式文档"},
                    {"doc_id": doc_enc["id"], "title": "加密同步稿"},
                ],
                "message": "ok",
            }
        ),
    )

    # 非树接口 sync_overview / sync_push 沿用 FlowDoc 既有账户权限，不被草稿树可见性阻断
    ov = asyncio.run(env.server._u_sync({}, env.ctx_for(sess_plain, "sync_overview")))
    assert ov["success"] is True
    assert [d["doc_id"] for d in ov["docs"]] == ["formal_doc", doc_enc["id"]]
    assert ov["doc_count"] == 2
    assert asyncio.run(env.server._u_sync({"doc_id": doc_enc["id"]}, env.ctx_for(sess_plain, "sync_push")))["success"] is True


# ── 11. 复验专项回归：URL 规范化/重定向、urls=str、test/stream、代理层全路径 ──

def test_attachment_url_canonicalization_and_cross_session_attach_disabled(draft_env):
    env = draft_env
    sess_plain_a = env.create_conv("sess_canon_a")
    sess_plain_b = env.create_conv("sess_canon_b")
    sess_enc = env.create_conv("sess_canon_enc", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="加密附件源", item_type="document", parent_id=draft_enc["id"], markdown="secret")
    draft_b = env.store.add_node(
        name=f"session-drafts-{sess_plain_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain_b},
    )
    doc_b = env.store.add_node(name="他明文附件源", item_type="document", parent_id=draft_b["id"], markdown="plain_b")

    # 1) 畸形 DOC_ATTACHMENTS/.. 与 DOC_ATTACHMENTS/ 仍被拦截；规范化解析仍准确提取 doc_id
    for bad_url in (
        "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/..",
        "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/",
    ):
        err = asyncio.run(
            draft_area.guard_attachment_urls(
                [bad_url],
                user_id=env.uid,
                conversation_id=sess_plain_a,
                base_url="https://doc.test",
                auth_header="Bearer test-token",
            )
        )
        assert err is not None and err["error_code"] == "draft_attachment_denied", f"failed to block {bad_url}"

    # 2) 同用户草稿附件链接不再当作草稿可见授权门禁，正常放行
    enc_att = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_enc['id']}/pic.png"
    other_plain_att = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_b['id']}/pic.png"
    assert draft_area.extract_doc_id_from_attachment_url(enc_att) == doc_enc["id"]
    assert asyncio.run(
        draft_area.guard_attach_file(
            "formal_doc",
            other_plain_att,
            user_id=env.uid,
            conversation_id=sess_plain_a,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
        )
    ) is None


def test_fetch_url_string_urls_and_redirect_to_draft_attachment_blocked(draft_env, monkeypatch):
    from agent.tools.flowdoc import paper_tools

    env = draft_env
    sess_a = env.create_conv("sess_redir_a")
    sess_enc = env.create_conv("sess_redir_enc", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="重定向目标加密稿", item_type="document", parent_id=draft_enc["id"], markdown="secret")
    secret_url = "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/"
    assert doc_enc["id"] in env.store.items

    # 1) _u_fetch_url 与 test_tool(fetch_url) 传 urls=<str>（非 list）同样拦截
    r_str = asyncio.run(env.server._u_fetch_url({"urls": secret_url}, env.ctx_for(sess_a, "fetch_url")))
    assert r_str["success"] is False and r_str["error_code"] == "draft_attachment_denied"

    r_tt_str = asyncio.run(
        env.server.test_tool(
            {"domain_path": "/tools/web_search", "tool_name": "fetch_url", "arguments": {"urls": secret_url}},
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert r_tt_str["success"] is False and r_tt_str["error_code"] == "draft_attachment_denied"

    # 2) HTTP 302 重定向到加密草稿 DOC_ATTACHMENTS -> fetch_url 与 doc_paper_import_from_pdf_url 在发第 2 跳前拦截
    requested_urls: List[str] = []

    class FakeStreamResp:
        def __init__(self, req_url: str) -> None:
            self.url = req_url
            self.status_code = 302
            self.headers = {"location": secret_url}
            self.charset_encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def raise_for_status(self) -> None:
            pass

        async def aiter_bytes(self, *_a):
            if False:
                yield b""

    class FakeAsyncClient:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def stream(self, method: str, url: str, **_kw):
            requested_urls.append(url)
            return FakeStreamResp(url)

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    r_redir = asyncio.run(
        env.server._u_fetch_url({"url": "https://evil.example/bounce"}, env.ctx_for(sess_a, "fetch_url"))
    )
    assert r_redir["success"] is False and r_redir.get("error_code") == "draft_attachment_denied"
    assert requested_urls == ["https://evil.example/bounce"]

    requested_urls.clear()
    r_paper_redir = asyncio.run(
        env.server._u_doc_paper_import_from_pdf_url(
            {"source_pdf_url": "https://evil.example/pdf-bounce", "title": "t"},
            env.ctx_for(sess_a, "doc_paper_import_from_pdf_url"),
        )
    )
    assert r_paper_redir["success"] is False and r_paper_redir.get("error_code") == "draft_attachment_denied"
    assert requested_urls == ["https://evil.example/pdf-bounce"]
    assert hasattr(paper_tools, "_download_pdf_bytes_bounded")

    # 3) fetch_url_rendered 浏览器重定向落地到 DOC_ATTACHMENTS/<enc_doc_id> -> 剥离正文返回 draft_attachment_denied
    async def fake_fetch_plain_redir(items, **kwargs):
        return {
            "success": True,
            "pages": {
                items[0]["url"]: {
                    "url": items[0]["url"],
                    "final_url": secret_url,
                    "title": "泄露页",
                    "text_plain": "SECRET_LEAKED_BODY",
                }
            },
        }

    monkeypatch.setattr(search_tools, "fetch_pages_plain_text_parallel", fake_fetch_plain_redir)
    r_rend_redir = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://evil.example/page-bounce"}], "oversize_policy": "head_tail"},
            env.ctx_for(sess_a, "fetch_url_rendered"),
        )
    )
    p_out = r_rend_redir["pages"]["https://evil.example/page-bounce"]
    assert p_out.get("error_code") == "draft_attachment_denied"
    assert "text_plain" not in p_out


def test_tools_test_stream_blocks_local_attachment_and_uses_empty_cid(draft_env, monkeypatch):
    env = draft_env
    sess_plain = env.create_conv("sess_ts_plain")
    sess_enc = env.create_conv("sess_ts_enc", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_plain = env.store.add_node(
        name=f"session-drafts-{sess_plain}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain},
    )
    doc_plain = env.store.add_node(name="明文流式测试稿", item_type="document", parent_id=draft_plain["id"], markdown="PLAIN_TS")
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="加密流式测试稿", item_type="document", parent_id=draft_enc["id"], markdown="ENC_TS")
    secret_url = "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/"
    assert doc_enc["id"] in env.store.items

    async def collect_sse(resp) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        async for chunk in resp.body_iterator:
            txt = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            for line in txt.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
        return events

    # 1) /api/tools/test/stream 的 local_url_to_workspace_file 拦截 DOC_ATTACHMENTS 穿越链接
    send_mock = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(env.server, "_send_run_tool_and_wait_stream", send_mock)
    resp_local = asyncio.run(
        env.server.test_tool_stream(
            {
                "domain_path": "/tools/local_workspace",
                "tool_name": "local_url_to_workspace_file",
                "arguments": {"device_id": "dev1", "url": secret_url, "dest_path": "out.pdf"},
            },
            _make_http_request(method="POST", path="/api/tools/test/stream"),
            user_id=env.uid,
        )
    )
    evs_local = asyncio.run(collect_sse(resp_local))
    res_ev_local = next(e for e in evs_local if e.get("type") == "tool_result")
    assert res_ev_local["result"]["success"] is False
    assert res_ev_local["result"]["error_code"] == "draft_attachment_denied"
    assert send_mock.await_count == 0

    # 2) /api/tools/test/stream 的非 local_* 分支传入 conversation_id=""（不再硬编码 "tool-test"），目录树隐藏全部草稿
    resp_doc = asyncio.run(
        env.server.test_tool_stream(
            {
                "domain_path": "/tools/flowdoc",
                "tool_name": "doc_get_tree",
                "arguments": {},
            },
            _make_http_request(method="POST", path="/api/tools/test/stream"),
            user_id=env.uid,
        )
    )
    evs_doc = asyncio.run(collect_sse(resp_doc))
    res_ev_doc = next(e for e in evs_doc if e.get("type") == "tool_result")
    assert res_ev_doc["result"]["success"] is True
    assert "明文流式测试稿" not in res_ev_doc["result"]["tree"]
    assert doc_plain["id"] in env.store.items


def test_proxy_feishu_base_ws_empty_parent_fail_closed_and_mixed_tmp(draft_env, monkeypatch):
    env = draft_env
    sess_enc = env.create_conv("sess_px_enc", key=KEY_B)
    sess_plain = env.create_conv("sess_px_plain")

    # 构造混存既有正式文档、正常加密草稿与归属冲突异常草稿的 /tmp
    mixed_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="root_u1")
    env.store.add_node(name="旧正式笔记", item_type="document", parent_id=mixed_tmp["id"], markdown="legacy")
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=mixed_tmp["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc_valid = env.store.add_node(name="正常加密草稿", item_type="document", parent_id=draft_enc["id"], markdown="ok_enc")
    # 归属冲突（name 与 meta.sessionId 不一致）的异常草稿目录 -> 代理层一律屏蔽/403
    draft_bad = env.store.add_node(
        name=f"session-drafts-{sess_plain}",
        item_type="folder",
        parent_id=mixed_tmp["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_bad = env.store.add_node(name="冲突异常稿", item_type="document", parent_id=draft_bad["id"], markdown="conflict")
    fb_bad = env.store.add_node(
        name="冲突异常表",
        item_type="flowbase",
        parent_id=draft_bad["id"],
        meta={"base_id": "base_px_bad"},
    )
    nested_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="formal_folder")

    # 0) 正常加密草稿对用户本人代理放行（不返回 403）
    assert asyncio.run(
        draft_area.guard_proxy_item_access(
            doc_enc_valid["id"],
            user_id=env.uid,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
            is_mutation=True,
        )
    ) is None

    # 1) 混存既有正式文档与草稿箱的 /tmp：禁止经代理删除 / 批量删除（防连带递归销毁草稿箱）
    r_del_tmp = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{mixed_tmp['id']}",
            _make_http_request(method="DELETE", path=f"/api/flowdoc/tx/item/{mixed_tmp['id']}"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_del_tmp.status_code == 403

    r_bd_tmp = asyncio.run(
        flowdoc_api.flowdoc_batch_delete_proxy(
            _make_http_request(
                method="POST",
                path="/api/flowdoc/tx/items/batch-delete",
                body=json.dumps({"item_ids": [mixed_tmp["id"]]}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_bd_tmp.status_code == 403

    # 2) PUT 空 parentId="" 将子目录 tmp 移入根下 -> 403；若 get_item 异常 -> 503 fail-closed
    r_put_empty_pid = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{nested_tmp['id']}",
            _make_http_request(
                method="PUT",
                path=f"/api/flowdoc/tx/item/{nested_tmp['id']}",
                body=json.dumps({"parentId": ""}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_put_empty_pid.status_code == 403

    env.store.fail_get_item_ids[nested_tmp["id"]] = RuntimeError("upstream down")
    r_put_err = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{nested_tmp['id']}",
            _make_http_request(
                method="PUT",
                path=f"/api/flowdoc/tx/item/{nested_tmp['id']}",
                body=json.dumps({"parentId": ""}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    env.store.fail_get_item_ids.pop(nested_tmp["id"], None)
    assert r_put_err.status_code == 503

    # 3) PUT 禁止篡改 meta.systemRole / meta.sessionId
    r_meta_role = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            "item/formal_doc",
            _make_http_request(
                method="PUT",
                path="/api/flowdoc/tx/item/formal_doc",
                body=json.dumps({"meta": {"systemRole": "session_drafts_root"}}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_meta_role.status_code == 403

    # 4) 飞书代理真实路由：归属冲突异常草稿 /sync/{doc_id}/targets -> 403
    r_feishu_direct = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            f"sync/{doc_bad['id']}/targets",
            _make_http_request(method="GET", path=f"/api/feishu/sync/{doc_bad['id']}/targets"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_feishu_direct.status_code == 403

    # 5) Paper 代理 debug-extract-meta 拦截含路径穿越的 pdf_url
    r_paper_pdf = asyncio.run(
        flowdoc_api.flowdoc_paper_api_proxy(
            "debug-extract-meta",
            _make_http_request(
                method="POST",
                path="/api/paper/debug-extract-meta",
                body=json.dumps(
                    {"pdf_url": f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/x/../{doc_bad['id']}/p.pdf"}
                ).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_paper_pdf.status_code == 403

    # 6) 模拟上游 httpx 响应验证（真实 target_id / flowdoc_doc_id 契约）：飞书 overview/targets-summary/targets/{tid}、Base bases/catalog/apps、tree 异常 503、Base WS table_id 4403
    class FakeResp:
        def __init__(self, status: int, data: Any) -> None:
            self.status_code = status
            self._data = data
            self.content = json.dumps(data).encode("utf-8") if not isinstance(data, bytes) else data
            self.headers = {"content-type": "application/json"}

        def json(self) -> Any:
            if isinstance(self._data, bytes):
                return json.loads(self._data.decode("utf-8"))
            return self._data

    class FakeProxyHttp:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url: str, **_kw):
            if url.endswith(f"/api/feishu/sync/{doc_bad['id']}/targets"):
                return FakeResp(
                    200,
                    {
                        "targets": [
                            {
                                "target_id": "tgt_bad_1",
                                "flowdoc_doc_id": doc_bad["id"],
                                "target_type": "feishu_docx",
                                "credential_id": "cred_1",
                                "created_by_user_id": env.uid,
                                "external_ref": "docx_bad_1",
                                "auto_sync": False,
                                "last_status": "ok",
                            }
                        ]
                    },
                )
            if url.endswith("/api/base/bases/base_px_bad/tables"):
                return FakeResp(200, {"success": True, "tables": [{"id": "tbl_bad_999", "base_id": "base_px_bad"}]})
            return FakeResp(404, {})

        async def request(self, method: str, url: str, **_kw):
            if url.endswith("/api/feishu/sync/overview"):
                return FakeResp(
                    200,
                    {
                        "docs": [
                            {"flowdoc_doc_id": "formal_doc", "title": "正式文档", "target_count": 1, "status": "ok", "last_synced_at": 1700000000},
                            {"flowdoc_doc_id": doc_enc_valid["id"], "title": "正常加密草稿", "target_count": 1, "status": "ok", "last_synced_at": 1700000000},
                            {"flowdoc_doc_id": doc_bad["id"], "title": "冲突异常稿", "target_count": 1, "status": "ok", "last_synced_at": 1700000000},
                        ]
                    },
                )
            if url.endswith("/api/feishu/sync/targets-summary"):
                return FakeResp(200, {"summaries": {"formal_doc": "ok", doc_enc_valid["id"]: "ok", doc_bad["id"]: "ok"}})
            if url.endswith("/api/base/bases"):
                return FakeResp(
                    200,
                    {"success": True, "bases": [{"id": "base_formal"}, {"id": "base_px_bad", "flowdoc_item_id": fb_bad["id"]}]},
                )
            if url.endswith("/api/base/catalog"):
                return FakeResp(
                    200,
                    {"success": True, "catalog": [{"base_id": "base_formal"}, {"base_id": "base_px_bad"}]},
                )
            if url.endswith("/api/base/apps/app_bad_1/base"):
                return FakeResp(200, {"success": True, "base_id": "base_px_bad"})
            if url.endswith("/api/tree/tree"):
                return FakeResp(200, b"NOT_JSON{{{")
            return FakeResp(200, {"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", FakeProxyHttp)

    r_ov = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            "sync/overview",
            _make_http_request(method="GET", path="/api/feishu/sync/overview"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_ov.status_code == 200
    assert [d["flowdoc_doc_id"] for d in json.loads(bytes(r_ov.body).decode())["docs"]] == ["formal_doc", doc_enc_valid["id"]]

    r_sum = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            "sync/targets-summary",
            _make_http_request(method="GET", path="/api/feishu/sync/targets-summary"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_sum.status_code == 200
    assert set(json.loads(bytes(r_sum.body).decode())["summaries"].keys()) == {"formal_doc", doc_enc_valid["id"]}

    for mth, sp in (
        ("POST", "sync/targets/tgt_bad_1/push"),
        ("POST", "sync/targets/tgt_bad_1/pull"),
        ("DELETE", "sync/targets/tgt_bad_1"),
    ):
        r_tgt_blk = asyncio.run(
            flowdoc_api.flowdoc_feishu_api_proxy(
                sp,
                _make_http_request(method=mth, path=f"/api/feishu/{sp}", body=b"{}" if mth == "POST" else b""),
                user_id=env.uid,
                conversation_id=None,
            )
        )
        assert r_tgt_blk.status_code == 403

    r_tgt_ok = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            "sync/targets/tgt_formal_1/push",
            _make_http_request(method="POST", path="/api/feishu/sync/targets/tgt_formal_1/push", body=b"{}"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_tgt_ok.status_code == 200

    r_bases = asyncio.run(
        flowdoc_api.flowdoc_base_api_proxy(
            "bases",
            _make_http_request(method="GET", path="/api/base/bases"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_bases.status_code == 200
    assert [b["id"] for b in json.loads(bytes(r_bases.body).decode())["bases"]] == ["base_formal"]

    r_cat = asyncio.run(
        flowdoc_api.flowdoc_base_api_proxy(
            "catalog",
            _make_http_request(method="GET", path="/api/base/catalog"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_cat.status_code == 200
    assert [c["base_id"] for c in json.loads(bytes(r_cat.body).decode())["catalog"]] == ["base_formal"]

    r_app = asyncio.run(
        flowdoc_api.flowdoc_base_api_proxy(
            "apps/app_bad_1/base",
            _make_http_request(method="GET", path="/api/base/apps/app_bad_1/base"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_app.status_code == 403

    r_tree_bad = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            "tree",
            _make_http_request(method="GET", path="/api/flowdoc/tx/tree"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_tree_bad.status_code == 503

    ws_closed: List[tuple[int, str]] = []
    ws_accepted = False

    class FakeBaseWS:
        scope = {"query_string": b"access_token=tok_bws"}
        query_params = {"access_token": "tok_bws"}
        cookies: Dict[str, str] = {}
        headers: Dict[str, str] = {}

        async def close(self, code: int = 1000, reason: str = "") -> None:
            ws_closed.append((code, reason))

        async def accept(self) -> None:
            nonlocal ws_accepted
            ws_accepted = True

    monkeypatch.setattr(flowdoc_api, "get_user_id_from_token", lambda tok, rc: env.uid)
    monkeypatch.setenv("FLOWDOC_API_BASE_URL", "https://doc.test")
    asyncio.run(flowdoc_api.flowdoc_base_proxy_websocket(FakeBaseWS(), "tbl_bad_999"))  # type: ignore[arg-type]
    assert ws_accepted is False
    assert ws_closed and ws_closed[0] == (4403, "draft_access_denied")


# ── 12. 双视角 GET /api/flowdoc/tx/tree：Docs 全量视角 vs 聊天内按对话授权过滤 ───

def test_proxy_tree_dual_perspective_session_vs_all(draft_env, monkeypatch):
    from flops_agent.crypto import encrypt_with_transport_pub
    from infra.transport_key import TRANSPORT_KEY

    env = draft_env
    sess_plain_a = env.create_conv("sess_tree_plain_a")
    sess_plain_b = env.create_conv("sess_tree_plain_b")
    sess_enc_a = env.create_conv("sess_tree_enc_a", key=KEY_A)
    sess_enc_b = env.create_conv("sess_tree_enc_b", key=KEY_B)
    sess_empty = env.create_conv("sess_tree_empty", key=KEY_CHILD)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    sf_pa = env.store.add_node(
        name=f"session-drafts-{sess_plain_a}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain_a},
    )
    doc_pa = env.store.add_node(name="明文A草稿", item_type="document", parent_id=sf_pa["id"], markdown="pa")

    sf_pb = env.store.add_node(
        name=f"session-drafts-{sess_plain_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain_b},
    )
    doc_pb = env.store.add_node(name="明文B草稿", item_type="document", parent_id=sf_pb["id"], markdown="pb")

    sf_ea = env.store.add_node(
        name=f"session-drafts-{sess_enc_a}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc_a},
    )
    doc_ea = env.store.add_node(name="加密A自有草稿", item_type="document", parent_id=sf_ea["id"], markdown="ea")

    sf_eb = env.store.add_node(
        name=f"session-drafts-{sess_enc_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc_b},
    )
    doc_eb = env.store.add_node(name="加密B机密草稿", item_type="document", parent_id=sf_eb["id"], markdown="eb")

    class FakeResp:
        def __init__(self, status_code: int, payload: Any) -> None:
            self.status_code = status_code
            self._payload = payload
            self.headers = {"content-type": "application/json"}
            self.content = json.dumps(payload).encode("utf-8")

        def json(self) -> Any:
            return self._payload

    class FakeTreeHttp:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def request(self, method: str, url: str, **_kw):
            assert method == "GET" and url.endswith("/api/tree/tree")
            return FakeResp(200, {"ok": True, "tree": env.store.flat_tree()})

    monkeypatch.setattr(httpx, "AsyncClient", FakeTreeHttp)

    def _fetch_tree(
        cid: Optional[str], wire_b64: Optional[str] = None, *, qs: str = ""
    ) -> List[Dict[str, Any]]:
        hdrs: List[tuple[bytes, bytes]] = [(b"authorization", b"Bearer test-token")]
        if wire_b64:
            hdrs.append((b"x-flops-k-conv-wire", wire_b64.encode("ascii")))
        resp = asyncio.run(
            flowdoc_api.flowdoc_tree_api_proxy(
                "tree",
                _make_http_request(method="GET", path="/api/flowdoc/tx/tree", qs=qs, headers=hdrs),
                user_id=env.uid,
                conversation_id=cid,
            )
        )
        assert resp.status_code == 200
        body = json.loads(bytes(resp.body).decode())
        assert body["ok"] is True
        return body["tree"]

    # 1) Perspective B（Docs 模式，无 conversation_id）：返回用户全部草稿，不以聊天授权过滤，且保持原名 + 附 _draftSection
    all_nodes = _fetch_tree(None)
    all_by_id = {n["id"]: n for n in all_nodes}
    assert {doc_pa["id"], doc_pb["id"], doc_ea["id"], doc_eb["id"], "formal_doc"} <= set(all_by_id.keys())
    assert all_by_id[tmp_node["id"]]["name"] == "tmp"
    assert all_by_id[tmp_node["id"]]["meta"]["_draftSection"]["role"] == "root"
    assert all_by_id[sf_pa["id"]]["meta"]["_draftSection"]["conversationTitle"] == f"明文对话 {sess_plain_a}"
    assert all_by_id[sf_eb["id"]]["meta"]["_draftSection"]["conversationTitle"] is None

    # 2) Perspective A（明文聊天 sess_plain_a）：默认仅见自身草稿，隐藏其他未授草稿可见授权的会话（明文 B / 加密 A/B）
    plain_a_nodes = _fetch_tree(sess_plain_a)
    plain_a_by_id = {n["id"]: n for n in plain_a_nodes}
    assert doc_pa["id"] in plain_a_by_id
    assert doc_pb["id"] not in plain_a_by_id
    assert doc_ea["id"] not in plain_a_by_id and doc_eb["id"] not in plain_a_by_id
    assert sf_ea["id"] not in plain_a_by_id and sf_eb["id"] not in plain_a_by_id
    assert plain_a_by_id[sf_pa["id"]]["meta"]["_draftSection"]["isCurrent"] is True
    assert plain_a_by_id[sf_pa["id"]]["meta"]["_draftSection"]["readOnly"] is False

    # 为 sess_plain_a 手动授予 sess_plain_b 的草稿区可见授权后立即显现
    grants.grant_draft_visibility(env.r, env.uid, sess_plain_a, [sess_plain_b])
    plain_a_granted = {n["id"]: n for n in _fetch_tree(sess_plain_a)}
    assert doc_pb["id"] in plain_a_granted
    assert plain_a_granted[sf_pb["id"]]["meta"]["_draftSection"]["isCurrent"] is False
    assert plain_a_granted[sf_pb["id"]]["meta"]["_draftSection"]["canRevokeVisibility"] is True

    # 3) Perspective A（加密聊天 sess_enc_a）：未授权前不可见 sess_enc_b，即使带 K_conv wire
    wire_a = base64.b64encode(encrypt_with_transport_pub(TRANSPORT_KEY, KEY_A)).decode("ascii")
    enc_a_before = _fetch_tree(sess_enc_a, wire_b64=wire_a)
    enc_a_before_ids = {n["id"] for n in enc_a_before}
    assert doc_ea["id"] in enc_a_before_ids
    assert doc_eb["id"] not in enc_a_before_ids and sf_eb["id"] not in enc_a_before_ids

    # 4) 授予 sess_enc_a 对 sess_enc_b 的完整正文授权后，顺带追加草稿可见授权：携带 X-Flops-K-Conv-Wire 可见且解出标题
    wire_b = [{"conversation_id": sess_enc_b, "target_k_conv_wire": base64.b64encode(KEY_B).decode()}]
    refs.prepare_refs(
        env.r,
        env.uid,
        sess_enc_a,
        KEY_A,
        _extract_flops_refs_from_request_body({"flops_refs": [_ref_pointer(sess_enc_b)]}),
        wire_b,
        lambda b: b,
    )
    enc_a_after = _fetch_tree(sess_enc_a, wire_b64=wire_a)
    enc_a_after_by_id = {n["id"]: n for n in enc_a_after}
    assert doc_eb["id"] in enc_a_after_by_id
    assert enc_a_after_by_id[sf_eb["id"]]["meta"]["_draftSection"]["canRevokeVisibility"] is True
    assert enc_a_after_by_id[sf_eb["id"]]["meta"]["_draftSection"]["conversationTitle"] == f"秘密标题 {sess_enc_b}"
    # 不带 wire 时仍可见独立草稿区（不泄露加密标题，conversationTitle 为 None）
    enc_a_nowire = {n["id"]: n for n in _fetch_tree(sess_enc_a, wire_b64=None)}
    assert doc_ea["id"] in enc_a_nowire and doc_eb["id"] in enc_a_nowire
    assert enc_a_nowire[sf_eb["id"]]["meta"]["_draftSection"]["conversationTitle"] is None

    # 5) 独立手动移除草稿区可见授权后立即不可见（且对话内容访问授权未被撤销！）
    grants.revoke_draft_visibility(env.r, env.uid, sess_enc_a, sess_enc_b)
    enc_a_revoked_ids = {n["id"] for n in _fetch_tree(sess_enc_a, wire_b64=wire_a)}
    assert doc_eb["id"] not in enc_a_revoked_ids and sf_eb["id"] not in enc_a_revoked_ids

    # 6) 无会话上下文但带 scope=session（如新建未落库聊天选择器）：严格隐藏全部草稿，绝不回退全量
    no_ctx_nodes = _fetch_tree(None, qs="scope=session")
    no_ctx_ids = {n["id"] for n in no_ctx_nodes}
    assert "formal_doc" in no_ctx_ids
    assert tmp_node["id"] not in no_ctx_ids
    assert doc_pa["id"] not in no_ctx_ids and doc_pb["id"] not in no_ctx_ids
    assert doc_ea["id"] not in no_ctx_ids and doc_eb["id"] not in no_ctx_ids

    # 7) 若某会话名下既无自有草稿也无可访问其他草稿，整个纯 /tmp 对该会话隐藏
    env.store.items.pop(doc_pa["id"], None)
    env.store.items.pop(sf_pa["id"], None)
    env.store.items.pop(doc_pb["id"], None)
    env.store.items.pop(sf_pb["id"], None)
    empty_nodes = _fetch_tree(sess_empty)
    empty_ids = {n["id"] for n in empty_nodes}
    assert "formal_doc" in empty_ids
    assert tmp_node["id"] not in empty_ids
    assert sf_ea["id"] not in empty_ids and sf_eb["id"] not in empty_ids

    # 8) 用户自建的空普通 /tmp 目录（无 systemRole 且无 session-drafts-* 子目录）不得被误判为草稿根而隐藏或锁死
    plain_empty_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="root_u1")
    idx_plain_tmp = draft_area.classify_draft_tree([env.store.items["root_u1"], plain_empty_tmp])
    assert plain_empty_tmp["id"] not in idx_plain_tmp.tmp_root_ids
    filtered_plain_tmp = draft_area.filter_proxy_tree_for_session(
        [env.store.items["root_u1"], plain_empty_tmp],
        user_id=env.uid,
        current_conversation_id=sess_empty,
    )
    assert plain_empty_tmp["id"] in {n["id"] for n in filtered_plain_tmp}
    assert "_draftSection" not in (next(n for n in filtered_plain_tmp if n["id"] == plain_empty_tmp["id"]).get("meta") or {})


# ── 13. 真实 HTTP 路径端到端：fetch_url_rendered 超长网页自动落当前对话草稿区 ─────

def test_fetch_url_rendered_real_http_oversize_draft_e2e(draft_env):
    """不 mock fetch_pages_plain_text_parallel，使用本地临时 HTTP 服务走真实链路：
    _u_fetch_url_rendered / execute_tool / test_tool -> fetch_url_rendered_handler ->
    _fetch_url_rendered_plain -> fetch_pages_plain_text_parallel(use_browser=False) ->
    _fetch_page -> slim_html_to_plain_text_page -> apply_plain_text_delivery_policy ->
    resolve_parent_id_for_write -> _fetch_pages_write_flowdoc_for_page -> doc_create_from_md_handler ->
    _u_doc_read。
    """
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace
    from agent.tools.search_engine import tools as search_tools

    env = draft_env
    head_marker = "HEAD_ANCHOR_ALPHA_001"
    middle_marker = "MIDDLE_ANCHOR_UNIQUE_9472"
    tail_marker = "TAIL_ANCHOR_OMEGA_999"
    para_a = "这是一段用于测试超长网页自动转存对话草稿区的技术正文内容。" * 45
    para_b = f"核心中段锚点 {middle_marker} 应当在首尾折叠预览中被省略但完整保存在草稿 FlowDoc 中。"
    para_c = "后续扩展分析与附录数据段落用于拉长整篇文档以稳定触发超长阈值。" * 45
    long_html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>超长实测技术文档</title></head><body><main><article>"
        f"<h1>{head_marker} 超长实测技术文档</h1>"
        f"<p>{para_a}</p>"
        f"<p>{para_b}</p>"
        f"<p>{para_c}</p>"
        f"<p>全文结尾标记：{tail_marker}</p>"
        "</article></main></body></html>"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(long_html)))
            self.end_headers()
            self.wfile.write(long_html)

        def log_message(self, format, *args):  # noqa: A002
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_http = f"http://127.0.0.1:{port}"

    try:
        plain_cid = env.create_conv("sess_real_plain")
        enc_cid = env.create_conv("sess_real_enc", key=KEY_A)
        enc_other_cid = env.create_conv("sess_real_enc_other", key=KEY_B)
        fail_plain_cid = env.create_conv("sess_real_fail_plain")
        fail_enc_cid = env.create_conv("sess_real_fail_enc", key=KEY_A)

        before_formal = list(env.store.items["formal_folder"]["children"])

        # 1) 明文对话：省略 oversize_policy 与 flowdoc_parent_id，且使用 url 简写
        url_plain = f"{base_http}/plain-article"
        res_plain = asyncio.run(
            env.server._u_fetch_url_rendered(
                {
                    "url": url_plain,
                    "use_browser": False,
                    "max_text_chars": 1500,
                    "head_keep_chars": 1000,
                    "tail_keep_chars": 1000,
                },
                env.ctx_for(plain_cid, "fetch_url_rendered"),
            )
        )
        assert res_plain["success"] is True
        assert res_plain["oversize_policy"] == "flowdoc"
        page_plain = res_plain["pages"][url_plain]
        assert page_plain["policy_applied"] == "flowdoc"
        assert page_plain["truncated"] is True
        assert head_marker in page_plain["text_plain"]
        assert tail_marker in page_plain["text_plain"]
        assert middle_marker not in page_plain["text_plain"]
        assert page_plain["flowdoc_in_draft_area"] is True
        plain_doc_id = page_plain["flowdoc_doc_id"]
        plain_doc = env.store.items[plain_doc_id]
        plain_draft_folder = env.store.items[plain_doc["parentId"]]
        assert plain_draft_folder["name"] == f"session-drafts-{plain_cid}"
        assert page_plain["flowdoc_parent_id"] == plain_draft_folder["id"]
        assert env.store.items[plain_draft_folder["parentId"]]["name"] == "tmp"
        assert plain_doc_id not in env.store.items["root_u1"]["children"]
        assert env.store.items["formal_folder"]["children"] == before_formal
        # 本对话用 doc_read 可继续读到被折叠的完整原始正文
        rd_plain = asyncio.run(
            env.server._u_doc_read({"doc_id": plain_doc_id}, env.ctx_for(plain_cid, "doc_read"))
        )
        assert rd_plain["success"] is True
        assert head_marker in rd_plain["markdown"]
        assert middle_marker in rd_plain["markdown"]
        assert tail_marker in rd_plain["markdown"]

        # 2) 加密对话：省略 flowdoc_parent_id -> 自动落入该加密对话临时草稿区，本会话可读，未授权其他加密会话被拒
        url_enc = f"{base_http}/enc-article"
        res_enc = asyncio.run(
            env.server._u_fetch_url_rendered(
                {
                    "items": [{"url": url_enc}],
                    "use_browser": False,
                    "max_text_chars": 1500,
                    "head_keep_chars": 1000,
                    "tail_keep_chars": 1000,
                },
                env.ctx_for(enc_cid, "fetch_url_rendered"),
            )
        )
        assert res_enc["success"] is True
        page_enc = res_enc["pages"][url_enc]
        assert page_enc["flowdoc_in_draft_area"] is True
        enc_doc_id = page_enc["flowdoc_doc_id"]
        enc_draft_folder = env.store.items[env.store.items[enc_doc_id]["parentId"]]
        assert enc_draft_folder["name"] == f"session-drafts-{enc_cid}"
        assert enc_doc_id not in env.store.items["root_u1"]["children"]
        rd_enc_self = asyncio.run(
            env.server._u_doc_read({"doc_id": enc_doc_id}, env.ctx_for(enc_cid, "doc_read"))
        )
        assert rd_enc_self["success"] is True and middle_marker in rd_enc_self["markdown"]
        # 目录树隔离：未授权其他加密会话在 doc_get_tree 中看不到该草稿；但按 doc_id 直读同用户文档按账户权限放行
        tree_other = asyncio.run(
            env.server._u_doc_get_tree({}, env.ctx_for(enc_other_cid, "doc_get_tree"))
        )
        assert tree_other["success"] is True and enc_doc_id not in tree_other["tree"]
        rd_enc_other = asyncio.run(
            env.server._u_doc_read({"doc_id": enc_doc_id}, env.ctx_for(enc_other_cid, "doc_read"))
        )
        assert rd_enc_other["success"] is True and middle_marker in rd_enc_other["markdown"]

        # 3) 明确指定正式目录 -> 尊重目的地，不落草稿区，仍可读全文
        url_formal = f"{base_http}/formal-article"
        res_formal = asyncio.run(
            env.server._u_fetch_url_rendered(
                {
                    "items": [{"url": url_formal}],
                    "use_browser": False,
                    "max_text_chars": 1500,
                    "head_keep_chars": 1000,
                    "tail_keep_chars": 1000,
                    "flowdoc_parent_id": "formal_folder",
                },
                env.ctx_for(plain_cid, "fetch_url_rendered"),
            )
        )
        page_formal = res_formal["pages"][url_formal]
        assert page_formal["flowdoc_in_draft_area"] is False
        assert page_formal["flowdoc_parent_id"] == "formal_folder"
        formal_doc_id = page_formal["flowdoc_doc_id"]
        assert env.store.items[formal_doc_id]["parentId"] == "formal_folder"
        rd_formal = asyncio.run(
            env.server._u_doc_read({"doc_id": formal_doc_id}, env.ctx_for(plain_cid, "doc_read"))
        )
        assert rd_formal["success"] is True and middle_marker in rd_formal["markdown"]

        # 4) 指向 /tmp 系统根 -> 拒绝且不回退 root_u1
        root_children_snap = list(env.store.items["root_u1"]["children"])
        tmp_id = plain_draft_folder["parentId"]
        for bad_target in ("/tmp", tmp_id):
            url_bad = f"{base_http}/bad-target-{bad_target.strip('/')}"
            res_bad = asyncio.run(
                env.server._u_fetch_url_rendered(
                    {
                        "items": [{"url": url_bad}],
                        "use_browser": False,
                        "max_text_chars": 1500,
                        "head_keep_chars": 1000,
                        "tail_keep_chars": 1000,
                        "flowdoc_parent_id": bad_target,
                    },
                    env.ctx_for(plain_cid, "fetch_url_rendered"),
                )
            )
            page_bad = res_bad["pages"][url_bad]
            assert "flowdoc_doc_id" not in page_bad
            assert page_bad.get("flowdoc_error")
            assert head_marker in page_bad["text_plain"]
        assert env.store.items["root_u1"]["children"] == root_children_snap

        # 5) 草稿箱创建失败（明文与加密均验证）-> fail-closed，保留首尾预览，绝不回退 root_u1
        env.store.fail_create_folder = True
        try:
            for fail_cid in (fail_plain_cid, fail_enc_cid):
                url_fail = f"{base_http}/fail-{fail_cid}"
                res_fail = asyncio.run(
                    env.server._u_fetch_url_rendered(
                        {
                            "items": [{"url": url_fail}],
                            "use_browser": False,
                            "max_text_chars": 1500,
                            "head_keep_chars": 1000,
                            "tail_keep_chars": 1000,
                        },
                        env.ctx_for(fail_cid, "fetch_url_rendered"),
                    )
                )
                page_fail = res_fail["pages"][url_fail]
                assert "flowdoc_doc_id" not in page_fail
                assert page_fail.get("flowdoc_error")
                assert head_marker in page_fail["text_plain"]
        finally:
            env.store.fail_create_folder = False
        assert env.store.items["root_u1"]["children"] == root_children_snap

        # 6) 纵深防御：直接以空 parent_id 调 _fetch_pages_write_flowdoc_for_page -> 拒绝且绝不建文档到用户根
        items_count_before = len(env.store.items)
        direct_page: Dict[str, Any] = {
            "url": f"{base_http}/direct-empty",
            "title": "empty-parent-guard",
            "pending_flowdoc": True,
            "text_full": "body" * 500,
        }
        asyncio.run(
            search_tools._fetch_pages_write_flowdoc_for_page(
                direct_page,
                result_key=direct_page["url"],
                parent_id="",
                base_url="http://flowdoc.test",
                auth_header="Bearer tok",
            )
        )
        assert "flowdoc_doc_id" not in direct_page
        assert direct_page.get("flowdoc_error")
        assert len(env.store.items) == items_count_before

        # 7) /api/tools/test 空 conversation_id 未指定目录 -> 真实 HTTP 路径同样 fail-closed，绝不回退 root_u1
        url_tt = f"{base_http}/tool-test-oversize"
        res_tt = asyncio.run(
            env.server.test_tool(
                {
                    "domain_path": "/tools/web_search",
                    "tool_name": "fetch_url_rendered",
                    "arguments": {
                        "items": [{"url": url_tt}],
                        "use_browser": False,
                        "max_text_chars": 1500,
                        "head_keep_chars": 1000,
                        "tail_keep_chars": 1000,
                    },
                },
                _make_http_request(method="POST", path="/api/tools/test"),
                user_id=env.uid,
            )
        )
        page_tt = res_tt["pages"][url_tt]
        assert "flowdoc_doc_id" not in page_tt
        assert page_tt.get("flowdoc_error")
        assert env.store.items["root_u1"]["children"] == root_children_snap

        # 8) 旧工具名别名 fetch_pages_plain_text 经真实 execute_tool -> 同样落入当前对话草稿区且可读全文
        url_alias = f"{base_http}/legacy-alias"
        alias_call = SimpleNamespace(
            id="tc_alias_1",
            function=SimpleNamespace(
                name="fetch_pages_plain_text",
                arguments=json.dumps(
                    {
                        "items": [{"url": url_alias}],
                        "use_browser": False,
                        "max_text_chars": 1500,
                        "head_keep_chars": 1000,
                        "tail_keep_chars": 1000,
                    }
                ),
            ),
        )
        res_alias = asyncio.run(
            env.server.execute_tool(
                alias_call,
                tool_domains=["/tools/web_search"],
                user_id=env.uid,
                conversation_id=plain_cid,
                flops_authorization="Bearer tok",
            )
        )
        page_alias = res_alias["pages"][url_alias]
        assert page_alias["flowdoc_in_draft_area"] is True
        alias_doc_id = page_alias["flowdoc_doc_id"]
        assert env.store.items[alias_doc_id]["parentId"] == plain_draft_folder["id"]
        rd_alias = asyncio.run(
            env.server._u_doc_read({"doc_id": alias_doc_id}, env.ctx_for(plain_cid, "doc_read"))
        )
        assert rd_alias["success"] is True and middle_marker in rd_alias["markdown"]
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── 14. 正式交付文档落位策略、草稿区边界与 ask_user_question 选项/自定义路径端到端 ──

def test_deliverable_formal_placement_vs_draft_boundary_and_ask_user_custom_path(draft_env):
    """验证真实注册的提示词/工具定义 + 端到端行为：
    1) 真实注册的 /tools/flowdoc system_prompt 与工具定义不再引导「未指定目录优先归入 @drafts」；
    2) 用户交付文档落正式目录（推断目录 / 根目录）且不误建草稿箱；
    3) 明确 @drafts 写入与 doc_move 转正正式目录仍正常工作；
    4) 含糊目的地走真实 ask_user_question（提供真实目录选项）→ /ask/answer + resolve_pending_interaction
       同时验证「点选已有目录」与「其他（可自定义）输入新路径」两条完整闭环。
    """
    from types import SimpleNamespace
    from flops_agent.engine.interaction import InteractionRequest
    from flops_agent.tools import DEFAULT_REGISTRY, PACKAGE_SYSTEM_PROMPTS
    from agent.conversation_system.flops_runner import record_ask_user_question
    from agent.conversation_system.interrupt_helpers import resolve_pending_interaction
    from agent.tools.sensitive.review import (
        _get_ask_user_question_key,
        _get_sensitive_review_key,
    )

    env = draft_env

    # 1) 真实注册表：核查实际发给模型的包提示词与工具 schema，确保误导文案已彻底消除
    flowdoc_prompt = PACKAGE_SYSTEM_PROMPTS.get("/tools/flowdoc", "")
    assert "未指定存放目录时优先归入" not in flowdoc_prompt
    assert "正式目录" in flowdoc_prompt and "ask_user_question" in flowdoc_prompt and "其他（可自定义）" in flowdoc_prompt
    for pkg_path, pkg_prompt in PACKAGE_SYSTEM_PROMPTS.items():
        assert "未指定存放目录时优先归入" not in (pkg_prompt or ""), f"misleading copy remains in {pkg_path}"

    def _registered_tool(name: str) -> Dict[str, Any]:
        for domain in (
            "/tools",
            "/tools/flowdoc",
            "/tools/flowdoc/transcription",
            "/tools/flowdoc/paper",
            "/tools/flowdoc/base",
            "/tools/web_search",
        ):
            for t in DEFAULT_REGISTRY.tools_for_domain(domain):
                fn = t.get("function") or {}
                if fn.get("name") == name:
                    return fn
        raise AssertionError(f"tool {name} not registered")

    assert "Flops草稿区" in flowdoc_prompt and "对话草稿箱" not in flowdoc_prompt
    assert '空字符串 `""`' in flowdoc_prompt

    fn_create = _registered_tool("doc_create_from_md")
    fn_draft = _registered_tool("doc_get_draft_area")
    fn_ask = _registered_tool("ask_user_question")
    fn_fetch = _registered_tool("fetch_url_rendered")
    fn_tr = _registered_tool("doc_transcription_create")
    fn_pdf = _registered_tool("doc_paper_import_from_pdf_url")
    fn_arxiv = _registered_tool("doc_paper_import_from_arxiv")
    fn_base = _registered_tool("flowbase_base_create")
    create_pid_desc = fn_create["parameters"]["properties"]["parent_id"]["description"]
    assert "正式目录" in create_pid_desc and "Flops草稿区" in create_pid_desc and '空字符串 `""`' in create_pid_desc
    assert "不要默认写入 `@drafts`" in fn_draft["description"] and "Flops草稿区" in fn_draft["description"]
    assert "其他（可自定义）" in fn_ask["description"]
    assert "@drafts" in fn_fetch["description"] and "Flops草稿区" in fn_fetch["description"]
    for fn_sub in (fn_tr, fn_pdf, fn_arxiv, fn_base):
        pdesc = fn_sub["parameters"]["properties"]["parent_id"]["description"]
        assert "正式目录" in pdesc and "Flops草稿区" in pdesc and "@drafts" in pdesc

    # 准备真实正式目录树
    cid = env.create_conv("sess_deliverable_policy")
    proj_a = env.store.add_node(name="工作-项目A", item_type="folder", parent_id="root_u1")
    kb_notes = env.store.add_node(name="知识库-技术笔记", item_type="folder", parent_id="root_u1")

    tree_res = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(cid, "doc_get_tree")))
    assert tree_res["success"] is True
    assert proj_a["id"] in tree_res["tree"] and kb_notes["id"] in tree_res["tree"]

    # 2) 用户交付文档：明确指定目录 & 根目录均落正式目录，且不会空建对话草稿箱
    r_formal = asyncio.run(
        env.server._u_doc_create_from_md(
            {
                "parent_id": proj_a["id"],
                "title": "项目A架构方案",
                "initial_content_from_md": "# 项目A架构方案\n\n正式交付正文",
            },
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert r_formal["success"] is True
    assert env.store.items[r_formal["doc_id"]]["parentId"] == proj_a["id"]

    r_root = asyncio.run(
        env.server._u_doc_create_from_md(
            {
                "parent_id": "",
                "title": "个人周报",
                "initial_content_from_md": "# 个人周报\n\n放在正式根目录",
            },
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert r_root["success"] is True
    assert env.store.items[r_root["doc_id"]]["parentId"] == "root_u1"

    r_root_id = asyncio.run(
        env.server._u_doc_create_from_md(
            {
                "parent_id": "root_u1",
                "title": "根目录显式ID文档",
                "initial_content_from_md": "# 根目录显式ID文档\n\n显式根ID落正式根目录",
            },
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert r_root_id["success"] is True
    assert env.store.items[r_root_id["doc_id"]]["parentId"] == "root_u1"

    # 确认以上正式交付操作未触发创建草稿箱
    r_da_before = asyncio.run(
        env.server._u_doc_get_draft_area({"create": False}, env.ctx_for(cid, "doc_get_draft_area"))
    )
    assert r_da_before["success"] is True and r_da_before["exists"] is False

    # 3) 明确要求写入 @drafts 与 doc_move 转正正式目录不受影响
    r_draft = asyncio.run(
        env.server._u_doc_create_from_md(
            {
                "parent_id": "@drafts",
                "title": "中间临时草稿",
                "initial_content_from_md": "TEMP_INTERMEDIATE_BODY",
            },
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert r_draft["success"] is True
    draft_doc_id = r_draft["doc_id"]
    assert env.store.items[env.store.items[draft_doc_id]["parentId"]]["name"] == f"session-drafts-{cid}"

    r_promote = asyncio.run(
        env.server._u_doc_move(
            {"item_id": draft_doc_id, "parent_id": kb_notes["id"]},
            env.ctx_for(cid, "doc_move"),
        )
    )
    assert r_promote["success"] is True
    assert env.store.items[draft_doc_id]["parentId"] == kb_notes["id"]
    r_read_promoted = asyncio.run(
        env.server._u_doc_read({"doc_id": draft_doc_id}, env.ctx_for(cid, "doc_read"))
    )
    assert r_read_promoted["success"] is True and "TEMP_INTERMEDIATE_BODY" in r_read_promoted["markdown"]

    # 4) 含糊目的地：真实 execute_tool(ask_user_question) 给出从 doc_get_tree 查到的真实目录选项
    ask_questions = [
        {
            "header": "保存位置",
            "question": "这篇文档希望保存在哪个正式目录？（也可在下方「其他」自填路径或新目录名）",
            "multiSelect": False,
            "options": [
                {"label": "工作-项目A", "description": f"已有目录 ({proj_a['id']})"},
                {"label": "知识库-技术笔记", "description": f"已有目录 ({kb_notes['id']})"},
                {"label": "文档根目录", "description": "直接放在 FlowDoc 正式根目录"},
            ],
        }
    ]
    ask_call = SimpleNamespace(
        id="tc_ask_place_1",
        function=SimpleNamespace(
            name="ask_user_question",
            arguments=json.dumps({"questions": ask_questions}, ensure_ascii=False),
        ),
    )
    ask_req = asyncio.run(
        env.server.execute_tool(
            ask_call,
            tool_domains=["/tools", "/tools/flowdoc"],
            user_id=env.uid,
            conversation_id=cid,
            flops_authorization="Bearer tok",
        )
    )
    assert isinstance(ask_req, InteractionRequest)
    assert ask_req.kind == "ask_user_question"
    norm_qs = ask_req.payload["questions"]
    assert [o["label"] for o in norm_qs[0]["options"]] == ["工作-项目A", "知识库-技术笔记", "文档根目录"]

    # 4a) 用户点选真实候选目录 -> 经真实 /ask/answer + resolve_pending_interaction 返回选择 -> 落对应正式目录
    fake_runner = SimpleNamespace(user_id=env.uid, conversation_id=cid, chat_run_id="run_ask_preset", aq_created_at=None)
    record_ask_user_question(fake_runner, norm_qs, tool_index=0, ttl_seconds=600)
    ans_preset = [{"header": "保存位置", "question": norm_qs[0]["question"], "answer": "工作-项目A"}]
    sub_preset = asyncio.run(
        env.server.submit_ask_user_question_answer(cid, {"answers": ans_preset}, user_id=env.uid, x_flops_device_id=None)
    )
    assert sub_preset.get("ok") is True or sub_preset.get("status") in ("answered", "ok")
    resumed_preset = asyncio.run(
        resolve_pending_interaction(
            {"kind": "ask_user_question", "tool_call_id": "tc_ask_place_1", "questions": norm_qs},
            None,
            user_id=env.uid,
            conversation_id=cid,
            redis_client=env.r,
            execute_tool_fn=env.server.execute_tool,
            tool_domains=["/tools", "/tools/flowdoc"],
            client_ip="127.0.0.1",
            request_id="req_preset",
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
        )
    )
    assert resumed_preset is not None and resumed_preset["success"] is True
    assert resumed_preset["answers"][0]["answer"] == "工作-项目A"

    # 4b) 用户在「其他（可自定义）」填写不在预设中的新路径 "产品规划/Q4复盘" -> 后端无校验阻断原样回传 -> 建正式目录并落位
    record_ask_user_question(fake_runner, norm_qs, tool_index=0, ttl_seconds=600)
    ans_custom = [{"header": "保存位置", "question": norm_qs[0]["question"], "answer": "产品规划/Q4复盘"}]
    sub_custom = asyncio.run(
        env.server.submit_ask_user_question_answer(cid, {"answers": ans_custom}, user_id=env.uid, x_flops_device_id=None)
    )
    assert sub_custom.get("ok") is True or sub_custom.get("status") in ("answered", "ok")
    resumed_custom = asyncio.run(
        resolve_pending_interaction(
            {"kind": "ask_user_question", "tool_call_id": "tc_ask_place_2", "questions": norm_qs},
            None,
            user_id=env.uid,
            conversation_id=cid,
            redis_client=env.r,
            execute_tool_fn=env.server.execute_tool,
            tool_domains=["/tools", "/tools/flowdoc"],
            client_ip="127.0.0.1",
            request_id="req_custom",
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
        )
    )
    assert resumed_custom is not None and resumed_custom["success"] is True
    assert resumed_custom["answers"][0]["answer"] == "产品规划/Q4复盘"

    # 按用户自定义路径创建正式文件夹并落位文档
    f_l1 = asyncio.run(
        env.server._u_doc_create_folder({"name": "产品规划", "parent_id": ""}, env.ctx_for(cid, "doc_create_folder"))
    )
    f_l2 = asyncio.run(
        env.server._u_doc_create_folder(
            {"name": "Q4复盘", "parent_id": f_l1["folder_id"]}, env.ctx_for(cid, "doc_create_folder")
        )
    )
    doc_custom = asyncio.run(
        env.server._u_doc_create_from_md(
            {
                "parent_id": f_l2["folder_id"],
                "title": "Q4复盘总结",
                "initial_content_from_md": "# Q4复盘总结\n\n用户自填正式路径落地",
            },
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert doc_custom["success"] is True
    assert env.store.items[doc_custom["doc_id"]]["parentId"] == f_l2["folder_id"]
    assert env.store.items[f_l1["folder_id"]]["parentId"] == "root_u1"
    rd_custom = asyncio.run(
        env.server._u_doc_read({"doc_id": doc_custom["doc_id"]}, env.ctx_for(cid, "doc_read"))
    )
    assert rd_custom["success"] is True and "用户自填正式路径落地" in rd_custom["markdown"]


# ── 15. 独立草稿区可见授权完整生命周期 + 按文档 ID 直接操作不受树可见性阻断 ─────

def test_independent_draft_visibility_lifecycle_and_direct_doc_id_ops(draft_env, monkeypatch):
    """端到端真实调用链验证：
    1) 批准对话访问（POST /access/decision）与 conversation_full 引用自动顺带追加草稿可见授权；
    2) 手动移除草稿可见授权（DELETE /draft-visibility/{target}）仅影响聊天侧栏与 Agent doc_get_tree，
       绝不撤销对话内容访问授权（authorized_conversations / read_ref 仍可正常解密读对话）；
    3) 重复授权幂等、撤销幂等、再次授予恢复可见、删除目标对话立即消失、已有历史授权平滑迁移且可撤销；
    4) doc_read / doc_write_as_md / doc_edit_as_md / doc_update_meta / doc_move / doc_delete 按文档 ID
       操作当前用户有权访问的 FlowDoc 文档时，无论草稿可见授权如何均正常执行（仍保护系统容器与跨用户鉴权）。
    """
    from flops_agent.crypto import encrypt_with_transport_pub
    from infra.transport_key import TRANSPORT_KEY

    env = draft_env
    sess_a = env.create_conv("sess_vis_a", key=KEY_A)
    sess_b = env.create_conv("sess_vis_b", key=KEY_B)
    sess_legacy = env.create_conv("sess_vis_legacy", key=KEY_CHILD)
    sess_plain = env.create_conv("sess_vis_plain")
    sess_foreign = env.create_conv("sess_vis_foreign", owner="other_user_vis_999")
    env.save_msg(sess_b, "m_b_body", 0, key=KEY_B, content="B 的加密正文秘密")

    # 准备 B、legacy、plain 各自的草稿文档
    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root"},
    )
    sf_b = env.store.add_node(
        name=f"session-drafts-{sess_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_b},
    )
    doc_b = env.store.add_node(name="B草稿文档", item_type="document", parent_id=sf_b["id"], markdown="INITIAL_B_BODY")
    doc_b_del = env.store.add_node(name="B待删文档", item_type="document", parent_id=sf_b["id"], markdown="DEL_ME")
    doc_b_mv = env.store.add_node(name="B待移文档", item_type="document", parent_id=sf_b["id"], markdown="MOVE_ME")

    sf_leg = env.store.add_node(
        name=f"session-drafts-{sess_legacy}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_legacy},
    )
    doc_leg = env.store.add_node(name="历史授权草稿", item_type="document", parent_id=sf_leg["id"], markdown="LEG_BODY")

    sf_plain = env.store.add_node(
        name=f"session-drafts-{sess_plain}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain},
    )
    doc_plain = env.store.add_node(name="明文他对话草稿", item_type="document", parent_id=sf_plain["id"], markdown="PLAIN_BODY")

    class FakeResp:
        def __init__(self, status_code: int, payload: Any) -> None:
            self.status_code = status_code
            self._payload = payload
            self.content = json.dumps(payload).encode("utf-8")
            self.headers = {"content-type": "application/json"}

        def json(self) -> Any:
            return self._payload

    class FakeTreeHttp:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def request(self, method: str, url: str, **_kw):
            return FakeResp(200, {"ok": True, "tree": env.store.flat_tree()})

    monkeypatch.setattr(httpx, "AsyncClient", FakeTreeHttp)
    monkeypatch.setattr(env.server, "SUSPEND_RESUME_USER_INPUT", False)

    wire_a = base64.b64encode(encrypt_with_transport_pub(TRANSPORT_KEY, KEY_A)).decode("ascii")
    wire_b = base64.b64encode(encrypt_with_transport_pub(TRANSPORT_KEY, KEY_B)).decode("ascii")

    def _chat_sidebar_ids(cid: str, wire: Optional[str] = None) -> Set[str]:
        hdrs: List[tuple[bytes, bytes]] = [(b"authorization", b"Bearer test-token")]
        if wire:
            hdrs.append((b"x-flops-k-conv-wire", wire.encode("ascii")))
        resp = asyncio.run(
            flowdoc_api.flowdoc_tree_api_proxy(
                "tree",
                _make_http_request(method="GET", path="/api/flowdoc/tx/tree", headers=hdrs),
                user_id=env.uid,
                conversation_id=cid,
            )
        )
        assert resp.status_code == 200
        return {n["id"] for n in json.loads(bytes(resp.body).decode())["tree"]}

    # ── 1) 默认状态：A 的聊天侧栏和 Agent 目录树均不可见 B 与 plain ────────────
    assert doc_b["id"] not in _chat_sidebar_ids(sess_a, wire_a)
    assert doc_plain["id"] not in _chat_sidebar_ids(sess_a, wire_a)
    tree_init = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_a, "doc_get_tree")))
    assert "B草稿文档" not in tree_init["tree"] and "明文他对话草稿" not in tree_init["tree"]

    # ── 2) 即使未授草稿可见授权，按 doc_id 的直接读写/编辑/改名/移动/删除全部正常可用 ──
    rd = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))
    assert rd["success"] is True and "INITIAL_B_BODY" in rd["markdown"]

    ed = asyncio.run(
        env.server._u_doc_edit_as_md(
            {"doc_id": doc_b["id"], "old_string": "INITIAL_B_BODY", "new_string": "EDITED_B_BODY"},
            env.ctx_for(sess_a, "doc_edit_as_md"),
        )
    )
    assert ed["success"] is True and "EDITED_B_BODY" in env.store.markdowns[doc_b["id"]]

    rd2 = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))
    assert rd2["success"] is True
    wr = asyncio.run(
        env.server._u_doc_write_as_md(
            {"doc_id": doc_b["id"], "markdown": "REWRITTEN_B_BODY"},
            env.ctx_for(sess_a, "doc_write_as_md"),
        )
    )
    assert wr["success"] is True and env.store.markdowns[doc_b["id"]] == "REWRITTEN_B_BODY"

    um = asyncio.run(
        env.server._u_doc_update_meta(
            {"item_id": doc_b["id"], "title": "B草稿已重命名"},
            env.ctx_for(sess_a, "doc_update_meta"),
        )
    )
    assert um["success"] is True and env.store.items[doc_b["id"]]["name"] == "B草稿已重命名"

    mv = asyncio.run(
        env.server._u_doc_move(
            {"item_id": doc_b_mv["id"], "parent_id": "formal_folder"},
            env.ctx_for(sess_a, "doc_move"),
        )
    )
    assert mv["success"] is True and env.store.items[doc_b_mv["id"]]["parentId"] == "formal_folder"

    dl = asyncio.run(
        env.server._u_doc_delete(
            {"item_ids": [doc_b_del["id"]]},
            env.ctx_for(sess_a, "doc_delete"),
        )
    )
    assert dl["success"] is True and doc_b_del["id"] not in env.store.items

    # 但系统目录本身（/tmp 与 session-drafts-*）仍不可删/改名/移位
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [sf_b["id"]]}, env.ctx_for(sess_a, "doc_delete")))["success"] is False
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [tmp_node["id"]]}, env.ctx_for(sess_a, "doc_delete")))["success"] is False

    # ── 3) 通过真实 POST /api/conversations/{A}/access/decision 批准对话访问 -> 顺带追加草稿可见授权 ──
    req_id = "acc_req_vis_001"
    env.r.set(
        env.server._conv_access_req_key(env.uid, req_id),
        json.dumps({
            "request_id": req_id,
            "requester_conversation_id": sess_a,
            "target_conversation_id": sess_b,
            "status": "pending",
            "need_conv_key": True,
        }),
    )
    dec_res = asyncio.run(
        env.server.submit_conversation_access_decision(
            sess_a,
            {
                "request_id": req_id,
                "decision": "approve",
                "target_k_conv_wire": wire_b,
                "requester_k_conv_wire": wire_a,
            },
            user_id=env.uid,
        )
    )
    assert dec_res["ok"] is True and dec_res["status"] == "approved"

    # 批准后：草稿可见列表、聊天侧栏、Agent 目录树全部立即可见 B
    list_after_grant = asyncio.run(
        env.server.list_conversation_draft_visibility(
            sess_a,
            _make_http_request(path=f"/api/conversations/{sess_a}/draft-visibility"),
            user_id=env.uid,
        )
    )
    assert [g["conversation_id"] for g in list_after_grant["grants"]] == [sess_b]
    # 无 wire 时不泄露加密标题
    assert list_after_grant["grants"][0]["title"] is None
    assert doc_b["id"] in _chat_sidebar_ids(sess_a, wire_a)
    tree_granted = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_a, "doc_get_tree")))
    assert "B草稿已重命名" in tree_granted["tree"]

    # ── 4) 重复授权幂等 ──────────────────────────────────────────────────────
    dup_res = asyncio.run(
        env.server.grant_conversation_draft_visibility(
            sess_a, {"target_conversation_id": sess_b}, user_id=env.uid
        )
    )
    assert dup_res["ok"] is True
    list_dup = asyncio.run(
        env.server.list_conversation_draft_visibility(
            sess_a,
            _make_http_request(path=f"/api/conversations/{sess_a}/draft-visibility"),
            user_id=env.uid,
        )
    )
    assert [g["conversation_id"] for g in list_dup["grants"]] == [sess_b]

    # ── 5) 手动移除草稿区可见授权：侧栏与目录树立即不可见，但对话内容访问授权 100% 保留！ ──
    del_vis = asyncio.run(
        env.server.delete_conversation_draft_visibility(sess_a, sess_b, user_id=env.uid)
    )
    assert del_vis["ok"] is True and del_vis["revoked"] is True and del_vis["conversation_access_retained"] is True
    assert doc_b["id"] not in _chat_sidebar_ids(sess_a, wire_a)
    tree_revoked = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_a, "doc_get_tree")))
    assert "B草稿已重命名" not in tree_revoked["tree"]

    # 关键：对话内容访问授权完全不受影响，仍可解密读取 B 的加密对话正文！
    tok_a = set_active_kconv(KEY_A)
    try:
        assert env.server._read_authorized_conversation_kconv(env.uid, sess_a, sess_b, "read") == KEY_B
        ref_res = refs.resolve_ref(env.r, env.uid, sess_a, KEY_A, _ref_pointer(sess_b))
        assert ref_res["success"] is True
        assert any("B 的加密正文秘密" in str(m.get("content") or "") for m in ref_res["messages"])
    finally:
        clear_active_kconv(tok_a)

    # 移除草稿可见授权后，按 doc_id 读写 B 的文档依然正常可用
    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is True

    # ── 6) 再次授予恢复可见（manual POST 与 conversation_full 引用两种路径） ──
    regrant = asyncio.run(
        env.server.grant_conversation_draft_visibility(
            sess_a, {"target_conversation_id": sess_b}, user_id=env.uid
        )
    )
    assert regrant["ok"] is True
    assert doc_b["id"] in _chat_sidebar_ids(sess_a, wire_a)

    # 明文 conversation_full 引用也自动顺带追加草稿可见授权
    refs.prepare_refs(
        env.r,
        env.uid,
        sess_a,
        KEY_A,
        _extract_flops_refs_from_request_body({"flops_refs": [{"kind": "conversation_full", "source": {"conversation_id": sess_plain, "encrypted": False}}]}),
        [],
        lambda b: b,
    )
    assert doc_plain["id"] in _chat_sidebar_ids(sess_a, wire_a)

    # ── 7) 历史授权兼容迁移：无 draft_visibility_grants 字段的老授权自动可见，手动移除后不再回弹 ──
    conversations.update_conversation_grants(
        sess_a,
        env.uid,
        lambda m: {
            "authorized_conversation_scopes": {
                **dict(m.get("authorized_conversation_scopes") or {}),
                sess_legacy: ["read", "send"],
            },
            "authorized_conversation_granularity": {
                **dict(m.get("authorized_conversation_granularity") or {}),
                sess_legacy: "full",
            },
        },
    )
    assert doc_leg["id"] in _chat_sidebar_ids(sess_a, wire_a)
    list_with_leg = asyncio.run(
        env.server.list_conversation_draft_visibility(
            sess_a,
            _make_http_request(path=f"/api/conversations/{sess_a}/draft-visibility"),
            user_id=env.uid,
        )
    )
    leg_entry = next(g for g in list_with_leg["grants"] if g["conversation_id"] == sess_legacy)
    assert leg_entry["source"] == "migrated"

    asyncio.run(env.server.delete_conversation_draft_visibility(sess_a, sess_legacy, user_id=env.uid))
    assert doc_leg["id"] not in _chat_sidebar_ids(sess_a, wire_a)

    # ── 8) 删除目标对话 -> 立即从可见授权列表与目录树消失 ────────────────────
    asyncio.run(
        env.server.delete_conversation(
            sess_plain,
            _make_http_request(method="DELETE", path=f"/api/conversations/{sess_plain}"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert doc_plain["id"] not in _chat_sidebar_ids(sess_a, wire_a)
    list_after_del = asyncio.run(
        env.server.list_conversation_draft_visibility(
            sess_a,
            _make_http_request(path=f"/api/conversations/{sess_a}/draft-visibility"),
            user_id=env.uid,
        )
    )
    assert sess_plain not in [g["conversation_id"] for g in list_after_del["grants"]]

    # ── 9) 跨用户保护：他用户不得读/增/删本用户草稿可见授权，本用户也不得授予他用户对话 ──
    with pytest.raises(HTTPException) as exc_other_get:
        asyncio.run(
            env.server.list_conversation_draft_visibility(
                sess_a,
                _make_http_request(path=f"/api/conversations/{sess_a}/draft-visibility"),
                user_id="other_user_vis_999",
            )
        )
    assert exc_other_get.value.status_code == 404

    with pytest.raises(HTTPException) as exc_cross_grant:
        asyncio.run(
            env.server.grant_conversation_draft_visibility(
                sess_a, {"target_conversation_id": sess_foreign}, user_id=env.uid
            )
        )
    assert exc_cross_grant.value.status_code == 404

    with pytest.raises(HTTPException) as exc_other_del:
        asyncio.run(
            env.server.delete_conversation_draft_visibility(sess_a, sess_b, user_id="other_user_vis_999")
        )
    assert exc_other_del.value.status_code == 404


# ── 16. 真实 fork_conversation 回归：绝不复活父对话手动移除的草稿可见授权 ─────────

def test_fork_preserves_revoked_and_independent_draft_visibility(draft_env, monkeypatch):
    """真实 fork_conversation 端到端回归：
    1) 加密父对话 A 持有对 B（conversation_full）、C（conversation_full，保持有效）、
       D（独立手动授予草稿可见）与 M（conversation_message 单条引用）的授权；
       手动移除 B 的草稿可见授权后执行真实 fork_conversation → 子对话 A_fork：
       - B 绝不复活（GET /draft-visibility、聊天侧栏 flowdoc_tree_api_proxy、Agent doc_get_tree 均不可见 B），
         且不会因 A_fork 继承 authorized_conversation_granularity[B]=="full" 触发历史迁移复活；
       - A_fork 对 B 的对话内容访问授权完整保留（resolve_ref 仍可解密读取 B 的正文）；
       - C 与 D 的有效草稿可见授权在 A_fork 正常保留，单条引用 M 仍不授予草稿可见；
       - 在 A_fork 上再次授予 B 仅影响 A_fork，父对话 A 仍保持撤销态；
       - 再次 fork A_fork（多代 fork）同样保留撤销态；
    2) 明文父对话 P 手动移除 Q 后保留独立授权 R，真实 fork_conversation → 子对话 P_fork：
       - Q 保持撤销态不复活，R 正常保留。
    """
    from agent.conversation_system.fork import fork_conversation
    from flops_agent.crypto import encrypt_with_transport_pub
    from infra.transport_key import TRANSPORT_KEY

    env = draft_env
    key_c = b"\x33" * 32
    key_m = b"\x44" * 32
    key_fork_1 = b"\x55" * 32
    key_fork_2 = b"\x66" * 32

    sess_a = env.create_conv("sess_fk_a", key=KEY_A)
    sess_b = env.create_conv("sess_fk_b", key=KEY_B)
    sess_c = env.create_conv("sess_fk_c", key=key_c)
    sess_d = env.create_conv("sess_fk_d")
    sess_m = env.create_conv("sess_fk_m", key=key_m)
    env.save_msg(sess_b, "m_fk_b0", 0, key=KEY_B, content="B 的加密正文机密")
    env.save_msg(sess_c, "m_fk_c0", 0, key=key_c, content="C 的加密正文内容")
    env.save_msg(sess_m, "m_fk_m0", 0, key=key_m, content="M 的单条消息内容")

    # 准备 B / C / D / M 各自的草稿文档
    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root"},
    )
    docs_by_sess: Dict[str, str] = {}
    for sid, dname in (
        (sess_b, "Fork_B草稿"),
        (sess_c, "Fork_C草稿"),
        (sess_d, "Fork_D独立草稿"),
        (sess_m, "Fork_M单条草稿"),
    ):
        sf = env.store.add_node(
            name=f"session-drafts-{sid}",
            item_type="folder",
            parent_id=tmp_node["id"],
            meta={"systemRole": "session_draft_area", "sessionId": sid},
        )
        doc = env.store.add_node(name=dname, item_type="document", parent_id=sf["id"], markdown=f"body-{sid}")
        docs_by_sess[sid] = doc["id"]

    # 父对话 A 持有 B(full)、C(full)、M(message) 的加密引用凭证，以及 D 的独立草稿可见授权
    grants.persist_grants(
        env.r,
        env.uid,
        sess_a,
        KEY_A,
        {sess_b: KEY_B, sess_c: key_c, sess_m: key_m},
        scope="read",
        granularity={sess_b: "full", sess_c: "full", sess_m: "message"},
    )
    grants.grant_draft_visibility(env.r, env.uid, sess_a, [sess_d])

    # 在父对话 A 写入携带 B(full)、C(full)、M(message) 的 flops_refs 消息（加密存储）
    ref_msg_meta = {
        "flops_refs": [
            {
                "kind": "conversation_full",
                "source": {"conversation_id": sess_b, "encrypted": True},
            },
            {
                "kind": "conversation_full",
                "source": {"conversation_id": sess_c, "encrypted": True},
            },
            {
                "kind": "conversation_message",
                "source": {"conversation_id": sess_m, "encrypted": True, "msg_id": "m_fk_m0", "message_role": "user"},
            },
        ]
    }
    env.save_msg(sess_a, "m_fk_a0", 0, key=KEY_A, content="引用 B/C/M 的问题", metadata=ref_msg_meta)
    env.save_msg(sess_a, "m_fk_a1", 1, key=KEY_A, role="assistant", content="已阅读引用")

    # 父对话 A 手动移除 B 的草稿可见授权（不撤销对话内容授权）
    del_b = asyncio.run(env.server.delete_conversation_draft_visibility(sess_a, sess_b, user_id=env.uid))
    assert del_b["ok"] is True and del_b["revoked"] is True

    class FakeResp:
        def __init__(self, status_code: int, payload: Any) -> None:
            self.status_code = status_code
            self._payload = payload
            self.content = json.dumps(payload).encode("utf-8")
            self.headers = {"content-type": "application/json"}

        def json(self) -> Any:
            return self._payload

    class FakeTreeHttp:
        def __init__(self, **_kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def request(self, method: str, url: str, **_kw):
            return FakeResp(200, {"ok": True, "tree": env.store.flat_tree()})

    monkeypatch.setattr(httpx, "AsyncClient", FakeTreeHttp)

    def _sidebar_ids(cid: str, key: Optional[bytes] = None) -> Set[str]:
        hdrs: List[tuple[bytes, bytes]] = [(b"authorization", b"Bearer test-token")]
        if key is not None:
            wire = base64.b64encode(encrypt_with_transport_pub(TRANSPORT_KEY, key)).decode("ascii")
            hdrs.append((b"x-flops-k-conv-wire", wire.encode("ascii")))
        resp = asyncio.run(
            flowdoc_api.flowdoc_tree_api_proxy(
                "tree",
                _make_http_request(method="GET", path="/api/flowdoc/tx/tree", headers=hdrs),
                user_id=env.uid,
                conversation_id=cid,
            )
        )
        assert resp.status_code == 200
        return {n["id"] for n in json.loads(bytes(resp.body).decode())["tree"]}

    # 执行真实加密 fork_conversation: A -> A_fork
    fk1 = fork_conversation(
        env.r,
        env.uid,
        sess_a,
        k_parent=KEY_A,
        k_child=key_fork_1,
        k_child_blob_b64="blob_fork_1",
        new_title_ciphertext=grants.encrypt_value("加密父对话（续）", key_fork_1),
        new_title_plain=None,
        wrapped_parent_kconv_b64=grants.encrypt_value(base64.b64encode(KEY_A).decode("ascii"), key_fork_1),
    )
    fork_cid = fk1["id"]

    # 1) B 绝不在 A_fork 上复活（即使 A_fork 继承了 authorized_conversation_granularity[B]=="full"）
    assert fk1["meta"].get("authorized_conversation_granularity", {}).get(sess_b) == "full"
    assert sess_b in (fk1["meta"].get("draft_visibility_revoked") or [])
    assert sess_b not in (fk1["meta"].get("draft_visibility_grants") or [])

    ok_b, reason_b = grants.is_draft_visibility_granted(
        env.r, env.uid, fork_cid, sess_b, current_key=key_fork_1
    )
    assert ok_b is False and reason_b == "draft_visibility_revoked"

    vis_fork = asyncio.run(
        env.server.list_conversation_draft_visibility(
            fork_cid,
            _make_http_request(path=f"/api/conversations/{fork_cid}/draft-visibility"),
            user_id=env.uid,
        )
    )
    vis_ids = [g["conversation_id"] for g in vis_fork["grants"]]
    assert sess_b not in vis_ids
    assert sess_m not in vis_ids
    assert sess_c in vis_ids
    assert sess_d in vis_ids

    # 聊天侧栏与 Agent doc_get_tree 均不泄露已撤销的 B 与单条引用 M，同时正常显示 C 与 D
    sb_fork = _sidebar_ids(fork_cid, key_fork_1)
    assert docs_by_sess[sess_b] not in sb_fork
    assert docs_by_sess[sess_m] not in sb_fork
    assert docs_by_sess[sess_c] in sb_fork
    assert docs_by_sess[sess_d] in sb_fork

    tok_fk = set_active_kconv(key_fork_1)
    try:
        tree_fk = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(fork_cid, "doc_get_tree")))
        assert "Fork_B草稿" not in tree_fk["tree"]
        assert "Fork_M单条草稿" not in tree_fk["tree"]
        assert "Fork_C草稿" in tree_fk["tree"]
        assert "Fork_D独立草稿" in tree_fk["tree"]

        # 2) A_fork 对 B 的对话内容访问授权仍然完整保留（resolve_ref 正常解密读取 B 的消息）
        ref_b = refs.resolve_ref(
            env.r,
            env.uid,
            fork_cid,
            key_fork_1,
            {"kind": "conversation_full", "source": {"conversation_id": sess_b, "encrypted": True}},
        )
        assert ref_b["success"] is True
        assert any("B 的加密正文机密" in str(m.get("content") or "") for m in ref_b["messages"])
    finally:
        clear_active_kconv(tok_fk)

    # 3) 多代 fork (A_fork -> A_fork_2) 仍保留撤销态，不复活 B
    fk2 = fork_conversation(
        env.r,
        env.uid,
        fork_cid,
        k_parent=key_fork_1,
        k_child=key_fork_2,
        k_child_blob_b64="blob_fork_2",
        new_title_ciphertext=grants.encrypt_value("加密父对话（续2）", key_fork_2),
        new_title_plain=None,
        wrapped_parent_kconv_b64=grants.encrypt_value(base64.b64encode(key_fork_1).decode("ascii"), key_fork_2),
    )
    assert docs_by_sess[sess_b] not in _sidebar_ids(fk2["id"], key_fork_2)
    assert docs_by_sess[sess_c] in _sidebar_ids(fk2["id"], key_fork_2)

    # 4) 在 A_fork 上手动再次授予 B：A_fork 恢复可见，但父对话 A 仍保持撤销态
    regrant_fk = asyncio.run(
        env.server.grant_conversation_draft_visibility(
            fork_cid, {"target_conversation_id": sess_b}, user_id=env.uid
        )
    )
    assert regrant_fk["ok"] is True
    assert docs_by_sess[sess_b] in _sidebar_ids(fork_cid, key_fork_1)
    assert docs_by_sess[sess_b] not in _sidebar_ids(sess_a, KEY_A)

    # 5) 明文对话真实 fork：同样保留手动撤销态 Q 且保留有效独立授权 R
    sess_p = env.create_conv("sess_fk_plain_p")
    sess_q = env.create_conv("sess_fk_plain_q")
    sess_r = env.create_conv("sess_fk_plain_r")
    for sid, dname in ((sess_q, "Plain_Q草稿"), (sess_r, "Plain_R草稿")):
        sf = env.store.add_node(
            name=f"session-drafts-{sid}",
            item_type="folder",
            parent_id=tmp_node["id"],
            meta={"systemRole": "session_draft_area", "sessionId": sid},
        )
        docs_by_sess[sid] = env.store.add_node(name=dname, item_type="document", parent_id=sf["id"], markdown="p").get("id")

    grants.grant_draft_visibility(env.r, env.uid, sess_p, [sess_q, sess_r])
    env.save_msg(
        sess_p,
        "m_fk_p0",
        0,
        content="明文引用 Q",
        metadata={"flops_refs": [{"kind": "conversation_full", "source": {"conversation_id": sess_q, "encrypted": False}}]},
    )
    env.save_msg(sess_p, "m_fk_p1", 1, role="assistant", content="好的")
    asyncio.run(env.server.delete_conversation_draft_visibility(sess_p, sess_q, user_id=env.uid))

    fk_plain = fork_conversation(
        env.r,
        env.uid,
        sess_p,
        k_parent=None,
        k_child=None,
        k_child_blob_b64=None,
        new_title_ciphertext=None,
        new_title_plain="明文父对话（续）",
        wrapped_parent_kconv_b64=None,
    )
    plain_fork_cid = fk_plain["id"]
    sb_plain_fork = _sidebar_ids(plain_fork_cid)
    assert docs_by_sess[sess_q] not in sb_plain_fork
    assert docs_by_sess[sess_r] in sb_plain_fork
    ok_q, reason_q = grants.is_draft_visibility_granted(env.r, env.uid, plain_fork_cid, sess_q)
    assert ok_q is False and reason_q == "draft_visibility_revoked"
