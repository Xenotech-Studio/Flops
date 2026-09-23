"""后台提示类消息（isMeta user）多模态 content 单测。

资源节点微信图片事件：节点已把原图上传 COS 并带回结构化 image/image_state 字段。渲染层在
image_state=ready/cached 且有 url 时，把 isMeta user 消息的 content 从纯 str 升级为 OpenAI 多模态
list（text 块 + image_url 块），形态严格对齐正常用户发图（message_normalize._normalize_client_chat_message）。

覆盖：
- 渲染：ready/cached 出 list；无图 / 失败态回退 str。
- render_task_events_as_messages 把 list content 原样包进 isMeta user 消息。
- 下游兼容：字段加密 roundtrip（list content）、读时投影图片计数/分级、非视觉模型 wire 剥图、
  视觉模型 wire 保留——且与「正常用户带图消息」逐块同构。
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from redis import Redis

from infra import redis_clients
from agent.conversation_system.task_events import (
    _format_wechat_message_as_meta_user_content,
    render_task_events_as_messages,
)
from agent.conversation_system.message_crypto import (
    encrypt_message_for_storage,
    decrypt_message_for_use,
)
from agent.llm_system.wire_prep import strip_image_url_parts_for_nonvision_model
from agent.llm_system.vision_caps import (
    persist_vision_capability,
    FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH,
)
from flops_agent.engine.compaction import (
    ProjectionConfig,
    content_text_and_image_count,
    is_image_block,
)


_IMG_URL = "https://cos.example.com/wechat/abc123.jpg"


def _wechat_event(*, image_state="ready", with_image=True, text="Image\nImage URL: " + _IMG_URL):
    ev = {
        "kind": "wechat_message",
        "session_name": "张三",
        "sender": "张三",
        "sender_kind": "other",
        "preview": "[图片]",
        "text": text,
        "body_state": "ready",
        "observed_at": "2026-09-23T10:00:00",
        "watch_id": "w_1",
        "resource_id": "rn_a9815f",
        "image_state": image_state,
    }
    if with_image:
        ev["image"] = {
            "url": _IMG_URL,
            "format": "jpg",
            "width": 800,
            "height": 600,
            "bytes": 12345,
            "md5": "deadbeef",
        }
    return ev


# ── 渲染：多模态 list / str 回退 ─────────────────────────────────────


def test_wechat_image_ready_produces_multimodal_list():
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
    assert isinstance(content, list)
    assert len(content) == 2
    text_block, img_block = content
    assert text_block["type"] == "text"
    assert "【微信新消息】" in text_block["text"]
    # 形态严格对齐正常用户发图：image_url 块为 {"type":"image_url","image_url":{"url":...}}
    assert img_block == {"type": "image_url", "image_url": {"url": _IMG_URL}}


def test_wechat_image_cached_produces_multimodal_list():
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="cached"))
    assert isinstance(content, list)
    assert content[1]["image_url"]["url"] == _IMG_URL


def test_wechat_no_image_returns_str():
    content = _format_wechat_message_as_meta_user_content(
        _wechat_event(image_state="none", with_image=False, text="你好")
    )
    assert isinstance(content, str)
    assert "【微信新消息】" in content


def test_wechat_image_failed_returns_str_even_with_url():
    """失败态（failed/budget/mismatch…）即使残留 image 字典也不走视觉块——URL 未必真可用。"""
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="failed"))
    assert isinstance(content, str)


def test_wechat_image_state_none_returns_str():
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state=""))
    assert isinstance(content, str)


# ── render_task_events_as_messages 包裹 ──────────────────────────────


def test_render_wraps_multimodal_into_is_meta_user():
    msgs = render_task_events_as_messages([_wechat_event(image_state="ready")], "trigger")
    assert len(msgs) == 1
    m = msgs[0]
    assert m["role"] == "user"
    assert m["isMeta"] is True
    assert m["kind"] == "task_event"
    assert isinstance(m["content"], list)
    assert m["content"][1]["type"] == "image_url"
    # 结构化 payload 仍完整带上（UI 卡渲染用）
    assert m["task_event"]["image"]["url"] == _IMG_URL


def test_render_non_image_stays_str():
    msgs = render_task_events_as_messages(
        [_wechat_event(image_state="none", with_image=False, text="你好")], "injection"
    )
    assert isinstance(msgs[0]["content"], str)


# ── 下游：字段加密 roundtrip（list content）─────────────────────────


def test_encryption_roundtrip_preserves_multimodal_list():
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
    msg = {"role": "user", "content": content, "isMeta": True, "kind": "task_event"}
    k_conv = os.urandom(32)
    stored = encrypt_message_for_storage(dict(msg), k_conv)
    # 明文 content 落库前被搬进 content_ciphertext
    assert "content_ciphertext" in stored
    assert "content" not in stored
    # 路由字段保持明文
    assert stored["isMeta"] is True
    back = decrypt_message_for_use(stored, k_conv)
    assert back["content"] == content
    assert isinstance(back["content"], list)
    assert back["content"][1]["image_url"]["url"] == _IMG_URL


# ── 下游：读时投影图片计数 / 分级 ───────────────────────────────────


def test_projection_counts_is_meta_image_block():
    content = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
    text, imgs = content_text_and_image_count(content)
    assert imgs == 1
    assert "【微信新消息】" in text
    # image_url 块被识别为图片块
    assert is_image_block(content[1])


def test_projection_image_recency_elides_old_is_meta_image():
    """isMeta 图片消息与普通图片消息在读时投影里同权——超出 keep 的旧图被替换为占位。"""
    cfg = ProjectionConfig()
    meta_img = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
    older = {"role": "user", "content": meta_img, "isMeta": True, "kind": "task_event"}
    newer = {
        "role": "user",
        "content": [
            {"type": "text", "text": "看这张"},
            {"type": "image_url", "image_url": {"url": "https://cos.example.com/new.jpg"}},
        ],
    }
    out = cfg.apply_image_recency_policy([older, newer], keep=1)
    # 旧的 isMeta 图被替换成占位文本块，最新一张保留
    assert out[0]["content"][1]["type"] == "text"
    assert out[1]["content"][1]["type"] == "image_url"


# ── 下游：wire 剥图（非视觉）/ 保留（视觉），与普通用户图逐块同构 ────────


def test_nonvision_strip_treats_is_meta_image_like_normal_user_image():
    """非视觉模型：isMeta 图片消息与普通用户图片消息经 wire 剥图后结果逐块一致。"""
    r = Redis(db=7, decode_responses=True)
    redis_clients.redis_client_user = r
    model = "test-nonvision/" + uuid.uuid4().hex  # 不在能力表 → 非视觉

    meta_img = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
    meta_msg = {"role": "user", "content": meta_img, "isMeta": True}
    # 普通用户图片消息：同 URL、同 text 块
    normal_msg = {"role": "user", "content": [
        {"type": "text", "text": meta_img[0]["text"]},
        {"type": "image_url", "image_url": {"url": _IMG_URL}},
    ]}

    out = strip_image_url_parts_for_nonvision_model([meta_msg, normal_msg], model)
    # 两条 image_url 块都被替换成同款文字占位（含该图直链，供 read_image）
    assert out[0]["content"][1]["type"] == "text"
    assert _IMG_URL in out[0]["content"][1]["text"]
    assert out[0]["content"][1] == out[1]["content"][1]


def test_vision_model_keeps_is_meta_image_url():
    """视觉模型：isMeta 图片消息的 image_url 块原样保留（走视觉通道）。"""
    r = Redis(db=7, decode_responses=True)
    redis_clients.redis_client_user = r
    model = "test-vision/" + uuid.uuid4().hex
    mid = model  # market_id_of 对无 owner 前缀的 id 原样返回
    try:
        persist_vision_capability(model, "image_understanding", True)
        meta_img = _format_wechat_message_as_meta_user_content(_wechat_event(image_state="ready"))
        meta_msg = {"role": "user", "content": meta_img, "isMeta": True}
        out = strip_image_url_parts_for_nonvision_model([meta_msg], model)
        assert out[0]["content"][1] == {"type": "image_url", "image_url": {"url": _IMG_URL}}
    finally:
        r.hdel(FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, mid)
