"""Transcription tool transport, registration, Markdown guard and panel integration."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.tools.flowdoc import transcription_tools as transcription
from agent.tools.flowdoc import tools as flowdoc
from agent.llm_system.cowriter_layout import apply_cowriter_layout_after_flowdoc_tool


def test_transcription_transport_and_registration(monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer scratch"
        if request.url.path == "/api/tree/item":
            return httpx.Response(200, json={"ok": True, "item": {"id": "meeting", "type": "transcription"}})
        return httpx.Response(200, json={"ok": True, "doc_id": "meeting", "entry_count": 1, "mode": "append"})

    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    async def run():
        opts = {"base_url": "http://flowdoc/", "auth_header": "Bearer scratch"}
        created = await transcription.doc_transcription_create_handler("meeting title", **opts)
        assert created["doc_id"] == "meeting"
        assert json.loads(requests[-1].content) == {"name": "meeting title", "type": "transcription", "parentId": None}
        entries = [{"speaker": "A", "time": "00:00:01", "content": "会议 😀"}]
        written = await transcription.doc_transcription_write_handler(" meeting ", entries, mode="append", metadata={"location": None}, **opts)
        assert written["success"] is True
        assert str(requests[-1].url) == "http://flowdoc/api/transcription/agent/write"
        assert json.loads(requests[-1].content) == {"doc_id": "meeting", "entries": entries, "mode": "append", "metadata": {"location": None}}
        await transcription.doc_transcription_write_handler("meeting", [], **opts)
        assert json.loads(requests[-1].content) == {"doc_id": "meeting", "entries": [], "mode": "replace"}
        await transcription.doc_transcription_read_handler("meeting", output="json", **opts)
        assert requests[-1].url.path == "/api/transcription/agent/read"

    asyncio.run(run())
    registered = {}

    def register(path, name, schema, handler):
        assert path == "/tools/flowdoc/transcription"
        assert schema["function"]["name"] == name
        registered[name] = handler

    transcription.register_transcription_tools(register)
    assert registered == {
        "doc_transcription_read": transcription.doc_transcription_read_handler,
        "doc_transcription_write": transcription.doc_transcription_write_handler,
        "doc_transcription_create": transcription.doc_transcription_create_handler,
    }


@pytest.mark.parametrize("node_type", ["transcription", "document"])
def test_markdown_write_type_guard(monkeypatch, node_type):
    monkeypatch.setattr(flowdoc, "get_item", AsyncMock(return_value={"type": node_type}))
    importer = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(flowdoc, "crawl_import_to_doc", importer)
    result = asyncio.run(flowdoc.doc_write_as_md_handler("meeting", "1. incorrect", base_url="http://flowdoc", auth_header="Bearer scratch"))
    if node_type == "transcription":
        assert result["success"] is False
        assert result["error_code"] == "structured_transcription_required"
        assert "doc_transcription_write" in result["error"]
        importer.assert_not_awaited()
    else:
        assert result["success"] is True
        importer.assert_awaited_once()


@pytest.mark.parametrize("tool", ["doc_transcription_create", "doc_transcription_write"])
def test_transcription_tools_open_cowriter(tool):
    event = apply_cowriter_layout_after_flowdoc_tool(
        {}, "scratch", tool,
        {} if tool.endswith("create") else {"doc_id": "meeting"},
        {"success": True, "doc_id": "meeting"},
    )
    assert event["layout"]["active_doc_id"] == "meeting"


def test_unified_adapters_inject_flowdoc_config(monkeypatch):
    import server
    from agent.tools.registry import ToolContext, get_unified_handler

    def config(user_id, conversation_id, *, flops_authorization):
        assert (user_id, conversation_id, flops_authorization) == ("owner", "scratch", "Bearer scratch")
        return "http://flowdoc", flops_authorization

    monkeypatch.setattr(server, "_get_flowdoc_config", config)
    create = AsyncMock(return_value={"success": True, "doc_id": "meeting"})
    write = AsyncMock(return_value={"success": True, "entry_count": 1})
    monkeypatch.setattr(server, "doc_transcription_create_handler", create)
    monkeypatch.setattr(server, "doc_transcription_write_handler", write)
    path = "/tools/flowdoc/transcription"

    async def run():
        for name, args in [
            ("doc_transcription_create", {"title": "Meeting", "parent_id": "folder"}),
            ("doc_transcription_write", {"doc_id": "meeting", "entries": [{"content": "hi"}], "metadata": {"location": None}}),
        ]:
            handler = get_unified_handler(path, name)
            assert handler is not None
            ctx = ToolContext("owner", "scratch", name, [path], authorization="Bearer scratch")
            assert (await handler(args, ctx))["success"]

    asyncio.run(run())
    create.assert_awaited_once_with(title="Meeting", parent_id="folder", base_url="http://flowdoc", auth_header="Bearer scratch")
    write.assert_awaited_once_with("meeting", entries=[{"content": "hi"}], mode="replace", metadata={"location": None}, base_url="http://flowdoc", auth_header="Bearer scratch")
