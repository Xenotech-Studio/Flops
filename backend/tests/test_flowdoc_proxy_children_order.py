"""Real-HTTP / real-isolated-Redis end-to-end tests for Flops proxy `PUT /api/flowdoc/tx/item/{id}/children-order`:
- Desktop chat sidebar (saved conv with hidden /tmp, unsaved new chat with hidden /tmp, saved conv with visible /tmp)
- Desktop Docs mode (with /tmp included)
- Legacy /tmp containing formal docs (must NOT be silently re-injected when omitted)
- Zero leakage of hidden /tmp in 200 responses
- Anti-forgery & anti-deletion (missing live formal doc, subdoc injection, fake ID, duplicate ID, /tmp & session-drafts-* 403)
- Multi-user shared/lodged folder reorder via proxy
- Concurrent sibling create / move into root verified transactionally by flowdoc-server WATCH
- Upstream proxy failure fail-closed (503)
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Request
import httpx
import pytest
import redis.asyncio as aioredis
import uvicorn

from agent.tools.flowdoc import api as flowdoc_api
from agent.tools.flowdoc import draft_area
from subsystems.auth_system.current_user import get_current_user_id
from test_recoverable_draft_deletion import (
    FLOWDOC_SERVER_DIR,
    _find_free_port,
    _load_real_flowdoc_modules,
)


class _MultiUserFlowDocHttpServer:
    """Real isolated flowdoc-server HTTP server supporting multiple bearer users on isolated Unix-socket Redis."""

    def __init__(self, fd_server: Any, redis_sock: str) -> None:
        self.fd_server = fd_server
        self.redis_sock = redis_sock
        self.port = _find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._orig_overrides: Dict[Any, Any] = {}

    def start(self) -> None:
        app = self.fd_server.app
        self._orig_overrides = dict(app.dependency_overrides)
        tokens = {"Bearer owner-token": "owner", "Bearer peer-token": "peer"}

        async def _override_user(request: Request) -> str:
            auth = request.headers.get("Authorization", "")
            uid = tokens.get(auth)
            if not uid:
                raise HTTPException(status_code=401, detail="Invalid token")
            return uid

        app.dependency_overrides[self.fd_server.get_current_user_id] = _override_user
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


def _make_proxy_app(user_id_box: Dict[str, str]) -> FastAPI:
    app = FastAPI()
    app.include_router(flowdoc_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: user_id_box["uid"]
    return app


@pytest.mark.skipif(
    not (FLOWDOC_SERVER_DIR / "tree_delete.py").exists(),
    reason="flowdoc-server repo not present alongside Flops",
)
def test_flops_proxy_children_order_hidden_tmp_security_concurrency_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: Any,
) -> None:
    extra_sock = pytestconfig._flops_test_sandbox.start_extra_redis()
    prev_sys_path = list(sys.path)
    try:
        _fd_td, _fd_tw, fd_server = _load_real_flowdoc_modules(
            extra_sock, pytestconfig._flops_test_sandbox.root
        )
    finally:
        # 避免 flowdoc-server/server.py 留在 sys.path[0] 遮蔽后续 Flops 测试里的 `import server`
        sys.path[:] = prev_sys_path
    fd_http = _MultiUserFlowDocHttpServer(fd_server, extra_sock)
    fd_http.start()

    async def scenario() -> None:
        r = aioredis.Redis(unix_socket_path=extra_sock, db=0)
        try:
            await r.flushdb()
            for uid in ("owner", "peer"):
                root_id = f"root-{uid}"
                await r.set(f"user_root:{uid}", root_id.encode("utf-8"))
                await r.set(
                    f"item:{root_id}",
                    json.dumps(
                        {
                            "id": root_id,
                            "type": "folder",
                            "name": "根目录",
                            "parentId": None,
                            "children": [],
                            "createdAt": 1,
                            "updatedAt": 1,
                        }
                    ).encode("utf-8"),
                )

            async def _item(iid: str) -> Optional[Dict[str, Any]]:
                raw = await r.get(f"item:{iid}")
                return json.loads(raw.decode("utf-8")) if raw else None

            async def _replace(iid: str, **patch: Any) -> None:
                cur = await _item(iid)
                assert cur is not None
                cur.update(patch)
                await r.set(f"item:{iid}", json.dumps(cur).encode("utf-8"))

            fd_base = fd_http.base_url
            user_box = {"uid": "owner"}
            token_map = {"owner": "Bearer owner-token", "peer": "Bearer peer-token"}

            monkeypatch.setattr(
                flowdoc_api,
                "_get_flowdoc_config",
                lambda uid, cid="", flops_authorization=None: (fd_base, token_map[uid]),
            )
            monkeypatch.setattr(
                draft_area,
                "_make_request_authorizer",
                lambda uid, cur_cid, action, rc=None: (
                    lambda owner_sid: (bool(cur_cid and cur_cid == owner_sid), "test")
                ),
            )

            proxy_app = _make_proxy_app(user_box)
            fd_hdrs = {"Authorization": "Bearer owner-token"}

            async with (
                httpx.AsyncClient(base_url=fd_base, trust_env=False, timeout=10.0) as fd_client,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=proxy_app),
                    base_url="http://flops.local",
                    timeout=10.0,
                ) as px_client,
            ):
                async def _create(
                    kind: str = "document",
                    parent: Optional[str] = None,
                    subdoc: bool = False,
                    uid: str = "owner",
                ) -> str:
                    body: Dict[str, Any] = {
                        "name": f"n-{kind}",
                        "type": kind,
                        "parentId": parent or f"root-{uid}",
                    }
                    if subdoc:
                        body["skipTreeAttach"] = True
                    resp = await fd_client.post(
                        "/api/tree/item",
                        headers={"Authorization": token_map[uid]},
                        json=body,
                    )
                    assert resp.status_code == 200, resp.text
                    return str(resp.json()["item"]["id"])

                # Seed owner root: [docA, tmp_id, docB] where tmp_id holds session-drafts-other_conv
                docA = await _create("document")
                tmp_id = await _create("folder")
                await fd_client.put(
                    f"/api/tree/item/{tmp_id}",
                    headers=fd_hdrs,
                    json={"name": "tmp", "meta": {"systemRole": "session_drafts_root"}},
                )
                docB = await _create("document")
                sf_other = await _create("folder", parent=tmp_id)
                await fd_client.put(
                    f"/api/tree/item/{sf_other}",
                    headers=fd_hdrs,
                    json={
                        "name": "session-drafts-other_conv",
                        "meta": {"systemRole": "session_draft_area", "sessionId": "other_conv"},
                    },
                )
                draft_doc = await _create("document", parent=sf_other)
                sub_in_draft = await _create("document", parent=draft_doc, subdoc=True)
                root_obj = await _item("root-owner")
                assert root_obj is not None and root_obj["children"] == [docA, tmp_id, docB]

                # 1) Saved chat without visible drafts: GET tree hides /tmp; PUT root children-order succeeds,
                #    preserves /tmp in its original relative index, AND NEVER leaks /tmp in response!
                r_tree = await px_client.get("/api/flowdoc/tx/tree?conversation_id=c_empty&scope=session")
                assert r_tree.status_code == 200
                tree_nodes = r_tree.json()["tree"]
                assert all(n["id"] != tmp_id for n in tree_nodes)
                root_view = next(n for n in tree_nodes if n["id"] == "root-owner")
                assert root_view["children"] == [docA, docB]

                r_co = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                    json={"children": [docB, docA]},
                )
                assert r_co.status_code == 200, r_co.text
                assert r_co.json()["item"]["children"] == [docB, docA]
                root_after = await _item("root-owner")
                assert root_after is not None and root_after["children"] == [docB, tmp_id, docA]

                # 2) Unsaved new chat (Desktop sends GET ?scope=session, then PUT /children-order with empty qs):
                r_new_chat = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order",
                    json={"children": [docA, docB]},
                )
                assert r_new_chat.status_code == 200, r_new_chat.text
                assert r_new_chat.json()["item"]["children"] == [docA, docB]
                root_after = await _item("root-owner")
                assert root_after is not None and root_after["children"] == [docA, tmp_id, docB]

                # 3) Desktop Docs mode (client includes tmp_id): passes through cleanly & keeps tmp_id in response
                r_docs = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order",
                    json={"children": [docB, docA, tmp_id]},
                )
                assert r_docs.status_code == 200, r_docs.text
                assert r_docs.json()["item"]["children"] == [docB, docA, tmp_id]
                root_after = await _item("root-owner")
                assert root_after is not None and root_after["children"] == [docB, docA, tmp_id]

                # 4) Chat WITH visible drafts (conversation_id=other_conv): /tmp IS visible -> omitting /tmp is 400!
                r_vis_omit = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=other_conv",
                    json={"children": [docA, docB]},
                )
                assert r_vis_omit.status_code == 400
                root_after = await _item("root-owner")
                assert root_after is not None and root_after["children"] == [docB, docA, tmp_id]

                r_vis_ok = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=other_conv",
                    json={"children": [docA, docB, tmp_id]},
                )
                assert r_vis_ok.status_code == 200
                assert r_vis_ok.json()["item"]["children"] == [docA, docB, tmp_id]

                # 5) Security: omitting a visible formal doc, injecting subdoc/draft/fake/dup, or mutating /tmp / sf -> rejected!
                assert (
                    await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docA]},
                    )
                ).status_code == 400
                assert (
                    await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docA, docB, sub_in_draft]},
                    )
                ).status_code == 400
                assert (
                    await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docA, docB, sf_other]},
                    )
                ).status_code == 400
                assert (
                    await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docA, docB, "fake_injected_id"]},
                    )
                ).status_code == 400
                assert (
                    await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docA, docA]},
                    )
                ).status_code == 400
                assert (
                    await px_client.put(
                        f"/api/flowdoc/tx/item/{tmp_id}/children-order?conversation_id=c_empty",
                        json={"children": []},
                    )
                ).status_code == 403
                assert (
                    await px_client.put(
                        f"/api/flowdoc/tx/item/{sf_other}/children-order?conversation_id=other_conv",
                        json={"children": [draft_doc]},
                    )
                ).status_code == 403
                root_after = await _item("root-owner")
                assert root_after is not None and root_after["children"] == [docA, docB, tmp_id]

                # 6) Multi-user shared/lodged folder via Flops proxy:
                #    peer's /tmp is NEVER injected into owner's shared folder; peer cannot drop owner's doc!
                shared_f = await _create("folder")
                owner_in_sf = await _create("document", parent=shared_f)
                peer_lodged = await _create("document", parent=shared_f)
                await _replace(
                    shared_f,
                    meta={"cooperateUserIds": ["peer"], "cooperateIncludeDescendants": True},
                )
                await _replace(peer_lodged, meta={"ownerUserIdOverride": "peer"})

                user_box["uid"] = "peer"
                peer_tmp = await _create("folder", uid="peer")
                await fd_client.put(
                    f"/api/tree/item/{peer_tmp}",
                    headers={"Authorization": "Bearer peer-token"},
                    json={"name": "tmp", "meta": {"systemRole": "session_drafts_root"}},
                )
                r_peer_drop = await px_client.put(
                    f"/api/flowdoc/tx/item/{shared_f}/children-order?conversation_id=c_peer",
                    json={"children": [peer_lodged]},
                )
                assert r_peer_drop.status_code == 400
                r_peer_ok = await px_client.put(
                    f"/api/flowdoc/tx/item/{shared_f}/children-order?conversation_id=c_peer",
                    json={"children": [peer_lodged, owner_in_sf]},
                )
                assert r_peer_ok.status_code == 200, r_peer_ok.text
                sf_after = await _item(shared_f)
                assert sf_after is not None and sf_after["children"] == [peer_lodged, owner_in_sf]
                user_box["uid"] = "owner"

                # 7) Concurrent create & concurrent move into root AFTER proxy get_tree -> rejected by flowdoc-server!
                orig_get_tree = flowdoc_api.flowdoc_client_get_tree
                created_mid_flight: list[str] = []

                async def _get_tree_then_concurrent_create(b: str, a: str) -> Any:
                    res = await orig_get_tree(b, a)
                    if not created_mid_flight:
                        doc_new = await _create("document")
                        created_mid_flight.append(doc_new)
                    return res

                monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", _get_tree_then_concurrent_create)
                try:
                    r_conc_create = await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docB, docA, shared_f]},
                    )
                    assert r_conc_create.status_code in (400, 409), r_conc_create.text
                    root_after = await _item("root-owner")
                    assert root_after is not None
                    assert created_mid_flight[0] in root_after["children"]
                    assert tmp_id in root_after["children"]
                finally:
                    monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", orig_get_tree)

                sub_folder = await _create("folder")
                moving_doc = await _create("document", parent=sub_folder)
                moved_mid_flight: list[str] = []

                async def _get_tree_then_concurrent_move(b: str, a: str) -> Any:
                    res = await orig_get_tree(b, a)
                    if not moved_mid_flight:
                        rm = await fd_client.put(
                            f"/api/tree/item/{moving_doc}",
                            headers=fd_hdrs,
                            json={"parentId": "root-owner"},
                        )
                        assert rm.status_code == 200
                        moved_mid_flight.append(moving_doc)
                    return res

                monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", _get_tree_then_concurrent_move)
                try:
                    r_conc_move = await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": [docB, docA, shared_f, created_mid_flight[0], sub_folder]},
                    )
                    assert r_conc_move.status_code in (400, 409), r_conc_move.text
                    root_after = await _item("root-owner")
                    assert root_after is not None
                    assert moving_doc in root_after["children"]
                    assert tmp_id in root_after["children"]
                finally:
                    monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", orig_get_tree)

                # 8) Legacy user /tmp (named "tmp", no systemRole) holding BOTH session-drafts-* and formal docs:
                #    visible in filter_proxy_tree_for_session, MUST NOT be eligible for silent omission -> 400!
                legacy_tmp = await _create("folder")
                await fd_client.put(
                    f"/api/tree/item/{legacy_tmp}",
                    headers=fd_hdrs,
                    json={"name": "tmp"},
                )
                legacy_sf = await _create("folder", parent=legacy_tmp)
                await fd_client.put(
                    f"/api/tree/item/{legacy_sf}",
                    headers=fd_hdrs,
                    json={
                        "name": "session-drafts-legacy_c",
                        "meta": {"systemRole": "session_draft_area", "sessionId": "legacy_c"},
                    },
                )
                legacy_formal_in_tmp = await _create("document", parent=legacy_tmp)
                root_now = await _item("root-owner")
                assert root_now is not None
                cur_vis = [c for c in root_now["children"] if c not in (tmp_id, legacy_tmp)]
                r_legacy_omit = await px_client.put(
                    "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                    json={"children": list(reversed(cur_vis))},
                )
                assert r_legacy_omit.status_code == 400
                root_after = await _item("root-owner")
                assert root_after is not None
                assert legacy_tmp in root_after["children"]
                assert tmp_id in root_after["children"]
                lf_obj = await _item(legacy_formal_in_tmp)
                assert lf_obj is not None and lf_obj["parentId"] == legacy_tmp

                # 9) Proxy upstream failure -> strict 503 fail-closed (never forwards blind PUT!)
                async def _boom_get_tree(b: str, a: str) -> Any:
                    raise httpx.ConnectError("upstream down")

                monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", _boom_get_tree)
                try:
                    before_ch = list(root_after["children"])
                    r_fail = await px_client.put(
                        "/api/flowdoc/tx/item/root-owner/children-order?conversation_id=c_empty",
                        json={"children": list(reversed(before_ch))},
                    )
                    assert r_fail.status_code == 503
                    assert r_fail.json().get("error_code") == "draft_auth_check_unavailable"
                    root_final = await _item("root-owner")
                    assert root_final is not None and root_final["children"] == before_ch
                finally:
                    monkeypatch.setattr(flowdoc_api, "flowdoc_client_get_tree", orig_get_tree)
        finally:
            await r.aclose()

    try:
        asyncio.run(scenario())
    finally:
        fd_http.stop()
