"""wire_prep.convert_nonfirst_system_to_user_for_local_models —— 本地严格模板模型的
非首条 system 兼容层。

钉四件事：

1. **门控**：flops/ | flopslocal/ 与已实测严格云模型才转，其余零拷贝返回；
2. **保首条**：开头那条 system（角色设定 prompt）原样留在 index 0，不被转；
3. **纯 wire 形态**：只转换 role/content，不添加 UI 标记 isMeta；
4. **内容保真**：str 原样、多模态 list 取 text block 拼接，转换不吞信息。

Run: ``python3 backend/tests/test_wire_prep_nonfirst_system.py`` (or via pytest).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.llm_system.wire_prep import (  # noqa: E402
    convert_nonfirst_system_to_user_for_local_models as _convert,
)

_LOCAL = "flops_official:flops/qwen3.8"


def _is_wire_user(m):
    """供应商消息不携带 UI 标记。"""
    return isinstance(m, dict) and m.get("role") == "user" and "isMeta" not in m


def test_cloud_model_is_zero_copy_noop():
    """云模型容忍多/中段 system —— 必须原样返回同一个 list 对象（零拷贝）。"""
    msgs = [
        {"role": "system", "content": "soul"},
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "Message metadata (not user speech): sent_at=1"},
    ]
    for model in ("openai/gpt-5", "steven:kimicode/k3", "anthropic/claude-opus-5"):
        assert _convert(msgs, model) is msgs, model
    print("test_cloud_model_is_zero_copy_noop OK")


def test_no_nonfirst_system_is_zero_copy_noop():
    """本地模型但历史里只有首条 system：没得转，同样零拷贝。"""
    msgs = [{"role": "system", "content": "soul"}, {"role": "user", "content": "hi"}]
    assert _convert(msgs, _LOCAL) is msgs
    print("test_no_nonfirst_system_is_zero_copy_noop OK")


def test_nonfirst_system_becomes_is_wire_user():
    """核心：首条 system 留着，其余 system → role=user，不携带 isMeta。"""
    msgs = [
        {"role": "system", "content": "soul"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "yo"},
        {"role": "system", "content": "Message metadata (not user speech): sent_at=1"},
        {"role": "user", "content": "again"},
    ]
    out = _convert(msgs, _LOCAL)

    assert out is not msgs, "需要转换时必须返回新 list，不得就地改输入"
    assert msgs[3] == {
        "role": "system",
        "content": "Message metadata (not user speech): sent_at=1",
    }, "输入 message 不得被就地改写（canonical 与 wire 副本共享 dict）"

    assert out[0] == {"role": "system", "content": "soul"}, out[0]
    assert out[0] is msgs[0], "首条 system 原对象直通"
    assert not any(m.get("role") == "system" for m in out[1:]), out

    converted = out[3]
    assert _is_wire_user(converted), converted
    # 供应商 wire 只包含 role/content
    assert converted == {
        "role": "user",
        "content": "Message metadata (not user speech): sent_at=1",
    }, converted
    assert set(converted) == {"role", "content"}, converted

    # 原本就是 user / assistant 的消息不该被打上 isMeta
    assert "isMeta" not in out[1] and "isMeta" not in out[4]
    print("test_nonfirst_system_becomes_is_wire_user OK")


def test_conversion_does_not_leak_ui_marker():
    """内部注入标记不能进入转换后的供应商消息。"""
    _skill_meta_user = {"role": "user", "content": "<skill body>", "isMeta": True}
    out = _convert(
        [{"role": "system", "content": "soul"}, {"role": "system", "content": "meta", "isMeta": True}], _LOCAL
    )
    assert set(out[1]) == {"role", "content"}
    assert out[1]["role"] == _skill_meta_user["role"]
    assert "isMeta" not in out[1]
    print("test_converted_shape_matches_invoke_skill_injection OK")


def test_multimodal_system_content_flattened_to_text():
    """list content 取 text block 拼接；非 text block（图片等）在 system 上不存在，忽略即可。"""
    out = _convert(
        [
            {"role": "system", "content": "soul"},
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "line1"},
                    {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
                    {"type": "text", "text": "line2"},
                ],
            },
        ],
        _LOCAL,
    )
    assert _is_wire_user(out[1]), out[1]
    assert out[1]["content"] == "line1\nline2", out[1]
    print("test_multimodal_system_content_flattened_to_text OK")


def test_no_leading_system_converts_all():
    """无 leading system（keep_idx=-1）：全部 system 转 user，结果 0 条 system。"""
    out = _convert(
        [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "meta-a"},
            {"role": "system", "content": "meta-b"},
        ],
        _LOCAL,
    )
    assert not any(m.get("role") == "system" for m in out), out
    assert all(_is_wire_user(m) for m in out[1:]), out
    print("test_no_leading_system_converts_all OK")


def test_non_dict_and_empty_inputs_survive():
    """脏输入不炸：非 dict 元素原样穿过；空 list / None 原样返回。"""
    assert _convert([], _LOCAL) == []
    assert _convert(None, _LOCAL) is None
    msgs = [
        {"role": "system", "content": "soul"},
        "junk",
        {"role": "system", "content": "meta"},
    ]
    out = _convert(msgs, _LOCAL)
    assert out[1] == "junk"
    assert _is_wire_user(out[2]), out[2]
    print("test_non_dict_and_empty_inputs_survive OK")


def test_flopslocal_prefix_and_owner_namespace_gated_in():
    """flopslocal/ 前缀与 owner 命名空间全 id 都要命中门控（market_id_of 剥 owner）。"""
    msgs = [{"role": "system", "content": "soul"}, {"role": "system", "content": "meta"}]
    for model in ("flops/qwen3.8", "flopslocal/qwen3.8", "steven:flopslocal/qwen3.8"):
        out = _convert(msgs, model)
        assert out is not msgs and _is_wire_user(out[1]), model
    print("test_flopslocal_prefix_and_owner_namespace_gated_in OK")


def test_strict_cloud_id_and_tolerant_qwen_channels():
    msgs = [{"role": "system", "content": "soul"}, {"role": "user", "content": "hi"},
            {"role": "system", "content": "metadata"}]
    for model in ("suanli-guochan/qwen/qwen3.8-27b", "owner:suanli-guochan/qwen/qwen3.8-27b"):
        out = _convert(msgs, model)
        assert out is not msgs and out[0] is msgs[0]
        assert _is_wire_user(out[2])
        assert msgs[2]["role"] == "system"
        assert _convert(out, model) is out
    for model in ("suanli/qwen/qwen3.7-max", "compshare/qwen3.7-max", "dashscope/qwen-plus",
                  "suanli-guochan/qwen/qwen3.8-27b-other"):
        assert _convert(msgs, model) is msgs


def test_provider_prefix_boundaries_and_tolerant_routes():
    from agent.llm_system import wire_prep
    assert wire_prep._NONFIRST_SYSTEM_INTOLERANT_PREFIXES == ("flops/", "flopslocal/")
    messages = [{"role": "system", "content": "head"}, {"role": "user", "content": "hi"},
                {"role": "system", "content": "meta"}, {"role": "user", "content": "again"}]
    for market in ("compshare/glm-5.3-flash", "compshare/deepseek-v4.1-flash-1017",
                   "compshare/qwen3.7-max", "suanli/z-ai/glm-5.3-flash", "suanli/moonshotai/kimi-k3",
                   "suanli/deepseek/deepseek-v4.1-flash-1017", "dashscope/qwen-plus",
                   "deepseek/deepseek-chat", "zhipu-coding/glm-5.3-flash",
                   "suanli-guochan/minimax/minimax-m2.5-awq", "suanli-guochan/mineru/mineru2.5-pro-2604-1.2b",
                   "flops-other/qwen"):
        assert _convert(messages, "owner:" + market) is messages
    for market in ("flops/any-model", "flopslocal/any-model"):
        converted = _convert(messages, "owner:" + market)
        assert converted is not messages
        assert converted[2]["role"] == "user" and "isMeta" not in converted[2]
    assert messages[2]["role"] == "system"


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
