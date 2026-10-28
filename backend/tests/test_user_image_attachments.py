"""用户图片原件引用：正常发送、双通道、编辑、队列、穿插及旧历史投影。"""
import asyncio
from copy import deepcopy
import json
import logging
from types import SimpleNamespace as NS
from unittest.mock import Mock
import uuid

import pytest
import redis

from agent.conversation_system.message_normalize import (
    _extract_flops_attachments_from_raw_message as extract,
    _format_flops_attachment_is_meta_content as hint,
    with_user_attachment_context,
)
from agent.conversation_system.request_intent import parse_chat_request
from agent.conversation_system.session_ops import append_user_message, apply_regenerate_edit
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.store import push_send_queue_item, push_user_injection
from agent.conversation_system import flops_runner, task_events
from infra import redis_clients

URL = "https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/test/original%20image.png?version=1"
OTHER = "https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/test/second.jpg"
PDF = "https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/test/readme.pdf"


def image(url=URL):
    return {"type": "image_url", "image_url": {"url": url}}


def file(url=URL, filename="用户命名.png", mime="image/png"):
    return {"type": "flops_attachment", "url": url, "filename": filename, "mime_type": mime}


@pytest.mark.parametrize("raw", [[image()], [{"type": "image_url", "image_url": URL}]])
def test_image_only_preserves_original_url_and_infers_filename(raw):
    assert extract(raw) == [{"url": URL, "filename": "original image.png", "mime_type": "image/png"}]


@pytest.mark.parametrize("raw", [[image(), file(), image()], [file(), image(), file()]])
def test_web_twins_deduplicate_and_explicit_metadata_wins(raw):
    assert extract(raw) == [{"url": URL, "filename": "用户命名.png", "mime_type": "image/png"}]


def test_mixed_images_and_ordinary_attachment():
    rows = extract([image(), image(OTHER), file(PDF, "readme.pdf", "application/pdf"), image()])
    assert [a["url"] for a in rows] == [URL, OTHER, PDF]
    assert rows[-1] == {"url": PDF, "filename": "readme.pdf", "mime_type": "application/pdf"}
    for url in (URL, OTHER, PDF):
        assert hint(rows).count(url) == 1


@pytest.mark.parametrize("url", ["data:image/png;base64,AAAA", "blob:local", "file:///tmp/a.png", "https://[", "", None])
def test_non_downloadable_vision_input_is_not_fabricated_as_file(url):
    assert extract([image(url)]) == []


def test_new_message_and_edit_store_all_three_channels():
    session = FlopsSession("image-test", owner_id="image_test_user", messages=[], meta={})
    store = Mock()
    for edit, url in [(False, URL), (True, OTHER)]:
        req = parse_chat_request({"message": [image(url)], **({"regenerate": True} if edit else {})}, device_header=None)
        if edit:
            prefix = apply_regenerate_edit(req, session=session, meta=session.meta,
                                          log=logging.getLogger(__name__), log_prefix=lambda: "")
            assert prefix == 0
        else:
            append_user_message(req, session=session, meta=session.meta, store=store,
                                redis_client=None, conv_key="", user_id=session.owner_id,
                                conversation_id=session.session_id, log=logging.getLogger(__name__), log_prefix=lambda: "")
        assert session.messages[0]["metadata"]["flops_attachments"][0]["url"] == url
        assert len(session.messages) == 2
        assert session.messages[1]["isMeta"] is True
        assert session.messages[1]["content"].count(url) == 1
        assert url in [a["url"] for a in session.meta["attachments"]]
    store.save.assert_called_once()


def test_legacy_projection_is_idempotent_and_does_not_rewrite_history():
    history = [{"role": "user", "content": [image()], "_msg_id": "stable", "_msg_index": 0},
               {"role": "assistant", "content": "旧回复", "_msg_index": 1}]
    original = deepcopy(history)
    projected = with_user_attachment_context(history, wire_only=True)
    assert projected[1]["content"].count(URL) == 1
    assert with_user_attachment_context(projected, wire_only=True) == projected
    assert history == original
    assert "metadata" not in projected[0]
    existing = [history[0], {"role": "user", "content": hint(extract([image()]))}]
    assert with_user_attachment_context(existing, wire_only=True) == existing


def test_partial_legacy_attachment_hint_only_adds_missing_image():
    history = [{"role": "user", "content": [image(), image(OTHER)]},
               {"role": "user", "isMeta": True, "content": hint(extract([image()]))}]
    projected = with_user_attachment_context(history)
    text = "\n".join(m["content"] for m in projected if isinstance(m.get("content"), str))
    assert text.count(URL) == text.count(OTHER) == 1


@pytest.fixture
def db_env(request, monkeypatch):
    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    uid, cid = "image_attachment_test", "image_" + uuid.uuid4().hex
    db = FlopsDatabase(r)
    db.create_session(cid, owner_id=uid, meta={"attachments": []})
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    return NS(r=r, uid=uid, cid=cid, db=db)


@pytest.mark.parametrize("injection", [False, True])
@pytest.mark.parametrize("encrypted", [False, True])
def test_queue_consumption_persists_root_and_injects_text(db_env, injection, encrypted, monkeypatch):
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.crypto_system import crypto_context
    env = db_env
    key = b"i" * 32 if encrypted else None
    monkeypatch.setattr(crypto_context, "get_active_kconv", lambda: key)
    raw = {"role": "user", "content": [image()], "metadata": {"timestamp": "2026-01-01"}}
    item = encrypt_message_for_storage(raw, key) if encrypted else raw
    if injection:
        push_user_injection(env.r, env.uid, env.cid, item)
        got = task_events.poll_user_injections(env.uid, env.cid)
    else:
        push_send_queue_item(env.r, env.uid, env.cid, item)
        runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
        runner.user_id, runner.conversation_id, runner.chat_run_id = env.uid, env.cid, uuid.uuid4().hex
        runner.session = FlopsSession(env.cid, owner_id=env.uid, meta={"messages": []})
        runner.keys = {"k_conv": key}
        async def consume():
            result = runner._pop_send_queue_head_as_trigger()
            runner._inbound_heartbeat.cancel()
            return result
        got = asyncio.run(consume())
    assert got[0]["metadata"]["flops_attachments"][0]["url"] == URL
    assert got[1]["isMeta"] and URL in got[1]["content"]
    from agent.conversation_system.data.conversation import get_conversation
    assert get_conversation(env.cid)["meta"]["attachments"][0]["url"] == URL
    # 消息同步只写 updated_at 时，根附件仍已经持久化，不会被下一步刷新冲掉。
    env.db.patch_meta(env.cid, {"updated_at": "later"}, owner_id=env.uid)
    assert len(get_conversation(env.cid)["meta"]["attachments"]) == 1


def test_wire_transforms_preserve_original_text_reference(monkeypatch):
    from agent.llm_system import wire_prep
    original = [{"role": "user", "content": [image()]}]
    messages = with_user_attachment_context(original, wire_only=True)
    monkeypatch.setattr(wire_prep, "_model_requires_base64_image", lambda _: True)
    monkeypatch.setattr(wire_prep, "image_url_to_base64_data_uri", lambda _: "data:image/jpeg;base64,derived")
    converted = wire_prep.materialize_image_urls_as_base64_for_model(messages, "test")
    assert converted[0]["content"][0]["image_url"]["url"] == "data:image/jpeg;base64,derived"
    assert URL in converted[1]["content"]
    assert original[0]["content"][0]["image_url"]["url"] == URL


def test_real_queue_endpoint_preserves_web_and_desktop_metadata(queue_api):
    queue_api["redis_client_user"] = NS(get=lambda _: json.dumps({"encrypted": False}))
    items = []
    queue_api["push_send_queue_item"] = lambda r, u, c, item: items.append(item) or "queued"
    for parts in ([image()], [image(), file()]):
        asyncio.run(queue_api["enqueue_send_message"]("c", {"message": parts}, "u", None))
    for item in items:
        assert len(item["metadata"]["flops_attachments"]) == 1
        assert item["metadata"]["flops_attachments"][0]["url"] == URL


# 复用真实 server.py 队列函数编译 fixture，不另写入口副本。
from test_flops_refs_queue import queue_api  # noqa: E402,F401


def test_queue_root_write_failure_does_not_drop_consumed_message(monkeypatch):
    from agent.conversation_system import session_ops
    def fail(*args, **kwargs):
        raise RuntimeError("storage unavailable")
    monkeypatch.setattr(session_ops, "append_conversation_attachment_to_root_meta", fail)
    messages = session_ops.prepare_queued_user_message(
        {"role": "user", "content": [image()]}, redis_client=object(),
        user_id="image_test_user", conversation_id="image_test_conversation")
    assert messages[0]["metadata"]["flops_attachments"][0]["url"] == URL
    assert messages[1]["isMeta"] and URL in messages[1]["content"]


def test_unedited_regenerate_and_runner_history_projection():
    history = [{"role": "user", "content": [image()], "_msg_id": "old-image", "_msg_index": 0}]
    session = FlopsSession("old-image-conversation", owner_id="image_test_user", messages=history, meta={})
    before = deepcopy(session.messages)
    req = parse_chat_request({"regenerate": True}, device_header=None)
    assert apply_regenerate_edit(req, session=session, meta=session.meta,
                                 log=logging.getLogger(__name__), log_prefix=lambda: "") is None
    runner = NS(chat_messages=session.messages, session=session, primary_cc=0, tools_cc=0,
                main_model_for_compress=None, inject_zwsp_user_for_llm=False)
    projected = asyncio.run(flops_runner.FlopsRunner.project_messages(runner))
    assert any(isinstance(m.get("content"), str) and "URL: " + URL in m["content"] for m in projected)
    assert session.messages == before


def test_nonvision_placeholder_still_contains_image_url(monkeypatch):
    from agent.llm_system import wire_prep
    monkeypatch.setattr(wire_prep, "get_model_vision_capabilities", lambda _: {})
    messages = with_user_attachment_context([{"role": "user", "content": [image()]}], wire_only=True)
    result = wire_prep.strip_image_url_parts_for_nonvision_model(messages, "test-nonvision")
    assert "read_image" in result[0]["content"][0]["text"]
    assert URL in result[0]["content"][0]["text"]
    assert URL in result[1]["content"]
