"""执行真实端点函数，隔离 server 启动依赖，验证绑定写入、鉴权及生成保护。"""
import ast
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException


def endpoint(meta=None, exists=True, write_ok=True, shared_store=False, active_run=None):
    tree = ast.parse((Path(__file__).resolve().parents[2] / "server.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "post_conversation_agent")
    fn.decorator_list = []
    fn.args.defaults = []
    conv = dict(meta if meta is not None else {"bound_agent_id": "old", "encrypted": True, "k_conv_blob": "unchanged"})

    @asynccontextmanager
    async def chat_start_gate(user_id, conversation_id):
        assert (user_id, conversation_id) == ("uid", "cid")
        yield

    ns = {
        "Dict": Dict, "Any": Any, "Optional": Optional, "HTTPException": HTTPException,
        "redis_client_user": SimpleNamespace(exists=Mock(return_value=exists)),
        "hybrid_store": SimpleNamespace(load_conversation_meta=Mock(return_value=conv)),
        "is_valid_bound_agent_id": lambda aid: bool(aid) and "/" not in aid,
        "list_agentf_soul_agent_ids": Mock(return_value=["old", "new"]),
        "_merge_conv_meta_from_redis_meta_key": Mock(),
        "_chat_v2_sanitize_conversation_payload": AsyncMock(),
        "_chat_has_shared_run_store": lambda: shared_store,
        "_chat_start_gate": chat_start_gate,
        "runtime": SimpleNamespace(active_run_async=AsyncMock(return_value=active_run)),
        "patch_conversation_root_meta": Mock(return_value=write_ok),
        "get_agent_profile": Mock(return_value={"agent_id": "new", "encrypted": True}),
        "_inbox_sse_notify_sidebar_refresh": AsyncMock(),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "server.py", "exec"), ns)
    return ns


def call(ns, aid="new"):
    return asyncio.run(ns["post_conversation_agent"]("cid", {"bound_agent_id": aid}, "uid", None))


@pytest.mark.parametrize("shared_store", [False, True])
def test_switch_patches_only_binding_and_returns_crypto_profile(shared_store):
    ns = endpoint(shared_store=shared_store)
    result = call(ns)
    assert result["conversation"]["bound_agent_id"] == "new"
    assert result["conversation"]["k_conv_blob"] == "unchanged"
    assert result["conversation"]["agent_profile"]["agent_id"] == "new"
    ns["patch_conversation_root_meta"].assert_called_once_with(
        ns["redis_client_user"], "conversation:uid:cid", patch={"bound_agent_id": "new"})
    ns["_inbox_sse_notify_sidebar_refresh"].assert_awaited_once()


@pytest.mark.parametrize("kwargs,aid,status", [
    ({"exists": False}, "new", 404),
    ({}, "missing", 404), ({}, "", 400), ({}, "a/b", 400),
    ({"meta": {"active_chat_v2_run_id": "running"}}, "new", 409),
])
def test_rejected_switch_never_writes(kwargs, aid, status):
    ns = endpoint(**kwargs)
    with pytest.raises(HTTPException) as error:
        call(ns, aid)
    assert error.value.status_code == status
    ns["patch_conversation_root_meta"].assert_not_called()


def test_failed_patch_is_not_reported_as_success():
    ns = endpoint(write_ok=False)
    with pytest.raises(HTTPException) as error:
        call(ns)
    assert error.value.status_code == 409
    ns["_inbox_sse_notify_sidebar_refresh"].assert_not_awaited()


def test_switch_rechecks_active_run_inside_start_gate():
    ns = endpoint(shared_store=True, active_run="protected-reply-in-progress")
    with pytest.raises(HTTPException) as error:
        call(ns)
    assert error.value.status_code == 409
    ns["runtime"].active_run_async.assert_awaited_once_with("cid", owner_id="uid")
    ns["patch_conversation_root_meta"].assert_not_called()
