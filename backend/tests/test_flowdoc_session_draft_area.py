"""FlowDoc 对话级独立草稿区域（/tmp/session-drafts-<sessionid>/）端到端与权限防绕过回归。

仅使用根 conftest 提供的隔离 SQLite / Redis，绝不触碰真实用户或生产库。
覆盖：
1. 按需创建、同会话并发幂等、跨轮保留、`@drafts` 稳定入口与友好展示名「对话草稿箱」。
2. 超长网页（fetch_url_rendered oversize_policy=flowdoc）：未指定目的地自动归当前草稿、
   明确目的地尊重用户、创建/权限失败严格 fail-closed 绝不回退用户根目录。
3. 跨对话权限与防绕过矩阵（目录、搜索含缓存、直接 ID 读写删移改 meta、subdoc、
   transcription、paper、flowbase、feishu sync、附件 DOC_ATTACHMENTS 源链、read-gate 代读缓存）：
   - 当前会话：自主读写，系统容器 `/tmp` 与 `session-drafts-<self>` 不可删/移/改名。
   - 明文他对话：沿用既有正文免授权可读语义，严格只读。
   - 加密他对话无授权 / 仅标题授权 / 仅单条或单轮引用（conversation_message）/ 明文当前会话访问加密目标：一律拒绝。
   - 加密他对话完整正文授权（conversation_full 引用、显式 send+read 全量授权、自 spawn 加密子对话）：可见且严格只读。
   - 撤权 / 轮换目标密钥 / 删除目标对话：立即生效，即使旧 flowdoc_read_gate Redis 键仍在。
   - 冲突元信息（name 与 meta.sessionId 不一致）及 `/tmp` 下异常子节点：fail-closed 拒绝。
4. 移动到正式目录（doc_move）：保持原 ID、subdocs、附件与历史引用，脱离草稿限制。
5. 对话删除默认保留草稿箱；仅显式 `delete_drafts=true` 时清理本会话草稿文件夹，不动 `/tmp` 及他会话。
6. HTTP 入口 `/api/flowdoc/draft-area` 校验会话归属。
"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock
import uuid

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
from agent.tools.search_engine import tools as search_tools
from agent.tools.registry import ToolContext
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
            parent = self.items.get(pid)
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
        if item_id in self.items:
            return json.loads(json.dumps(self.items[item_id]))
        if item_id in self.subdocs:
            return json.loads(json.dumps(self.subdocs[item_id]))
        raise Exception(f"Item not found: {item_id}")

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
        # 递归删除后代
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
        """故意不按会话过滤（模拟 flowdoc-server 全局搜索 + 正文缓存命中），验证 Flops 侧严格防绕过。"""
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
        return {
            "ok": True,
            "results": results[:max_results],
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

    # 统一把 draft_area / tools / client 的 FlowDoc HTTP 调用导向 FakeFlowDocStore
    for mod in (draft_area, flowdoc_tools):
        monkeypatch.setattr(mod, "get_tree", store.get_tree, raising=False)
        monkeypatch.setattr(mod, "get_item", store.get_item, raising=False)
        monkeypatch.setattr(mod, "create_tree_item", store.create_tree_item, raising=False)
        monkeypatch.setattr(mod, "create_document", store.create_document, raising=False)
        monkeypatch.setattr(mod, "update_tree_item", store.update_tree_item, raising=False)
        monkeypatch.setattr(mod, "move_item", store.move_item, raising=False)
        monkeypatch.setattr(mod, "delete_item", store.delete_item, raising=False)
        monkeypatch.setattr(mod, "search_docs_api", store.search_docs_api, raising=False)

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

    def create_conv(cid: Optional[str] = None, *, key: Optional[bytes] = None, owner: Optional[str] = None, **extra: Any) -> str:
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
            tool_domains=["/tools/flowdoc", "/tools/web_search", "/tools/flowdoc/base", "/tools/flowdoc/sync"],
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


def test_on_demand_creation_concurrency_idempotency_and_cross_turn_retention(draft_env):
    env = draft_env
    cid = env.create_conv("sess_alpha")
    env.store.create_delay_sec = 0.03

    # 1) 按需创建：纯查询不创建 /tmp 或 session-drafts-<cid>
    res_check = asyncio.run(env.server._u_doc_get_draft_area({"create": False}, env.ctx_for(cid, "doc_get_draft_area")))
    assert res_check["success"] is True
    assert res_check["exists"] is False
    assert res_check["alias"] == "@drafts"
    assert res_check["logical_path"] == "/tmp/session-drafts-sess_alpha/"
    assert res_check["display_name"] == "对话草稿箱"
    assert len(env.store.create_calls) == 0

    # doc_get_tree(root_id="@drafts") 纯读同样不创建空目录
    tree_empty = asyncio.run(env.server._u_doc_get_tree({"root_id": "@drafts"}, env.ctx_for(cid, "doc_get_tree")))
    assert tree_empty["success"] is True
    assert tree_empty["meta"]["draft_area_exists"] is False
    assert len(env.store.create_calls) == 0

    # 2) 同会话并发幂等：10 个并发 ensure / @drafts 写前解析只建 1 个 /tmp 和 1 个 session-drafts-sess_alpha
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
    folder_ids = {i["folder_id"] for i in infos}
    tmp_ids = {i["tmp_root_id"] for i in infos}
    assert len(folder_ids) == 1
    assert len(tmp_ids) == 1
    assert sum(1 for c in env.store.create_calls if c["name"] == "tmp") == 1
    assert sum(1 for c in env.store.create_calls if c["name"] == "session-drafts-sess_alpha") == 1

    draft_fid = next(iter(folder_ids))
    tmp_fid = next(iter(tmp_ids))
    assert env.store.items[tmp_fid]["parentId"] == "root_u1"
    assert env.store.items[tmp_fid]["meta"]["displayName"] == "对话草稿箱"
    assert env.store.items[draft_fid]["parentId"] == tmp_fid
    assert env.store.items[draft_fid]["meta"]["sessionId"] == cid

    # 3) 跨轮保留 + @drafts 写入与树友好展示
    created_doc = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "草稿笔记1", "initial_content_from_md": "第一轮内容"},
            env.ctx_for(cid, "doc_create_from_md"),
        )
    )
    assert created_doc["success"] is True
    doc_id = created_doc["doc_id"]
    assert env.store.items[doc_id]["parentId"] == draft_fid

    # 模拟新一轮对话查询，草稿箱与内容均稳定保留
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
    other_cid = env.create_conv("sess_web_other", key=KEY_B)

    # 给其他加密会话先建草稿文件夹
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

    # 1) 未指定目的地 -> 自动归当前对话草稿箱
    res_auto = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://example.com/long-1"}], "oversize_policy": "flowdoc"},
            env.ctx_for(cid, "fetch_url_rendered"),
        )
    )
    page1 = res_auto["pages"]["https://example.com/long-1"]
    assert page1.get("flowdoc_doc_id")
    doc1 = env.store.items[page1["flowdoc_doc_id"]]
    assert doc1["parentId"] != "root_u1"
    assert env.store.items[doc1["parentId"]]["name"] == "session-drafts-sess_web"

    # 2) 明确指定正式目录 -> 尊重用户目的地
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
    page2 = res_explicit["pages"]["https://example.com/long-2"]
    assert env.store.items[page2["flowdoc_doc_id"]]["parentId"] == "formal_folder"

    # 3) 草稿箱创建失败 -> 严格报错，绝不回退写入用户根目录 root_u1
    cid_fail = env.create_conv("sess_fail_draft")
    env.store.fail_create_folder = True
    before_root_children = list(env.store.items["root_u1"]["children"])
    res_fail = asyncio.run(
        env.server._u_fetch_url_rendered(
            {"items": [{"url": "https://example.com/long-3"}], "oversize_policy": "flowdoc"},
            env.ctx_for(cid_fail, "fetch_url_rendered"),
        )
    )
    env.store.fail_create_folder = False
    page3 = res_fail["pages"]["https://example.com/long-3"]
    assert "flowdoc_doc_id" not in page3
    assert page3.get("flowdoc_error")
    assert env.store.items["root_u1"]["children"] == before_root_children

    # 4) 显式指向未授权他会话草稿箱 -> 拒绝，绝不回退根目录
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
    page4 = res_other["pages"]["https://example.com/long-4"]
    assert "flowdoc_doc_id" not in page4
    assert "只读" in page4.get("flowdoc_error", "") or "无权" in page4.get("flowdoc_error", "")
    assert env.store.items["root_u1"]["children"] == before_root_children


def test_cross_session_authorization_matrix_and_anti_bypass(draft_env, monkeypatch):
    env = draft_env
    sess_a = env.create_conv("sess_enc_a", key=KEY_A)
    sess_b_enc = env.create_conv("sess_enc_b", key=KEY_B)
    sess_c_plain = env.create_conv("sess_plain_c", key=None)
    sess_child = env.create_conv("sess_child_a", key=KEY_CHILD, k_conv_parent=sess_a)
    env.save_msg(sess_b_enc, "m_b_1", 0, key=KEY_B, content="B 的机密消息")

    # 构造 /tmp 下三个会话草稿区（含文档、subdoc、flowbase）+ 一个冲突命名目录
    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_b = env.store.add_node(
        name=f"session-drafts-{sess_b_enc}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_b_enc},
    )
    doc_b = env.store.add_node(
        name="B机密草稿",
        item_type="document",
        parent_id=draft_b["id"],
        markdown="机密关键词 SECRET_TOKEN_B",
    )
    subdoc_b = env.store.add_node(
        name="B内嵌子稿",
        item_type="document",
        parent_id=doc_b["id"],
        markdown="子稿机密内容",
        skip_tree_attach=True,
    )
    fb_b = env.store.add_node(
        name="B草稿表格",
        item_type="flowbase",
        parent_id=draft_b["id"],
        meta={"base_id": "base_secret_b"},
    )
    draft_c = env.store.add_node(
        name=f"session-drafts-{sess_c_plain}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_c_plain},
    )
    doc_c = env.store.add_node(
        name="C明文草稿",
        item_type="document",
        parent_id=draft_c["id"],
        markdown="明文关键词 PLAIN_TOKEN_C",
    )
    draft_child = env.store.add_node(
        name=f"session-drafts-{sess_child}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_child},
    )
    doc_child = env.store.add_node(
        name="子对话草稿",
        item_type="document",
        parent_id=draft_child["id"],
        markdown="子对话草稿内容",
    )
    # 冲突伪造节点：name 指向 sess_a，但 meta.sessionId 指向 sess_b_enc -> 必须 fail-closed
    spoof_dir = env.store.add_node(
        name=f"session-drafts-{sess_a}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_b_enc},
    )
    spoof_doc = env.store.add_node(name="伪造节点", item_type="document", parent_id=spoof_dir["id"], markdown="spoof")

    # 1) 未授权状态下的 A：
    #    - 树与搜索不可见 B（即使上游 search_docs_api 缓存返回了 B）和冲突伪造节点；
    #    - 明文自有对话 C 可见且仅只读。
    tok_a = set_active_kconv(KEY_A)
    try:
        tree_a = asyncio.run(env.server._u_doc_get_tree({}, env.ctx_for(sess_a, "doc_get_tree")))
        assert "B机密草稿" not in tree_a["tree"]
        assert doc_b["id"] not in tree_a["tree"]
        assert "伪造节点" not in tree_a["tree"]
        assert "C明文草稿" in tree_a["tree"]
        assert "(只读)" in tree_a["tree"]

        # 定向 root_id 探查未授权 B -> 拒绝
        tree_b_root = asyncio.run(
            env.server._u_doc_get_tree({"root_id": draft_b["id"]}, env.ctx_for(sess_a, "doc_get_tree"))
        )
        assert tree_b_root["success"] is False

        # 搜索（上游模拟返回含缓存片段的 B）-> 完全剥离 B
        search_b = asyncio.run(
            env.server._u_doc_search({"query": "SECRET_TOKEN_B", "mode": "both"}, env.ctx_for(sess_a, "doc_search"))
        )
        assert search_b["success"] is True
        assert search_b["results"] == []

        # 直接 ID 读 B、读 B 的 subdoc、读冲突伪造文档 -> 全部拒绝
        assert asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False
        assert asyncio.run(env.server._u_doc_read({"doc_id": subdoc_b["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False
        assert asyncio.run(env.server._u_doc_read({"doc_id": spoof_doc["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False

        # FlowBase 直接按 base_id 绕过读/写 -> 拒绝
        fb_calls = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(env.server, "execute_flowbase_tool", fb_calls)
        fb_res = asyncio.run(
            env.server._u_flowbase({"base_id": "base_secret_b"}, env.ctx_for(sess_a, "flowbase_content_list"))
        )
        assert fb_res["success"] is False
        assert fb_calls.await_count == 0
        assert fb_b["id"] in env.store.items

        # 附件越权搬运（从 DOC_ATTACHMENTS/<doc_b>/ 复制到正式文档）-> 拒绝
        att_res = asyncio.run(
            env.server._u_doc_attach_file_from_url(
                {
                    "doc_id": "formal_doc",
                    "source_url": f"https://bucket.cos.ap-shanghai.myqcloud.com/DOC_ATTACHMENTS/{doc_b['id']}/secret.png",
                },
                env.ctx_for(sess_a, "doc_attach_file_from_url"),
            )
        )
        assert att_res["success"] is False
        assert att_res.get("error_code") == "draft_attachment_denied"

        # read-gate 代读绕过：对未授权 B 调 doc_write_as_md 不得被 gate 自动改写为 doc_read 泄密
        tc_list = [{"id": "c1", "type": "function", "function": {"name": "doc_write_as_md", "arguments": "{}"}}]
        amsg = {"role": "assistant", "tool_calls": list(tc_list)}
        coerced, coerced_res = asyncio.run(
            flowdoc_gate._flowdoc_coerce_write_to_read_if_gate_blocked(
                tool_name="doc_write_as_md",
                parsed_tool_args={"doc_id": doc_b["id"], "markdown": "hack"},
                user_id=env.uid,
                conversation_id=sess_a,
                flops_authorization="Bearer test-token",
                tool_calls_dict=tc_list,
                assistant_msg=amsg,
                slot_index=0,
            )
        )
        assert coerced is False and coerced_res is None

        # 明文他对话 C：可读但严格只读（禁止写、编辑、改名、删除、移动、建子文档）
        read_c = asyncio.run(env.server._u_doc_read({"doc_id": doc_c["id"]}, env.ctx_for(sess_a, "doc_read")))
        assert read_c["success"] is True and "PLAIN_TOKEN_C" in read_c["markdown"]
        assert asyncio.run(
            env.server._u_doc_write_as_md({"doc_id": doc_c["id"], "markdown": "覆盖"}, env.ctx_for(sess_a, "doc_write_as_md"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_delete({"item_ids": [doc_c["id"]]}, env.ctx_for(sess_a, "doc_delete"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_move({"item_id": doc_c["id"], "parent_id": "formal_folder"}, env.ctx_for(sess_a, "doc_move"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_update_meta({"item_id": doc_c["id"], "title": "篡改"}, env.ctx_for(sess_a, "doc_update_meta"))
        )["success"] is False
        assert asyncio.run(
            env.server._u_doc_create_from_md({"parent_id": draft_c["id"], "title": "偷写"}, env.ctx_for(sess_a, "doc_create_from_md"))
        )["success"] is False

        # 2) 仅单条消息引用（conversation_message）授权不足以访问 B 草稿区！
        wire_b = [{"conversation_id": sess_b_enc, "target_k_conv_wire": base64.b64encode(KEY_B).decode()}]
        refs.prepare_refs(
            env.r,
            env.uid,
            sess_a,
            KEY_A,
            _extract_flops_refs_from_request_body({"flops_refs": [_ref_pointer(sess_b_enc, msg_id="m_b_1")]}),
            wire_b,
            lambda b: b,
        )
        read_b_msg_only = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))
        assert read_b_msg_only["success"] is False
        assert "单条" in read_b_msg_only["error"] or "完整正文" in read_b_msg_only["error"]
        search_b_msg_only = asyncio.run(
            env.server._u_doc_search({"query": "SECRET_TOKEN_B", "mode": "both"}, env.ctx_for(sess_a, "doc_search"))
        )
        assert search_b_msg_only["results"] == []

        # 3) 仅标题解密（写入 conv_titles_req / 不写完整正文授权）仍不足以访问 B 草稿区！
        env.r.set(f"conv_titles_req:{env.uid}:treq1", json.dumps({"target_ids": [sess_b_enc], "status": "approved"}))
        assert asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False

        # 4) 升级为完整对话引用（conversation_full）-> B 草稿区立即可见且严格只读！
        refs.prepare_refs(
            env.r,
            env.uid,
            sess_a,
            KEY_A,
            _extract_flops_refs_from_request_body({"flops_refs": [_ref_pointer(sess_b_enc)]}),
            wire_b,
            lambda b: b,
        )
        read_b_full = asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))
        assert read_b_full["success"] is True and "SECRET_TOKEN_B" in read_b_full["markdown"]
        # 即使读过并写入了 flowdoc_read_gate，对 B 依然禁止写入
        write_b_full = asyncio.run(
            env.server._u_doc_write_as_md({"doc_id": doc_b["id"], "markdown": "篡改"}, env.ctx_for(sess_a, "doc_write_as_md"))
        )
        assert write_b_full["success"] is False and write_b_full.get("error_code") == "draft_read_only"
        # 搜索现在可以命中 B
        search_b_full = asyncio.run(
            env.server._u_doc_search({"query": "SECRET_TOKEN_B", "mode": "both"}, env.ctx_for(sess_a, "doc_search"))
        )
        assert [x["id"] for x in search_b_full["results"]] == [doc_b["id"]]

        # 5) 撤权立即生效：撤销 A 对 B 的授权后，即使 flowdoc_read_gate 键仍在 Redis，读/搜/写立即全部拒绝！
        assert env.r.exists(flowdoc_gate._flowdoc_read_gate_key(env.uid, sess_a, doc_b["id"]))
        conversations.update_conversation_grants(
            sess_a,
            env.uid,
            lambda _m: {
                "authorized_conversations_ciphertext": grants.encrypt_value({}, KEY_A),
                "authorized_conversations": "[encrypted authorized_conversations]",
                "authorized_conversation_scopes": {},
                "authorized_conversation_granularity": {},
            },
        )
        assert asyncio.run(env.server._u_doc_read({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "doc_read")))["success"] is False
        assert asyncio.run(
            env.server._u_doc_search({"query": "SECRET_TOKEN_B", "mode": "both"}, env.ctx_for(sess_a, "doc_search"))
        )["results"] == []

        # 6) 自 spawn 加密子对话（父镜像 subagent_children）-> 可见且只读
        row_a = conversations.get_conversation(sess_a)
        assert row_a is not None
        meta_a = dict(row_a.get("meta") or {})
        meta_a["subagent_children_ciphertext"] = grants.encrypt_value(
            {sess_child: base64.b64encode(KEY_CHILD).decode()}, KEY_A
        )
        row_a["meta"] = meta_a
        conversations.save_conversation(row_a)
        env.r.set(f"conversation:{env.uid}:{sess_a}", json.dumps({**row_a, **meta_a}, ensure_ascii=False))
        read_child = asyncio.run(env.server._u_doc_read({"doc_id": doc_child["id"]}, env.ctx_for(sess_a, "doc_read")))
        assert read_child["success"] is True and "子对话草稿内容" in read_child["markdown"]
        write_child = asyncio.run(
            env.server._u_doc_write_as_md({"doc_id": doc_child["id"], "markdown": "改"}, env.ctx_for(sess_a, "doc_write_as_md"))
        )
        assert write_child["success"] is False
    finally:
        clear_active_kconv(tok_a)


def test_move_to_formal_preserves_identity_and_protects_containers(draft_env):
    env = draft_env
    cid = env.create_conv("sess_move")
    other_cid = env.create_conv("sess_observer", key=KEY_C)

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

    # 挂一个内嵌子文档
    sd = env.store.add_node(name="子文档", item_type="document", parent_id=doc_id, skip_tree_attach=True)

    # 系统容器 /tmp 和 session-drafts-<cid> 不可删除、移动或重命名
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [tmp_fid]}, env.ctx_for(cid, "doc_delete")))["success"] is False
    assert asyncio.run(env.server._u_doc_delete({"item_ids": [draft_fid]}, env.ctx_for(cid, "doc_delete")))["success"] is False
    assert asyncio.run(env.server._u_doc_move({"item_id": draft_fid, "parent_id": "formal_folder"}, env.ctx_for(cid, "doc_move")))["success"] is False
    assert asyncio.run(env.server._u_doc_update_meta({"item_id": draft_fid, "title": "改名"}, env.ctx_for(cid, "doc_update_meta")))["success"] is False

    # 将草稿文档移动到正式目录：保持 ID、subdocs、内容与引用，并脱离草稿只读约束
    moved = asyncio.run(
        env.server._u_doc_move(
            {"item_id": doc_id, "parent_id": "formal_folder"},
            env.ctx_for(cid, "doc_move"),
        )
    )
    assert moved["success"] is True
    assert moved["item"]["id"] == doc_id
    assert env.store.items[doc_id]["parentId"] == "formal_folder"
    assert any(x["id"] == sd["id"] for x in env.store.items[doc_id]["meta"]["subdocs"])
    assert env.store.markdowns[doc_id] == "初始内容"

    # 移到正式目录后，其他对话即可按正式文档常规读写
    tok_c = set_active_kconv(KEY_C)
    try:
        read_after_move = asyncio.run(env.server._u_doc_read({"doc_id": doc_id}, env.ctx_for(other_cid, "doc_read")))
        assert read_after_move["success"] is True
        write_after_move = asyncio.run(
            env.server._u_doc_write_as_md({"doc_id": doc_id, "markdown": "转正后更新"}, env.ctx_for(other_cid, "doc_write_as_md"))
        )
        assert write_after_move["success"] is True
    finally:
        clear_active_kconv(tok_c)


def test_conversation_deletion_retains_drafts_by_default_and_explicit_cleanup(draft_env, monkeypatch):
    env = draft_env
    monkeypatch.setattr(env.server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_conversation_awaiting_user", AsyncMock())
    monkeypatch.setattr(env.server, "_inbox_sse_notify_sidebar_refresh", AsyncMock())
    monkeypatch.setattr(env.server._realtime_call_manager, "has_active_call_async", AsyncMock(return_value=False))

    cid_keep = env.create_conv("sess_del_keep")
    cid_clean = env.create_conv("sess_del_clean")

    d1 = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "保留草稿"}, env.ctx_for(cid_keep, "doc_create_from_md")
        )
    )
    d2 = asyncio.run(
        env.server._u_doc_create_from_md(
            {"parent_id": "@drafts", "title": "显式清理草稿"}, env.ctx_for(cid_clean, "doc_create_from_md")
        )
    )
    keep_folder_id = env.store.items[d1["doc_id"]]["parentId"]
    clean_folder_id = env.store.items[d2["doc_id"]]["parentId"]
    tmp_id = env.store.items[keep_folder_id]["parentId"]

    def make_req(qs: str = "") -> Request:
        return Request(
            {
                "type": "http",
                "method": "DELETE",
                "path": "/api/conversations/x",
                "query_string": qs.encode(),
                "headers": [(b"authorization", b"Bearer test-token")],
            }
        )

    # 1) 默认删除对话：草稿箱完整保留，且其他对话因目标会话已删而默认拒绝访问
    res_keep = asyncio.run(
        env.server.delete_conversation(cid_keep, make_req(""), user_id=env.uid, x_client_instance_id=None)
    )
    assert res_keep["drafts_retained"] is True
    assert keep_folder_id in env.store.items
    assert d1["doc_id"] in env.store.items

    observer = env.create_conv("sess_after_del")
    assert asyncio.run(env.server._u_doc_read({"doc_id": d1["doc_id"]}, env.ctx_for(observer, "doc_read")))["success"] is False

    # 2) 显式 delete_drafts=true：仅清理目标会话草稿目录，保留 /tmp 与其他会话草稿
    res_clean = asyncio.run(
        env.server.delete_conversation(
            cid_clean, make_req("delete_drafts=true"), user_id=env.uid, x_client_instance_id=None
        )
    )
    assert res_clean["drafts_retained"] is False
    assert res_clean["drafts_cleanup"]["deleted"] is True
    assert clean_folder_id not in env.store.items
    assert d2["doc_id"] not in env.store.items
    assert tmp_id in env.store.items
    assert keep_folder_id in env.store.items


def test_http_draft_area_endpoint_checks_conversation_ownership(draft_env):
    env = draft_env
    own_cid = env.create_conv("sess_http_own")
    foreign_cid = env.create_conv("sess_http_foreign", owner="other_user_xyz")

    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/flowdoc/draft-area",
            "query_string": b"",
            "headers": [(b"authorization", b"Bearer test-token")],
        }
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            flowdoc_api.flowdoc_get_session_draft_area(
                request=req, conversation_id=foreign_cid, create=True, user_id=env.uid
            )
        )
    assert exc.value.status_code == 404

    res = asyncio.run(
        flowdoc_api.flowdoc_get_session_draft_area(
            request=req, conversation_id=own_cid, create=True, user_id=env.uid
        )
    )
    assert res["success"] is True
    assert res["exists"] is True
    assert res["logical_path"] == "/tmp/session-drafts-sess_http_own/"
    assert res["display_name"] == "对话草稿箱"


def test_sync_overview_and_transcription_paper_anti_bypass(draft_env, monkeypatch):
    env = draft_env
    sess_a = env.create_conv("sess_sync_a", key=KEY_A)
    sess_b = env.create_conv("sess_sync_b", key=KEY_B)

    tmp_node = env.store.add_node(
        name="tmp",
        item_type="folder",
        parent_id="root_u1",
        meta={"systemRole": "session_drafts_root", "displayName": "对话草稿箱"},
    )
    draft_b = env.store.add_node(
        name=f"session-drafts-{sess_b}",
        item_type="folder",
        parent_id=tmp_node["id"],
        meta={"systemRole": "session_draft_area", "sessionId": sess_b},
    )
    doc_b = env.store.add_node(name="B草稿", item_type="document", parent_id=draft_b["id"], markdown="secret")
    tr_b = env.store.add_node(name="B转写", item_type="transcription", parent_id=draft_b["id"])
    paper_b = env.store.add_node(name="B论文", item_type="paper", parent_id=draft_b["id"])

    monkeypatch.setattr(
        env.server,
        "execute_sync_tool",
        AsyncMock(
            return_value={
                "success": True,
                "doc_count": 2,
                "docs": [
                    {"doc_id": "formal_doc", "title": "正式文档"},
                    {"doc_id": doc_b["id"], "title": "B草稿"},
                ],
                "message": "共有 2 篇文档配置了飞书同步。",
            }
        ),
    )

    tok_a = set_active_kconv(KEY_A)
    try:
        # sync_overview 剥离未授权他会话草稿
        ov = asyncio.run(env.server._u_sync({}, env.ctx_for(sess_a, "sync_overview")))
        assert ov["success"] is True
        assert [d["doc_id"] for d in ov["docs"]] == ["formal_doc"]
        assert ov["doc_count"] == 1

        # sync_list_targets / sync_push 对未授权他会话草稿直接拒绝
        assert asyncio.run(env.server._u_sync({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "sync_list_targets")))["success"] is False
        assert asyncio.run(env.server._u_sync({"doc_id": doc_b["id"]}, env.ctx_for(sess_a, "sync_push")))["success"] is False

        # transcription 与 paper 节点直接按 ID 读/写未授权他会话草稿 -> 全部拒绝
        assert asyncio.run(env.server._u_doc_transcription_read({"doc_id": tr_b["id"]}, env.ctx_for(sess_a, "doc_transcription_read")))["success"] is False
        assert asyncio.run(
            env.server._u_doc_transcription_write({"doc_id": tr_b["id"], "entries": []}, env.ctx_for(sess_a, "doc_transcription_write"))
        )["success"] is False
        assert asyncio.run(env.server._u_doc_paper_get_sections({"doc_id": paper_b["id"]}, env.ctx_for(sess_a, "doc_paper_get_sections")))["success"] is False
        assert asyncio.run(env.server._u_doc_paper_read({"doc_id": paper_b["id"]}, env.ctx_for(sess_a, "doc_paper_read")))["success"] is False
        assert asyncio.run(env.server._u_doc_paper_bake_html({"doc_id": paper_b["id"]}, env.ctx_for(sess_a, "doc_paper_bake_html")))["success"] is False
    finally:
        clear_active_kconv(tok_a)

