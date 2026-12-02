"""记忆写入单测 —— 这是唯一一条会永久改写用户记忆、且没有人在环里的路径。

记忆管家是一个自主 LLM 循环：它读对话、决定记什么、直接落库，没有任何一步经过用户。
所以这里的失败不会被当场发现 —— 写坏了要等到很久以后，agent 表现得像忘了什么事、
或者记成了别的事，而原文早已不在。

测试因此围绕**改坏而不自知**展开，而不是围绕功能是否可用。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.memory_system.steward import (  # noqa: E402
    _MEMSTEW_OLD_APPEND_END as END,
    _MEMSTEW_OLD_REPLACE_ALL as ALL,
    _apply_exact_replace as edit,
    _resolve_memory_path as resolve,
)

LONG_TEXT = "第一条：用户在做 Flops。\n第二条：偏好简体中文。\n第三条：不喜欢啰嗦。\n"


def ok(cur, old, new):
    text, err = edit(cur, old, new)
    assert not err, f"意外失败: {err}"
    return text


def refused(cur, old, new):
    text, err = edit(cur, old, new)
    assert text is None and err, "本该拒绝却放行了"
    return err


# ── 唯一锚点 ─────────────────────────────────────────────────────────────────


def test_ambiguous_anchor_is_refused_not_first_match():
    """出现多次就拒绝 —— 挑第一处会改错地方，而且改完看起来一切正常。"""
    err = refused("重复行\n重复行\n", "重复行", "改过的")
    assert "2 次" in err and "唯一" in err
    print("test_ambiguous_anchor_is_refused_not_first_match OK")


# ── 换行口径 ─────────────────────────────────────────────────────────────────


# ── 保留字 ───────────────────────────────────────────────────────────────────


def test_reserved_word_colliding_with_real_content_is_refused():
    """本轮修的数据销毁 bug。

    文件里写着「规则: ALL 表示全部」，模型想改这个词，于是发 old_string="ALL"。
    按保留字语义就是「用 new_string 替换全文」—— 整层记忆当场消失，而且返回
    ok:true，模型不知道自己干了什么。不可恢复。

    拒绝的代价只是一次工具调用，且两条出路都写在错误信息里。
    """
    err = refused("规则: ALL 表示全部", ALL, "全部")
    assert "保留字" in err and "唯一匹配" in err and "全文" in err

    err2 = refused("流程到 END 为止", END, "结束")
    assert "保留字" in err2
    print("test_reserved_word_colliding_with_real_content_is_refused OK")


# ── 空 old_string ────────────────────────────────────────────────────────────

def test_empty_anchor_only_writes_into_an_empty_file():
    """空锚点是「首次写入」，不是「随便写」—— 允许它覆盖非空文件就等于无声全删。"""
    assert ok("", "", "首次内容") == "首次内容"
    assert ok("  \n ", "", "首次内容") == "首次内容"
    err = refused(LONG_TEXT, "", "覆盖")
    assert "空" in err
    print("test_empty_anchor_only_writes_into_an_empty_file OK")


# ── 目标层解析 ───────────────────────────────────────────────────────────────


def test_unknown_target_resolves_to_nothing():
    """认不出的 target 必须返回空路径 —— 否则会拼出一个谁也没料到的 key 并写进去。"""
    for bad in ["", "  ", "LONG_TERM", "memory", "../../etc", None]:
        assert resolve("a1", "2026-07-22", bad)[0] is None, bad
    print("test_unknown_target_resolves_to_nothing OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} MEMORY-EDIT TESTS PASSED")
