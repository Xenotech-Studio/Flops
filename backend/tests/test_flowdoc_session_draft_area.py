"""FlowDoc 对话级独立草稿区域（/tmp/session-drafts-<sessionid>/）安全边界与端到端回归测试。

仅使用根 conftest 提供的隔离 SQLite / Redis，绝不触碰真实用户或生产库。
覆盖范围：
1. 加密对话保密边界（Fail-Closed）：
   - FlowDoc 与 COS 附件当前为明文存储，无法提供 K_conv 端到端保护；所有加密对话一律禁用草稿箱
     创建、写入、`@drafts`、超长网页自动归草稿与草稿读取（即使同会话或持完整正文授权亦禁止），
     且绝不删除既有草稿数据。
   - `/api/flowdoc/draft-area`、Flops HTTP/WS 代理（tree/snapshot/item/batch-delete/paper/feishu/base/ws）
     一律不以普通登录态暴露加密草稿，返回 403 / WS 4403。
2. 明文对话完整闭环：
   - 按需创建、并发幂等、跨轮保留、`@drafts` 入口、友好展示名「对话草稿箱」。
   - 超长网页未指定目的地自动归当前草稿、明确目的地尊重用户、失败绝不回退用户根目录。
   - 本会话自主读写，他明文会话沿用既有免授权可读语义且严格只读；冲突/已删/跨用户会话默认拒绝。
3. 专项防绕过与安全修复验证：
   - `_resolve_item_owner_session`：2/3 跳嵌套 subdoc、环检测与 `get_item()` 非 404 异常 fail-closed。
   - 命名劫持防护（禁止建/改名/移动为根下 `tmp` 或 `session-drafts-*`）与既有用户普通 `/tmp` 兼容保护。
   - 空 `conversation_id` 与 `/api/tools/test` 路径全面纳入草稿隔离（含 `doc_get_draft_area` 移出可测列表）。
   - `DOC_ATTACHMENTS/<doc_id>/` 附件 URL 在 `doc_attach_file_from_url`、`fetch_url`、`fetch_url_rendered`、
     `doc_paper_import_from_pdf_url`、`local_url_to_workspace_file` 中统一拦截。
   - Redis 分布式锁互斥、Redis 异常 fail-closed（`draft_lock_unavailable`）与进程内锁 LRU 上界。
   - `doc_search` 50 条上游截断下的标题防饿死补全。
   - 移动到正式目录保持身份与系统容器保护（工具层 + 代理层）。
   - 对话删除默认保留草稿，`?cascade=true&delete_drafts=true` 级联清理父子草稿。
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


# ── 1. 加密对话保密边界（Fail-Closed，绝不删除既有草稿）────────────────────────

def test_encrypted_conversation_fail_closed_across_all_paths_and_preserves_existing_data(draft_env, monkeypatch):
    env = draft_env
    sess_enc_a = env.create_conv("sess_enc_a", key=KEY_A)
    sess_enc_b = env.create_conv("sess_enc_b", key=KEY_B)
    sess_child_a = env.create_conv("sess_child_a", key=KEY_CHILD, k_conv_parent=sess_enc_a)
    sess_plain_c = env.create_conv("sess_plain_c", key=None)

    # 预置既有加密会话草稿（含文档、subdoc、flowbase、paper、transcription）与明文会话草稿
    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_a = env.store.add_node(
        name=f"session-drafts-{sess_enc_a}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc_a},
    )
    doc_a = env.store.add_node(
        name="A加密历史草稿",
        item_type="document",
        parent_id=draft_a["id"],
        markdown="ENC_SECRET_A",
    )
    draft_b = env.store.add_node(
        name=f"session-drafts-{sess_enc_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc_b},
    )
    doc_b = env.store.add_node(
        name="B加密历史草稿",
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
        parent_id=tmp_node["id"],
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
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain_c},
    )
    doc_c = env.store.add_node(
        name="C明文草稿",
        item_type="document",
        parent_id=draft_c["id"],
        markdown="PLAIN_SECRET_C",
    )

    # 即便 A 持有对 B 的完整正文引用授权 + 对 child 的父镜像密钥，加密草稿仍必须 fail-closed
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
    row_a = conversations.get_conversation(sess_enc_a)
    assert row_a is not None
    meta_a = dict(row_a.get("meta") or {})
    meta_a["subagent_children_ciphertext"] = grants.encrypt_value(
        {sess_child_a: base64.b64encode(KEY_CHILD).decode()}, KEY_A
    )
    row_a["meta"] = meta_a
    conversations.save_conversation(row_a)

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

    tok_a = set_active_kconv(KEY_A)
    try:
        # 1) 加密对话自身：doc_get_draft_area / @drafts 写入 / @drafts 树 / 读取自己历史加密草稿 -> 全部 fail-closed
        for flag in (False, True):
            r_da = asyncio.run(
                env.server._u_doc_get_draft_area({"create": flag}, env.ctx_for(sess_enc_a, "doc_get_draft_area"))
            )
            assert r_da["success"] is False
            assert r_da["error_code"] == "encrypted_conversation_draft_disabled"

        r_wr = asyncio.run(
            env.server._u_doc_create_from_md(
                {"parent_id": "@drafts", "title": "不应创建"}, env.ctx_for(sess_enc_a, "doc_create_from_md")
            )
        )
        assert r_wr["success"] is False
        assert r_wr["error_code"] == "encrypted_conversation_draft_disabled"
        assert len(env.store.create_calls) == 0

        r_tree_alias = asyncio.run(
            env.server._u_doc_get_tree({"root_id": "@drafts"}, env.ctx_for(sess_enc_a, "doc_get_tree"))
        )
        assert r_tree_alias["success"] is False
        assert r_tree_alias["error_code"] == "encrypted_conversation_draft_disabled"

        # 树与搜索彻底隐藏所有加密草稿（含自身、已授权 B、子对话），仅可见明文 C 与正式文档
        r_tree = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_enc_a, "doc_get_tree")))
        assert r_tree["success"] is True
        assert "A加密历史草稿" not in r_tree["tree"]
        assert "B加密历史草稿" not in r_tree["tree"]
        assert "加密子对话草稿" not in r_tree["tree"]
        assert "C明文草稿" in r_tree["tree"]

        r_search = asyncio.run(
            env.server._u_doc_search({"query": "ENC_", "mode": "both"}, env.ctx_for(sess_enc_a, "doc_search"))
        )
        assert r_search["success"] is True
        assert r_search["results"] == []

        # 直接 ID 读自己/B/子对话/subdoc/flowbase/paper/transcription -> 全部拒绝
        for bad_id in (doc_a["id"], doc_b["id"], subdoc_b["id"], doc_child["id"]):
            res_rd = asyncio.run(env.server._u_doc_read({"doc_id": bad_id}, env.ctx_for(sess_enc_a, "doc_read")))
            assert res_rd["success"] is False
            assert res_rd["error_code"] == "encrypted_conversation_draft_disabled"

        assert asyncio.run(
            env.server._u_flowbase({"base_id": "base_enc_b"}, env.ctx_for(sess_enc_a, "flowbase_content_list"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_paper_read({"doc_id": paper_b["id"]}, env.ctx_for(sess_enc_a, "doc_paper_read"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_transcription_read({"doc_id": tr_b["id"]}, env.ctx_for(sess_enc_a, "doc_transcription_read"))
        )["success"] is False

        # 超长网页未指定目的地 -> 加密对话报错且绝不回退用户根目录
        before_root = list(env.store.items["root_u1"]["children"])
        r_web = asyncio.run(
            env.server._u_fetch_url_rendered(
                {"items": [{"url": "https://example.com/enc-long"}], "oversize_policy": "flowdoc"},
                env.ctx_for(sess_enc_a, "fetch_url_rendered"),
            )
        )
        p_web = r_web["pages"]["https://example.com/enc-long"]
        assert "flowdoc_doc_id" not in p_web
        assert "加密对话" in p_web.get("flowdoc_error", "")
        assert env.store.items["root_u1"]["children"] == before_root

        # 加密对话若用户明确指定正式目录 -> 尊重用户明确选择，可写入 formal_folder
        r_web_formal = asyncio.run(
            env.server._u_fetch_url_rendered(
                {
                    "items": [{"url": "https://example.com/enc-formal"}],
                    "oversize_policy": "flowdoc",
                    "flowdoc_parent_id": "formal_folder",
                },
                env.ctx_for(sess_enc_a, "fetch_url_rendered"),
            )
        )
        assert env.store.items[r_web_formal["pages"]["https://example.com/enc-formal"]["flowdoc_doc_id"]]["parentId"] == "formal_folder"
    finally:
        clear_active_kconv(tok_a)

    # 2) 明文对话同样不得读取任何加密对话的历史草稿
    assert asyncio.run(
        env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_plain_c, "doc_read"))
    )["error_code"] == "encrypted_conversation_draft_disabled"

    # 3) HTTP `/api/flowdoc/draft-area` 对加密对话返回 403（绝不以普通登录态放行）
    with pytest.raises(HTTPException) as exc_da:
        asyncio.run(
            flowdoc_api.flowdoc_get_session_draft_area(
                request=_make_http_request(path="/api/flowdoc/draft-area"),
                conversation_id=sess_enc_a,
                create=False,
                user_id=env.uid,
            )
        )
    assert exc_da.value.status_code == 403

    # 4) Flops HTTP / WS 代理层：屏蔽加密草稿（tree 过滤、snapshot/item/tx/paper/feishu/base 403、WS 4403）
    filtered_proxy = draft_area.filter_proxy_tree_nodes(env.store.flat_tree(), user_id=env.uid)
    filtered_ids = {n["id"] for n in filtered_proxy}
    assert doc_a["id"] not in filtered_ids
    assert doc_b["id"] not in filtered_ids
    assert draft_a["id"] not in filtered_ids
    assert draft_b["id"] not in filtered_ids
    assert doc_c["id"] in filtered_ids
    assert "formal_doc" in filtered_ids

    with pytest.raises(HTTPException) as exc_snap_get:
        asyncio.run(
            flowdoc_api.flowdoc_proxy_get_snapshot(
                doc_id=doc_b["id"],
                request=_make_http_request(path=f"/api/flowdoc/doc/{doc_b['id']}/snapshot"),
                user_id=env.uid,
                conversation_id=None,
            )
        )
    assert exc_snap_get.value.status_code == 403

    with pytest.raises(HTTPException) as exc_snap_post:
        asyncio.run(
            flowdoc_api.flowdoc_proxy_snapshot(
                doc_id=doc_b["id"],
                request=_make_http_request(method="POST", path=f"/api/flowdoc/doc/{doc_b['id']}/snapshot", body=b"bin"),
                user_id=env.uid,
                conversation_id=None,
            )
        )
    assert exc_snap_post.value.status_code == 403

    meta_res = asyncio.run(
        flowdoc_api.flowdoc_get_tree_item_meta(
            doc_id=doc_b["id"],
            request=_make_http_request(path=f"/api/flowdoc/tree/item/{doc_b['id']}"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert meta_res["success"] is False and meta_res["error_code"] == "encrypted_conversation_draft_disabled"

    tx_get_res = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{doc_b['id']}",
            _make_http_request(method="GET", path=f"/api/flowdoc/tx/item/{doc_b['id']}"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert tx_get_res.status_code == 403

    tx_bd_res = asyncio.run(
        flowdoc_api.flowdoc_batch_delete_proxy(
            _make_http_request(
                method="POST",
                path="/api/flowdoc/tx/items/batch-delete",
                body=json.dumps({"item_ids": [doc_b["id"]]}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert tx_bd_res.status_code == 403

    paper_px_res = asyncio.run(
        flowdoc_api.flowdoc_paper_api_proxy(
            "sections",
            _make_http_request(method="GET", path="/api/paper/sections", qs=f"item_id={paper_b['id']}"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert paper_px_res.status_code == 403

    feishu_px_res = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            f"sync/{doc_b['id']}/targets",
            _make_http_request(method="GET", path=f"/api/feishu/sync/{doc_b['id']}/targets"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert feishu_px_res.status_code == 403

    base_px_res = asyncio.run(
        flowdoc_api.flowdoc_base_api_proxy(
            f"bases/{fb_b['meta']['base_id']}/tables",
            _make_http_request(method="GET", path=f"/api/base/bases/{fb_b['meta']['base_id']}/tables"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert base_px_res.status_code == 403

    # WS 代理对加密草稿直接以 4403 关闭，不 accept
    ws_closed: List[tuple[int, str]] = []
    ws_accepted = False

    class FakeWS:
        scope = {"query_string": b"access_token=tok_ws"}
        query_params = {"access_token": "tok_ws"}
        cookies: Dict[str, str] = {}
        headers: Dict[str, str] = {}

        async def close(self, code: int = 1000, reason: str = "") -> None:
            ws_closed.append((code, reason))

        async def accept(self) -> None:
            nonlocal ws_accepted
            ws_accepted = True

    monkeypatch.setattr(flowdoc_api, "get_user_id_from_token", lambda tok, rc: env.uid)
    monkeypatch.setenv("FLOWDOC_API_BASE_URL", "https://doc.test")
    asyncio.run(flowdoc_api.flowdoc_proxy_websocket(FakeWS(), doc_b["id"]))  # type: ignore[arg-type]
    assert ws_accepted is False
    assert ws_closed and ws_closed[0][0] == 4403
    assert ws_closed[0][1] == "encrypted_conversation_draft_disabled"

    # 5) 既有加密草稿数据分毫未删
    assert doc_a["id"] in env.store.items and env.store.markdowns[doc_a["id"]] == "ENC_SECRET_A"
    assert doc_b["id"] in env.store.items and env.store.markdowns[doc_b["id"]] == "ENC_SECRET_B"
    assert subdoc_b["id"] in env.store.subdocs
    assert doc_child["id"] in env.store.items
    assert env.store.delete_calls == []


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
    assert res_check["display_name"] == "对话草稿箱"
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
    assert "对话草稿箱" in tree_res["tree"]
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

    # 4) 指向他会话草稿箱 -> 拒绝，绝不回退 root_u1
    res_other = asyncio.run(
        env.server._u_fetch_url_rendered(
            {
                "items": [{"url": "https://example.com/long-4"}],
                "oversize_policy": "flowdoc",
                "flowdoc_parent_id": other_draft["id"],
            },
            env.ctx_for(cid, "fetch_url_rendered"),
        )
    )
    assert "flowdoc_doc_id" not in res_other["pages"]["https://example.com/long-4"]
    assert "只读" in res_other["pages"]["https://example.com/long-4"].get("flowdoc_error", "")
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

    # 明文他会话 C：可读但严格只读；冲突伪造与跨用户会话彻底拒绝
    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_c["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is True
    assert asyncio.run(env.server._u_doc_read({"doc_id": spoof_doc["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False
    assert asyncio.run(env.server._u_doc_read({"doc_id": foreign_doc["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False

    for fn, args in (
        ("doc_write_as_md", {"doc_id": doc_c["id"], "markdown": "篡改"}),
        ("doc_delete", {"item_ids": [doc_c["id"]]}),
        ("doc_move", {"item_id": doc_c["id"], "parent_id": "formal_folder"}),
        ("doc_update_meta", {"item_id": doc_c["id"], "title": "篡改"}),
        ("doc_create_from_md", {"parent_id": draft_c["id"], "title": "偷写"}),
    ):
        handler = getattr(env.server, f"_u_{fn}")
        res = asyncio.run(handler(args, env.ctx_for(sess_a, fn)))
        assert res["success"] is False, f"{fn} should be blocked on other plaintext draft"

    # read-gate 不得把对只读他会话或加密/伪造草稿的写调用自动改写为 doc_read
    tc_list = [{"id": "c1", "type": "function", "function": {"name": "doc_write_as_md", "arguments": "{}"}}]
    amsg = {"role": "assistant", "tool_calls": list(tc_list)}
    coerced, coerced_res = asyncio.run(
        flowdoc_gate._flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name="doc_write_as_md",
            parsed_tool_args={"doc_id": spoof_doc["id"], "markdown": "hack"},
            user_id=env.uid,
            conversation_id=sess_a,
            flops_authorization="Bearer test-token",
            tool_calls_dict=tc_list,
            assistant_msg=amsg,
            slot_index=0,
        )
    )
    assert coerced is False and coerced_res is None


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

    # 2 跳 & 3 跳嵌套子文档必须被准确溯源到 sess_enc 并拒绝读取
    for deep_id in (sd2["id"], sd3["id"]):
        res = asyncio.run(env.server._u_doc_read({"doc_id": deep_id}, env.ctx_for(sess_plain, "doc_read")))
        assert res["success"] is False
        assert res["error_code"] == "encrypted_conversation_draft_disabled"

    # 上游 get_item 抛非 404 异常（如 502/超时/RuntimeError）-> 严格 fail-closed，绝不放行！
    env.store.fail_get_item_ids["mystery_subdoc"] = RuntimeError("upstream 502 bad gateway")
    res_err = asyncio.run(env.server._u_doc_read({"doc_id": "mystery_subdoc"}, env.ctx_for(sess_plain, "doc_read")))
    assert res_err["success"] is False
    assert res_err["error_code"] == "draft_access_denied"

    # 显式 404 初始目标：不误报草稿拒绝，交由下游报 not found
    idx = draft_area.classify_draft_tree(env.store.flat_tree())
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

    # 1) 空 conversation_id：树/搜索隐藏全部草稿，直接读写删移全拒，但正式文档不受影响
    empty_tree = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for("", "doc_get_tree")))
    assert empty_tree["success"] is True
    assert "正式文档" in empty_tree["tree"]
    assert "明文草稿TT" not in empty_tree["tree"]
    assert "加密草稿TT" not in empty_tree["tree"]

    empty_search = asyncio.run(env.server._u_doc_search({"query": "TT_", "mode": "both"}, env.ctx_for("", "doc_search")))
    assert empty_search["success"] is True and empty_search["results"] == []

    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_plain["id"]}, env.ctx_for("", "doc_read")))["success"] is False
    assert asyncio.run(env.server._u_doc_read({"doc_id": doc_enc["id"]}, env.ctx_for("", "doc_read")))["success"] is False
    assert asyncio.run(env.server._u_doc_read({"doc_id": "formal_doc"}, env.ctx_for("", "doc_read")))["success"] is True

    # read-gate 在空 conversation_id 下也不得代读草稿
    tc_list = [{"id": "c1", "type": "function", "function": {"name": "doc_write_as_md", "arguments": "{}"}}]
    coerced, _ = asyncio.run(
        flowdoc_gate._flowdoc_coerce_write_to_read_if_gate_blocked(
            tool_name="doc_write_as_md",
            parsed_tool_args={"doc_id": doc_plain["id"], "markdown": "x"},
            user_id=env.uid,
            conversation_id="",
            flops_authorization="Bearer test-token",
            tool_calls_dict=tc_list,
            assistant_msg={"role": "assistant", "tool_calls": list(tc_list)},
            slot_index=0,
        )
    )
    assert coerced is False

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

    # test_tool 读草稿（普通文档 & /tools/flowdoc/paper 域）均以 conversation_id="" 拒绝，绝不建 tool-test 草稿箱
    res_tt_doc = asyncio.run(
        env.server.test_tool(
            {"domain_path": "/tools/flowdoc", "tool_name": "doc_read", "arguments": {"doc_id": doc_enc["id"]}},
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert res_tt_doc["success"] is False

    res_tt_paper = asyncio.run(
        env.server.test_tool(
            {"domain_path": "/tools/flowdoc/paper", "tool_name": "doc_paper_read", "arguments": {"doc_id": paper_enc["id"]}},
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert res_tt_paper["success"] is False

    # test_tool 调用 fetch_url 读取草稿附件 URL -> 拦截
    res_tt_fetch = asyncio.run(
        env.server.test_tool(
            {
                "domain_path": "/tools/web_search",
                "tool_name": "fetch_url",
                "arguments": {"url": f"https://cdn.example.com/DOC_ATTACHMENTS/{doc_enc['id']}/secret.png"},
            },
            _make_http_request(method="POST", path="/api/tools/test"),
            user_id=env.uid,
        )
    )
    assert res_tt_fetch["success"] is False and res_tt_fetch.get("error_code") == "draft_attachment_denied"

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

    # 1) doc_attach_file_from_url
    r1 = asyncio.run(
        env.server._u_doc_attach_file_from_url(
            {"doc_id": "formal_doc", "source_url": secret_url}, env.ctx_for(sess_a, "doc_attach_file_from_url")
        )
    )
    assert r1["success"] is False and r1["error_code"] == "draft_attachment_denied"

    # 2) fetch_url
    r2 = asyncio.run(env.server._u_fetch_url({"url": secret_url}, env.ctx_for(sess_a, "fetch_url")))
    assert r2["success"] is False and r2["error_code"] == "draft_attachment_denied"

    # 3) fetch_url_rendered
    r3 = asyncio.run(
        env.server._u_fetch_url_rendered({"items": [{"url": secret_url}]}, env.ctx_for(sess_a, "fetch_url_rendered"))
    )
    assert r3["success"] is False and r3["error_code"] == "draft_attachment_denied"

    # 4) doc_paper_import_from_pdf_url
    r4 = asyncio.run(
        env.server._u_doc_paper_import_from_pdf_url(
            {"source_pdf_url": secret_url, "title": "偷导入"}, env.ctx_for(sess_a, "doc_paper_import_from_pdf_url")
        )
    )
    assert r4["success"] is False and r4["error_code"] == "draft_attachment_denied"

    # 5) local_url_to_workspace_file（拦截在发送给执行端之前）
    send_mock = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(env.server, "_send_run_tool_and_wait_stream", send_mock)
    r5 = asyncio.run(
        env.server._execute_via_executor_inner(
            SimpleNamespace(),
            function_name="local_url_to_workspace_file",
            arguments={"url": secret_url, "dest_path": "stolen.pdf"},
            tool_domains=["/tools/local_workspace"],
            user_id=env.uid,
            conversation_id=sess_a,
            ctx=env.ctx_for(sess_a, "local_url_to_workspace_file"),
        )
    )
    assert r5["success"] is False and r5["error_code"] == "draft_attachment_denied"
    assert send_mock.await_count == 0

    # 6) 正式文档附件 URL 允许放行；缺少 FlowDoc 配置时 fail-closed
    ok_formal = asyncio.run(
        draft_area.guard_attachment_urls(
            [formal_url],
            user_id=env.uid,
            conversation_id=sess_a,
            base_url="https://doc.test",
            auth_header="Bearer test-token",
        )
    )
    assert ok_formal is None

    no_cfg = asyncio.run(
        draft_area.guard_attachment_urls(
            [secret_url],
            user_id=env.uid,
            conversation_id=sess_a,
            base_url="",
            auth_header="",
        )
    )
    assert no_cfg is not None and no_cfg["error_code"] == "draft_attachment_denied"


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
    ids = [r["id"] for r in res["results"]]
    assert visible_doc["id"] in ids
    assert all("hidden" not in str(r.get("name") or "") for r in res["results"])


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
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    cid_keep = env.create_conv("sess_del_keep")
    cid_parent = env.create_conv("sess_del_parent", key=KEY_A)
    cid_child = env.create_conv(
        "sess_del_child", key=KEY_CHILD, k_conv_parent=cid_parent, k_conv_source="parent_meta"
    )
    # 登记未升级加密子对话索引以触发 cascade=true 级联删子对话
    env.r.sadd(env.server.subagent_children_index_key(env.uid, cid_parent), cid_child)

    d_keep = asyncio.run(
        env.server._u_doc_create_from_md({"parent_id": "@drafts", "title": "保留草稿"}, env.ctx_for(cid_keep, "doc_create_from_md"))
    )
    keep_folder_id = env.store.items[d_keep["doc_id"]]["parentId"]
    tmp_id = env.store.items[keep_folder_id]["parentId"]

    # 为父子加密对话预置历史草稿目录，测试显式 cascade+delete_drafts 清理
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

    # 1) 默认删除保留草稿；删除后他对话不得再读已删对话的草稿
    res_keep = asyncio.run(
        env.server.delete_conversation(
            cid_keep, _make_http_request(method="DELETE", path=f"/api/conversations/{cid_keep}"), user_id=env.uid, x_client_instance_id=None
        )
    )
    assert res_keep["drafts_retained"] is True
    assert keep_folder_id in env.store.items
    observer = env.create_conv("sess_after_del")
    assert asyncio.run(env.server._u_doc_read({"doc_id": d_keep["doc_id"]}, env.ctx_for(observer, "doc_read")))["success"] is False

    # 2) ?cascade=true&delete_drafts=true：同时清理父与被级联删除的子对话草稿，保留 /tmp 与其他草稿
    res_cascade = asyncio.run(
        env.server.delete_conversation(
            cid_parent,
            _make_http_request(method="DELETE", path=f"/api/conversations/{cid_parent}", qs="cascade=true&delete_drafts=true"),
            user_id=env.uid,
            x_client_instance_id=None,
        )
    )
    assert res_cascade["drafts_retained"] is False
    assert parent_folder["id"] not in env.store.items
    assert child_folder["id"] not in env.store.items
    assert tmp_id in env.store.items
    assert keep_folder_id in env.store.items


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
    assert res["display_name"] == "对话草稿箱"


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

    ov = asyncio.run(env.server._u_sync({}, env.ctx_for(sess_plain, "sync_overview")))
    assert ov["success"] is True
    assert [d["doc_id"] for d in ov["docs"]] == ["formal_doc"]
    assert ov["doc_count"] == 1
    assert asyncio.run(env.server._u_sync({"doc_id": doc_enc["id"]}, env.ctx_for(sess_plain, "sync_push")))["success"] is False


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

    # 1) 路径穿越、当前目录段、双斜杠、二次编码、畸形 DOC_ATTACHMENTS/.. 全部被规范化拦截
    bypass_variants = [
        f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/nonexistent/../{doc_enc['id']}/secret.png",
        f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/./{doc_enc['id']}/secret.png",
        f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS//{doc_enc['id']}/secret.png",
        f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/%2e%2e/DOC_ATTACHMENTS/{doc_enc['id']}/secret.png",
        f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/%252e%252e/DOC_ATTACHMENTS/{doc_enc['id']}/secret.png",
        "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/..",
        "https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/",
    ]
    for bad_url in bypass_variants:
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

    # 2) 保守禁用跨对话附件搬运：即便是他明文会话草稿的附件，也不允许用 doc_attach_file_from_url 搬入正式文档
    other_plain_att = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_b['id']}/pic.png"
    res_cross_attach = asyncio.run(
        env.server._u_doc_attach_file_from_url(
            {"doc_id": "formal_doc", "source_url": other_plain_att},
            env.ctx_for(sess_plain_a, "doc_attach_file_from_url"),
        )
    )
    assert res_cross_attach["success"] is False and res_cross_attach["error_code"] == "draft_attachment_denied"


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
    secret_url = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_enc['id']}/secret.pdf"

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
    secret_url = f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/nonexistent/../{doc_enc['id']}/secret.pdf"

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

    # 2) /api/tools/test/stream 的非 local_* 分支传入 conversation_id=""（不再硬编码 "tool-test"），明文草稿亦不可读
    resp_doc = asyncio.run(
        env.server.test_tool_stream(
            {
                "domain_path": "/tools/flowdoc",
                "tool_name": "doc_read",
                "arguments": {"doc_id": doc_plain["id"]},
            },
            _make_http_request(method="POST", path="/api/tools/test/stream"),
            user_id=env.uid,
        )
    )
    evs_doc = asyncio.run(collect_sse(resp_doc))
    res_ev_doc = next(e for e in evs_doc if e.get("type") == "tool_result")
    assert res_ev_doc["result"]["success"] is False


def test_proxy_feishu_base_ws_empty_parent_fail_closed_and_mixed_tmp(draft_env, monkeypatch):
    env = draft_env
    sess_enc = env.create_conv("sess_px_enc", key=KEY_B)
    sess_plain = env.create_conv("sess_px_plain")

    # 构造混存既有正式文档与加密草稿的 /tmp
    mixed_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="root_u1")
    env.store.add_node(name="旧正式笔记", item_type="document", parent_id=mixed_tmp["id"], markdown="legacy")
    draft_enc = env.store.add_node(
        name=f"session-drafts-{sess_enc}",
        item_type="folder",
        parent_id=mixed_tmp["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_enc},
    )
    doc_enc = env.store.add_node(name="加密代理稿", item_type="document", parent_id=draft_enc["id"], markdown="secret")
    fb_enc = env.store.add_node(
        name="加密代理表",
        item_type="flowbase",
        parent_id=draft_enc["id"],
        meta={"base_id": "base_px_enc"},
    )
    draft_plain = env.store.add_node(
        name=f"session-drafts-{sess_plain}",
        item_type="folder",
        parent_id=mixed_tmp["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_plain},
    )
    doc_plain = env.store.add_node(name="明文代理稿", item_type="document", parent_id=draft_plain["id"], markdown="ok")
    nested_tmp = env.store.add_node(name="tmp", item_type="folder", parent_id="formal_folder")

    # 1) 混存既有正式文档与草稿箱的 /tmp：禁止经代理删除 / 批量删除 / 改名（防连带递归销毁加密草稿）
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

    # 3) PUT 禁止篡改 meta.systemRole / meta.sessionId 及在草稿上开启 publicShare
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

    r_meta_share = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            f"item/{doc_plain['id']}",
            _make_http_request(
                method="PUT",
                path=f"/api/flowdoc/tx/item/{doc_plain['id']}",
                body=json.dumps({"meta": {"publicShare": True}}).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_meta_share.status_code == 403

    # 4) 飞书代理真实路由：/sync/{doc_id}/targets、/sync/overview、/sync/targets-summary、/sync/targets/{tid}/push
    r_feishu_direct = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            f"sync/{doc_enc['id']}/targets",
            _make_http_request(method="GET", path=f"/api/feishu/sync/{doc_enc['id']}/targets"),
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
                    {"pdf_url": f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/x/../{doc_enc['id']}/p.pdf"}
                ).encode(),
            ),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_paper_pdf.status_code == 403

    # 6) 模拟上游 httpx 响应验证：飞书 overview/targets-summary/targets/{tid}、Base bases/catalog/apps、tree 异常 503、Base WS table_id 4403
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
            if url.endswith(f"/api/feishu/sync/{doc_enc['id']}/targets"):
                # 使用 flowdoc-server feishu_routes._public_target 真实响应形态（主键为 target_id，无 id 字段）
                return FakeResp(
                    200,
                    {
                        "targets": [
                            {
                                "target_id": "tgt_enc_1",
                                "flowdoc_doc_id": doc_enc["id"],
                                "target_type": "feishu_docx",
                                "credential_id": "cred_1",
                                "created_by_user_id": env.uid,
                                "external_ref": "docx_enc_1",
                                "auto_sync": False,
                                "last_status": "ok",
                            }
                        ]
                    },
                )
            if url.endswith("/api/base/bases/base_px_enc/tables"):
                return FakeResp(200, {"success": True, "tables": [{"id": "tbl_enc_999", "base_id": "base_px_enc"}]})
            return FakeResp(404, {})

        async def request(self, method: str, url: str, **_kw):
            if url.endswith("/api/feishu/sync/overview"):
                # 使用 flowdoc-server feishu_routes.sync_overview 真实响应形态（字段为 flowdoc_doc_id）
                return FakeResp(
                    200,
                    {
                        "docs": [
                            {
                                "flowdoc_doc_id": "formal_doc",
                                "title": "正式文档",
                                "target_count": 1,
                                "status": "ok",
                                "last_synced_at": 1700000000,
                            },
                            {
                                "flowdoc_doc_id": doc_enc["id"],
                                "title": "加密代理稿",
                                "target_count": 1,
                                "status": "ok",
                                "last_synced_at": 1700000000,
                            },
                        ]
                    },
                )
            if url.endswith("/api/feishu/sync/targets-summary"):
                return FakeResp(200, {"summaries": {"formal_doc": "ok", doc_enc["id"]: "ok"}})
            if url.endswith("/api/base/bases"):
                return FakeResp(
                    200,
                    {"success": True, "bases": [{"id": "base_formal"}, {"id": "base_px_enc", "flowdoc_item_id": fb_enc["id"]}]},
                )
            if url.endswith("/api/base/catalog"):
                return FakeResp(
                    200,
                    {"success": True, "catalog": [{"base_id": "base_formal"}, {"base_id": "base_px_enc"}]},
                )
            if url.endswith("/api/base/apps/app_enc_1/base"):
                return FakeResp(200, {"success": True, "base_id": "base_px_enc"})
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
    assert [d["flowdoc_doc_id"] for d in json.loads(bytes(r_ov.body).decode())["docs"]] == ["formal_doc"]

    r_sum = asyncio.run(
        flowdoc_api.flowdoc_feishu_api_proxy(
            "sync/targets-summary",
            _make_http_request(method="GET", path="/api/feishu/sync/targets-summary"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_sum.status_code == 200
    assert list(json.loads(bytes(r_sum.body).decode())["summaries"].keys()) == ["formal_doc"]

    # 真实 target_id 契约下：push / pull / delete 加密草稿目标全部 403，正式文档目标放行 200
    for mth, sp in (
        ("POST", "sync/targets/tgt_enc_1/push"),
        ("POST", "sync/targets/tgt_enc_1/pull"),
        ("DELETE", "sync/targets/tgt_enc_1"),
    ):
        r_tgt_blk = asyncio.run(
            flowdoc_api.flowdoc_feishu_api_proxy(
                sp,
                _make_http_request(method=mth, path=f"/api/feishu/{sp}", body=b"{}" if mth == "POST" else b""),
                user_id=env.uid,
                conversation_id=None,
            )
        )
        assert r_tgt_blk.status_code == 403, f"{mth} {sp} expected 403, got {r_tgt_blk.status_code}"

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
            "apps/app_enc_1/base",
            _make_http_request(method="GET", path="/api/base/apps/app_enc_1/base"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_app.status_code == 403

    # GET /api/flowdoc/tx/tree 上游返回坏 JSON 时 503 fail-closed，绝不放行原始响应
    r_tree_bad = asyncio.run(
        flowdoc_api.flowdoc_tree_api_proxy(
            "tree",
            _make_http_request(method="GET", path="/api/flowdoc/tx/tree"),
            user_id=env.uid,
            conversation_id=None,
        )
    )
    assert r_tree_bad.status_code == 503

    # WS /api/base/ws/{table_id}：传加密 Base 下的真实 table_id -> 4403 拒绝，不 accept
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
    asyncio.run(flowdoc_api.flowdoc_base_proxy_websocket(FakeBaseWS(), "tbl_enc_999"))  # type: ignore[arg-type]
    assert ws_accepted is False
    assert ws_closed and ws_closed[0] == (4403, "encrypted_conversation_draft_disabled")
