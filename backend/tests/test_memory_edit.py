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

def test_unique_anchor_replaces_in_place():
    assert ok(LONG_TEXT, "偏好简体中文", "偏好中文") == LONG_TEXT.replace("偏好简体中文", "偏好中文")
    print("test_unique_anchor_replaces_in_place OK")


def test_ambiguous_anchor_is_refused_not_first_match():
    """出现多次就拒绝 —— 挑第一处会改错地方，而且改完看起来一切正常。"""
    err = refused("重复行\n重复行\n", "重复行", "改过的")
    assert "2 次" in err and "唯一" in err
    print("test_ambiguous_anchor_is_refused_not_first_match OK")


def test_missing_anchor_is_refused_with_a_next_step():
    """告诉它先读全文 —— 否则它只会换个措辞再猜一次。"""
    err = refused(LONG_TEXT, "并不存在的句子", "x")
    assert "memory_read_file" in err
    print("test_missing_anchor_is_refused_with_a_next_step OK")


def test_deleting_by_replacing_with_empty_is_allowed():
    """删一条记忆是正当操作 —— 记忆要能收缩，否则只会堆到撑满。"""
    assert "不喜欢啰嗦" not in ok(LONG_TEXT, "第三条：不喜欢啰嗦。\n", "")
    print("test_deleting_by_replacing_with_empty_is_allowed OK")


# ── 换行口径 ─────────────────────────────────────────────────────────────────

def test_crlf_anchor_matches_lf_storage():
    """模型把带 CRLF 的片段原样抄回来时，肉眼完全一致却匹配失败（已修）。

    库里的文本一律归一成 LF，old_string 此前不归一，于是报「未找到与 old_string
    完全一致的片段」—— 一句会让人怀疑自己眼睛的错误。
    """
    assert ok("第一行\r\n第二行\r\n", "第一行\r\n第二行", "X") == "X\n"
    assert ok("第一行\n第二行\n", "第一行\r\n第二行", "X") == "X\n"
    print("test_crlf_anchor_matches_lf_storage OK")


def test_written_content_is_normalized_too():
    """写回去的内容也归一 —— 否则库里混进 \\r，下次匹配又要栽同一个跟头。"""
    assert "\r" not in ok("", "", "甲\r\n乙")
    assert "\r" not in ok("头\n", END, "尾\r\n补")
    print("test_written_content_is_normalized_too OK")


# ── 保留字 ───────────────────────────────────────────────────────────────────

def test_end_appends_with_exactly_one_newline():
    assert ok("已有内容", END, "新增") == "已有内容\n新增"
    assert ok("已有内容\n", END, "新增") == "已有内容\n新增"      # 不产生空行
    assert ok("", END, "新增") == "新增"
    assert ok("   \n  ", END, "新增") == "新增"                   # 只有空白视同空文件
    print("test_end_appends_with_exactly_one_newline OK")


def test_all_replaces_everything():
    assert ok(LONG_TEXT, ALL, "全新内容") == "全新内容"
    print("test_all_replaces_everything OK")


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


def test_reserved_words_still_work_when_unambiguous():
    """撞车才拒 —— 正文里没有这个字面量时，保留字语义照常。"""
    assert ok(LONG_TEXT, ALL, "新的") == "新的"
    assert ok(LONG_TEXT, END, "追加").endswith("追加")
    print("test_reserved_words_still_work_when_unambiguous OK")


# ── 空 old_string ────────────────────────────────────────────────────────────

def test_empty_anchor_only_writes_into_an_empty_file():
    """空锚点是「首次写入」，不是「随便写」—— 允许它覆盖非空文件就等于无声全删。"""
    assert ok("", "", "首次内容") == "首次内容"
    assert ok("  \n ", "", "首次内容") == "首次内容"
    err = refused(LONG_TEXT, "", "覆盖")
    assert "空" in err
    print("test_empty_anchor_only_writes_into_an_empty_file OK")


def test_non_string_arguments_do_not_crash():
    """参数由模型生成，什么形状都可能来。"""
    for bad in [None, 42, {"a": 1}, ["x"]]:
        edit(LONG_TEXT, bad, "x")
        edit(LONG_TEXT, "第二条：偏好简体中文。\n", bad)
        edit(bad, "x", "y")
    print("test_non_string_arguments_do_not_crash OK")


# ── 目标层解析 ───────────────────────────────────────────────────────────────

def test_each_layer_maps_to_its_own_key():
    """三层各自独立 —— 映射错了就是把今天的琐事写进了长期记忆主干。"""
    day, _, dl = resolve("a1", "2026-07-22", "day")
    recent, _, rl = resolve("a1", "2026-07-22", "recent")
    long_, _, ll = resolve("a1", "2026-07-22", "long")
    assert day == "a1/memory/2026-07-22.md" and dl == "memory_day"
    assert recent == "a1/MEMORY_RECENT.md" and rl == "memory_recent"
    assert long_ == "a1/MEMORY.md" and ll == "memory_long"
    assert len({day, recent, long_}) == 3
    print("test_each_layer_maps_to_its_own_key OK")


def test_layers_have_descending_capacity():
    """长期 ≥ 近期 ≥ 当日：越持久的层容量越大，否则主干会最先撑满。"""
    caps = [resolve("a", "d", t)[1] for t in ("long", "recent", "day")]
    assert caps[0] >= caps[1] and all(c > 0 for c in caps), caps
    print("test_layers_have_descending_capacity OK")


def test_unknown_target_resolves_to_nothing():
    """认不出的 target 必须返回空路径 —— 否则会拼出一个谁也没料到的 key 并写进去。"""
    for bad in ["", "  ", "LONG_TERM", "memory", "../../etc", None]:
        assert resolve("a1", "2026-07-22", bad)[0] is None, bad
    print("test_unknown_target_resolves_to_nothing OK")


def test_target_is_case_and_space_insensitive():
    assert resolve("a1", "d", " Long ")[0] == resolve("a1", "d", "long")[0]
    print("test_target_is_case_and_space_insensitive OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} MEMORY-EDIT TESTS PASSED")
