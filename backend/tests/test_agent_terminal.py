"""agent 终端的三件服务端事：keys 按键编码 + 字面量护栏、Cocoder 投影、写入前的敏感扫描门。

都属于「不出错时看不见、出错时很难看」的链路：
- keys 拼错顺序/漏拼 → 往用户正在用的 shell 里敲错东西。这里连**拼接顺序**一起钉死。
- 投影发错形态（单模式 delta 而非整桶）→ 客户端会把用户的目录树收起、预览 tab 清掉，
  而且随后被客户端自己的整桶 persist 固化。所以这里死盯**帧的形态**。
- 扫描门错判成「用户终端」→ agent 自己造的通道上可以敲任意命令而不过审核；错判成
  「agent 终端」→ 用户自己开的终端里每敲一行都弹确认卡。所以两个方向都要测。

跑法（Flops 根目录）::

    python3 backend/tests/test_agent_terminal.py
"""
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
# 本测试只碰纯函数，但 import 链会经 conversation_system.store 拉起 database._sqlite，
# 那边的默认库路径是服务器上的 /home/ubuntu/database（本机不可写）。重定向到临时目录。
os.environ.setdefault("FLOPS_SQLITE_PATH", os.path.join(tempfile.gettempdir(), "flops-test-agent-terminal.sqlite"))

from agent.llm_system.cocoder_layout import (  # noqa: E402
    apply_cocoder_layout_after_terminal_close as apply_close,
    apply_cocoder_layout_after_terminal_open as apply_open,
)
from agent.tool_system.agent_terminal import (  # noqa: E402
    TERMINAL_KEYS,
    agent_terminal_conv_index_key,
    agent_terminal_key,
    build_terminal_send_review,
    combine_terminal_send_args,
    escape_literal_refusal,
    forget_agent_terminal,
    is_agent_terminal,
    is_escape_literal_only,
    list_conversation_agent_terminals,
    mark_agent_terminal,
    parse_agent_terminal_member,
    prune_conversation_agent_terminals,
    reconcile_agent_terminals,
    read_agent_terminal,
    scan_terminal_input,
    terminal_continuation_hint,
    unknown_terminal_keys,
)

DEV = "dev_abc"
TERM = "a1b2c3d4e5f6a1b2c3d4e5f6"
TERM_KEY = f"term:{DEV}:{TERM}"
OPEN_OK = {"ok": True, "term_id": TERM, "device_id": DEV, "cwd": "/ws"}


class FakeRedis:
    """够用的假 Redis：string 的 set/get/delete + set 的 sadd/srem/smembers/expire，
    且要能模拟「读写都炸」。"""

    def __init__(self, *, broken=False):
        self.store = {}
        self.sets = {}
        self.expires = {}
        self.broken = broken

    def _guard(self):
        if self.broken:
            raise RuntimeError("redis down")

    def set(self, key, value, ex=None):
        self._guard()
        self.store[key] = value
        return True

    def get(self, key):
        self._guard()
        return self.store.get(key)

    def exists(self, key):
        self._guard()
        return 1 if key in self.store else 0

    def delete(self, key):
        self._guard()
        self.store.pop(key, None)

    def sadd(self, key, *members):
        self._guard()
        s = self.sets.setdefault(key, set())
        before = len(s)
        s.update(members)
        return len(s) - before

    def srem(self, key, *members):
        self._guard()
        s = self.sets.get(key) or set()
        before = len(s)
        for m in members:
            s.discard(m)
        return before - len(s)

    def smembers(self, key):
        self._guard()
        return set(self.sets.get(key) or set())

    def expire(self, key, seconds):
        self._guard()
        self.expires[key] = seconds
        return True


def conv_with_cocoder(**cocoder):
    """带一个已打开的 cocoder 工作区的会话 meta（投影的前提）。"""
    slot = {"project_ids": [f"{DEV}:/ws"], "active_project_id": f"{DEV}:/ws"}
    slot.update(cocoder)
    return {"cowriter_layout": {"active_mode": "cowriter", "cocoder": slot, "cowriter": {"doc_ids": ["d1"]}}}


def apply(conv, *, args=None, result=None):
    """本模块的调用口径：不传 redis_client → _root_layout_base 退回内存 conv，落库静默失败。"""
    return apply_open(
        conv, "conv1", "local_terminal_open", args or {}, result or OPEN_OK, user_id="", redis_client=None
    )


CTRL_C = chr(3)
BACKSLASH = chr(92)


# ── keys 按键编码 ─────────────────────────────────────────────────────────────

def test_ctrl_c_becomes_one_real_byte():
    """这是整个改动的起点：keys 出来的必须是 1 字节 0x03，而不是任何字面文本。"""
    out = combine_terminal_send_args(None, ["ctrl_c"])
    assert out == CTRL_C
    assert len(out) == 1 and out.encode("utf-8") == b"\x03"
    print("test_ctrl_c_becomes_one_real_byte OK")


def test_key_bytes_match_what_xterm_sends():
    """与用户自己按键时走的字节保持一致（两条路进同一个 PTY，不该有两套编码）。"""
    assert TERMINAL_KEYS["ctrl_d"] == chr(4)
    assert TERMINAL_KEYS["ctrl_z"] == chr(26)
    assert TERMINAL_KEYS["esc"] == chr(27)
    assert TERMINAL_KEYS["tab"] == "\t"
    assert TERMINAL_KEYS["enter"] == "\r", "终端里回车是 CR 不是 LF"
    assert TERMINAL_KEYS["backspace"] == chr(127), "xterm 送 DEL(0x7f) 而不是 BS(0x08)"
    assert TERMINAL_KEYS["up"] == chr(27) + "[A"
    assert TERMINAL_KEYS["f1"] == chr(27) + "OP", "F1~F4 是 SS3"
    assert TERMINAL_KEYS["f5"] == chr(27) + "[15~", "F5 起是 CSI"
    print("test_key_bytes_match_what_xterm_sends OK")


def test_data_comes_before_keys():
    """拼接顺序：`输入文本 → 按键` 才是真实用法（敲完再回车 / 敲一半再 Tab 补全）。"""
    assert combine_terminal_send_args("git status", ["enter"]) == "git status\r"
    assert combine_terminal_send_args("cd /usr/lo", ["tab"]) == "cd /usr/lo\t"
    print("test_data_comes_before_keys OK")


def test_multiple_keys_are_sent_in_order():
    assert combine_terminal_send_args("", ["esc", "enter"]) == chr(27) + "\r"
    print("test_multiple_keys_are_sent_in_order OK")


def test_data_only_and_empty_cases():
    assert combine_terminal_send_args("ls\n", None) == "ls\n"
    assert combine_terminal_send_args(None, None) == ""
    assert combine_terminal_send_args("", []) == ""
    print("test_data_only_and_empty_cases OK")


def test_keys_accepts_a_bare_string_and_odd_casing():
    """模型偶尔会传字符串而不是数组、或大写 —— 认了比报错更有用。"""
    assert combine_terminal_send_args(None, "ctrl_c") == CTRL_C
    assert combine_terminal_send_args(None, [" Ctrl_C "]) == CTRL_C
    print("test_keys_accepts_a_bare_string_and_odd_casing OK")


def test_unknown_keys_are_reported_not_silently_dropped():
    """静默忽略等于静默漏按 —— 模型以为打断了，其实什么都没发生。"""
    assert unknown_terminal_keys(["ctrl_c", "ctrl_q", "meta_x"]) == ["ctrl_q", "meta_x"]
    assert unknown_terminal_keys(["ctrl_c"]) == []
    assert unknown_terminal_keys(None) == []
    print("test_unknown_keys_are_reported_not_silently_dropped OK")


def test_schema_enum_and_key_table_stay_in_sync():
    """两边任意一侧单独加键都会出事：schema 多了 → 模型按了个服务端不认的键当场报错；
    表里多了 → 模型压根不知道有这个键。"""
    from agent.tool_system.tool_defs import LOCAL_EXECUTOR_TOOLS

    fn = [t for t in LOCAL_EXECUTOR_TOOLS if t["function"]["name"] == "local_terminal_send"][0]["function"]
    enum = fn["parameters"]["properties"]["keys"]["items"]["enum"]
    assert sorted(enum) == sorted(TERMINAL_KEYS), "keys 枚举与 TERMINAL_KEYS 必须一一对应"
    assert fn["parameters"]["required"] == ["term_id"], "data 不再必填（可以只发 keys）"
    print("test_schema_enum_and_key_table_stay_in_sync OK")


def test_control_chars_do_not_break_the_sensitive_scan():
    """keys 拼进来的控制字符不是单词字符，规则里的 \\b 边界照常成立。"""
    combined = combine_terminal_send_args("rm -rf build\n", ["ctrl_c"])
    assert [r["id"] for r in scan_terminal_input(combined)] == ["rm_delete"]
    assert scan_terminal_input(combine_terminal_send_args(None, ["ctrl_c"])) == []
    print("test_control_chars_do_not_break_the_sensitive_scan OK")


# ── 字面量护栏 ────────────────────────────────────────────────────────────────

def test_escape_literal_is_detected():
    """用户实测到的两种坏形态：字面 \\x03（上游修成 03）与字面 \\u0003（6 个字符）。"""
    assert is_escape_literal_only(BACKSLASH + "x03") is True
    assert is_escape_literal_only(BACKSLASH + "u0003") is True
    assert is_escape_literal_only("  " + BACKSLASH + "x03  ") is True, "去空白后再判"
    assert is_escape_literal_only(BACKSLASH + "x03" + BACKSLASH + "x04") is True
    print("test_escape_literal_is_detected OK")


def test_legit_commands_containing_escapes_are_not_blocked():
    """只认整体匹配：误伤 printf/sed 这类合法命令等于随机拒绝服务。"""
    assert is_escape_literal_only("printf '" + BACKSLASH + "x41'") is False
    assert is_escape_literal_only("sed 's/" + BACKSLASH + "r//' f.txt") is False
    assert is_escape_literal_only("echo hi") is False
    assert is_escape_literal_only("") is False
    assert is_escape_literal_only(CTRL_C) is False, "真控制字符当然放行"
    print("test_legit_commands_containing_escapes_are_not_blocked OK")


def test_refusal_points_at_the_keys_parameter():
    """报错要能让模型当场改对，而不是只说「你错了」。"""
    r = escape_literal_refusal(BACKSLASH + "x03")
    assert r["ok"] is False
    assert r["blocked_reason"] == "escape_literal_not_control_char"
    assert "keys" in r["policy_hint"] and "ctrl_c" in r["policy_hint"]
    assert "ctrl_c" in r["supported_keys"]
    print("test_refusal_points_at_the_keys_parameter OK")


def test_keys_path_never_trips_the_guard():
    """走 keys 拼出来的是真控制字符，护栏不该拦它。"""
    combined = combine_terminal_send_args(None, ["ctrl_c"])
    assert is_escape_literal_only(combined) is False
    print("test_keys_path_never_trips_the_guard OK")


# ── P2：send 后「命令没提交」的续行提示符防呆 hint ─────────────────────────────

def test_continuation_hint_fires_on_psreadline_prompt():
    """末行是 PSReadLine 续行 `>> yarn dev` → 出 hint（这就是 Kiri 事故的现场特征）。"""
    ra = {"lines": ["", ">> yarn dev"]}
    hint = terminal_continuation_hint(ra)
    assert hint and "keys=[\"enter\"]" in hint and "0.2.27" in hint
    print("test_continuation_hint_fires_on_psreadline_prompt OK")


def test_continuation_hint_fires_on_bare_and_python_prompts():
    """裸 `>>`、Python 的 `>>> ` 也算「未提交/等输入」——一并命中。"""
    assert terminal_continuation_hint({"lines": [">>"]})
    assert terminal_continuation_hint({"lines": ["some output", ">>> "]})
    print("test_continuation_hint_fires_on_bare_and_python_prompts OK")


def test_continuation_hint_silent_on_normal_output():
    """正常输出（含恰好以 `>>` 开头但不是提示符、或普通提示符/命令回显）不误报。"""
    assert terminal_continuation_hint({"lines": ["PS C:\\Users\\shao>"]}) is None
    assert terminal_continuation_hint({"lines": [">>= 是某段代码输出"]}) is None  # `>>` 后非空白
    assert terminal_continuation_hint({"lines": ["done", ""]}) is None            # 末非空行是 done
    assert terminal_continuation_hint({"lines": []}) is None
    print("test_continuation_hint_silent_on_normal_output OK")


def test_continuation_hint_failsafe_on_bad_shapes():
    """read_after 结构不符一律返回 None，绝不抛。"""
    assert terminal_continuation_hint(None) is None
    assert terminal_continuation_hint({}) is None
    assert terminal_continuation_hint({"lines": "not-a-list"}) is None
    assert terminal_continuation_hint({"lines": [123, None]}) is None
    print("test_continuation_hint_failsafe_on_bad_shapes OK")


# ── 投影：帧的形态 ─────────────────────────────────────────────────────────────

def test_frame_is_a_whole_bucket_not_a_single_mode_delta():
    """必须发整桶（无 layout_mode）：单模式 delta 会抢焦点 + 漏字段清空用户状态。"""
    ev = apply(conv_with_cocoder())
    assert ev is not None
    assert ev["type"] == "cowriter_layout"
    assert "layout_mode" not in ev["layout"], "发成单模式 delta 会让客户端无条件切到 cocoder 并清掉缺省字段"
    assert ev["layout"]["cocoder"]["open_files"][0].startswith(TERM_KEY + "||")
    print("test_frame_is_a_whole_bucket_not_a_single_mode_delta OK")


def test_active_mode_is_left_alone():
    """不抢焦点：用户正在 cowriter 里写东西，开个终端不该把他的左栏掀了。"""
    ev = apply(conv_with_cocoder())
    assert ev["layout"]["active_mode"] == "cowriter"
    print("test_active_mode_is_left_alone OK")


def test_existing_user_state_is_carried_through():
    """整桶帧里必须原样带上用户已有的展开集合/预览 tab/文件 tab，少一样客户端就清一样。"""
    conv = conv_with_cocoder(
        open_files=[f"{DEV}:/ws/a.py"],
        active_file=f"{DEV}:/ws/a.py",
        preview_file=f"{DEV}:/ws/a.py",
        expanded_keys=[f"{DEV}:/ws/src"],
        safe_mode=True,
    )
    cc = apply(conv)["layout"]["cocoder"]
    assert cc["expanded_keys"] == [f"{DEV}:/ws/src"]
    assert cc["preview_file"] == f"{DEV}:/ws/a.py"
    assert cc["active_file"] == f"{DEV}:/ws/a.py", "active_file 是文件 tab 栏的状态，开终端不该动它"
    assert cc["safe_mode"] is True
    assert cc["open_files"][0] == f"{DEV}:/ws/a.py"  # 原有文件 tab 仍在，终端追加在后面
    print("test_existing_user_state_is_carried_through OK")


def test_active_term_points_at_the_new_terminal():
    ev = apply(conv_with_cocoder())
    assert ev["layout"]["cocoder"]["active_term"] == TERM_KEY, "active_term 存裸 key（不带 ||name）"
    print("test_active_term_points_at_the_new_terminal OK")


def test_terminal_gets_a_readable_name_and_numbering_continues():
    conv = conv_with_cocoder(open_files=[f"term:{DEV}:oldterm00||Agent 终端"])
    ev = apply(conv)
    assert ev["layout"]["cocoder"]["open_files"][-1] == f"{TERM_KEY}||Agent 终端 2"
    print("test_terminal_gets_a_readable_name_and_numbering_continues OK")


def test_seq_is_bumped_so_the_client_applies_it():
    conv = conv_with_cocoder()
    conv["cowriter_layout_seq"] = 7
    ev = apply(conv)
    assert ev["seq"] == 8, "seq 不涨客户端会按「旧帧」丢弃"
    assert conv["cowriter_layout_seq"] == 8
    print("test_seq_is_bumped_so_the_client_applies_it OK")


# ── 投影：什么时候不投 ─────────────────────────────────────────────────────────

def test_no_projection_without_an_open_workspace():
    """没有 root 时客户端会把 open_files 整个丢掉，推了也白推。"""
    assert apply({"cowriter_layout": {"active_mode": "default"}}) is None
    assert apply({"cowriter_layout": {"active_mode": "cocoder", "cocoder": {"project_ids": []}}}) is None
    print("test_no_projection_without_an_open_workspace OK")


def test_show_in_workspace_false_opts_out():
    assert apply(conv_with_cocoder(), args={"show_in_workspace": False}) is None
    # 不传 = 默认投影
    assert apply(conv_with_cocoder(), args={}) is not None
    print("test_show_in_workspace_false_opts_out OK")


def test_failed_or_foreign_tool_results_are_ignored():
    assert apply(conv_with_cocoder(), result={"ok": False, "error": "boom"}) is None
    assert apply(conv_with_cocoder(), result={"ok": True, "device_id": DEV}) is None  # 没 term_id
    assert apply(conv_with_cocoder(), result={"ok": True, "term_id": TERM}) is None   # 没 device_id
    assert apply_open(conv_with_cocoder(), "c", "local_exec_command", {}, OPEN_OK) is None
    print("test_failed_or_foreign_tool_results_are_ignored OK")


def test_replay_does_not_duplicate_the_tab():
    """同一个终端再投一次（重试/重放）不该出现两个 tab，也不该白发一帧。"""
    conv = conv_with_cocoder(open_files=[f"{TERM_KEY}||Agent 终端"])
    assert apply(conv) is None
    print("test_replay_does_not_duplicate_the_tab OK")


# ── close 反向同步：把终端 tab 从桶里摘掉 ──────────────────────────────────────

def close_apply(conv, *, args=None, result=None):
    return apply_close(
        conv, "conv1", "local_terminal_close", args or {},
        result if result is not None else {"ok": True, "term_id": TERM, "device_id": DEV},
        user_id="", redis_client=None,
    )


def test_close_removes_the_terminal_tab():
    conv = conv_with_cocoder(
        open_files=[f"{DEV}:/ws/a.py", f"{TERM_KEY}||Agent 终端"],
        active_file=f"{DEV}:/ws/a.py",
        active_term=TERM_KEY,
    )
    ev = close_apply(conv)
    cc = ev["layout"]["cocoder"]
    assert cc["open_files"] == [f"{DEV}:/ws/a.py"], "终端条目被摘掉，文件 tab 原样保留"
    assert cc["active_term"] is None, "激活项跟着清掉"
    assert "layout_mode" not in ev["layout"], "同投影：发整桶，不发单模式 delta"
    assert ev["layout"]["active_mode"] == "cowriter", "关个终端不该把用户的左栏切走"
    print("test_close_removes_the_terminal_tab OK")


def test_close_repoints_active_term_to_a_survivor():
    other = f"term:{DEV}:ffff0000ffff0000ffff0000"
    conv = conv_with_cocoder(
        open_files=[f"{TERM_KEY}||Agent 终端", f"{other}||Agent 终端 2"],
        active_term=TERM_KEY,
    )
    cc = close_apply(conv)["layout"]["cocoder"]
    assert cc["active_term"] == other, "激活项退到剩下的第一个终端"
    print("test_close_repoints_active_term_to_a_survivor OK")


def test_close_only_touches_the_exact_terminal():
    """摘 tab 是减法，判据要严：同设备的别的终端、同 id 的别的设备都不能误伤。"""
    same_dev_other = f"term:{DEV}:0000111122223333aaaabbbb"
    other_dev_same_id = f"term:dev_other:{TERM}"
    conv = conv_with_cocoder(open_files=[f"{same_dev_other}||x", f"{other_dev_same_id}||y", f"{TERM_KEY}||z"])
    cc = close_apply(conv)["layout"]["cocoder"]
    assert cc["open_files"] == [f"{same_dev_other}||x", f"{other_dev_same_id}||y"]
    print("test_close_only_touches_the_exact_terminal OK")


def test_close_of_an_unprojected_terminal_is_a_noop():
    """agent 自己开的没投影过的终端（或用户已手动关掉的）→ 不白发一帧 SSE。"""
    assert close_apply(conv_with_cocoder(open_files=[f"{DEV}:/ws/a.py"])) is None
    assert close_apply({"cowriter_layout": {"active_mode": "default"}}) is None
    print("test_close_of_an_unprojected_terminal_is_a_noop OK")


def test_close_ignores_failures_and_foreign_tools():
    assert close_apply(conv_with_cocoder(open_files=[f"{TERM_KEY}||x"]), result={"ok": False}) is None
    assert apply_close(
        conv_with_cocoder(open_files=[f"{TERM_KEY}||x"]), "conv1", "local_terminal_open", {},
        {"ok": True, "term_id": TERM, "device_id": DEV},
    ) is None
    print("test_close_ignores_failures_and_foreign_tools OK")


# ── 敏感扫描门 ────────────────────────────────────────────────────────────────

def test_mark_and_read_back_is_scoped_by_device():
    """同一个 term_id 在不同执行端上是不同的终端，key 必须带 device_id。"""
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM)
    assert is_agent_terminal(r, "u1", DEV, TERM) is True
    assert is_agent_terminal(r, "u1", "other_dev", TERM) is False
    assert is_agent_terminal(r, "u2", DEV, TERM) is False
    assert agent_terminal_key("u1", DEV, TERM) == f"agent_terminal:u1:{DEV}:{TERM}"
    print("test_mark_and_read_back_is_scoped_by_device OK")


def test_marker_records_the_owning_conversation():
    """归属只能记在这里：执行端 session 不知道自己属于哪个对话，布局桶那份会被关工作区清掉。"""
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM, conversation_id="conv1")
    rec = read_agent_terminal(r, "u1", DEV, TERM)
    assert rec["conversation_id"] == "conv1"
    assert rec["device_id"] == DEV
    assert isinstance(rec["opened_at"], int)
    print("test_marker_records_the_owning_conversation OK")


def test_legacy_marker_still_counts_as_an_agent_terminal():
    """本次改动之前开的终端标记里是 "1"，不能被判成「不是 agent 终端」——
    那会让那些终端的写入审核当场失效。"""
    r = FakeRedis()
    r.set(agent_terminal_key("u1", DEV, TERM), "1")
    assert read_agent_terminal(r, "u1", DEV, TERM) == {}, "旧格式 = 存在但归属未知"
    assert is_agent_terminal(r, "u1", DEV, TERM) is True
    print("test_legacy_marker_still_counts_as_an_agent_terminal OK")


def test_conversation_index_lists_only_its_own_terminals():
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, "t1", conversation_id="conv1")
    mark_agent_terminal(r, "u1", "dev_other", "t2", conversation_id="conv1")
    mark_agent_terminal(r, "u1", DEV, "t3", conversation_id="conv2")
    got = list_conversation_agent_terminals(r, "u1", "conv1")
    assert got == [{"device_id": DEV, "term_id": "t1"}, {"device_id": "dev_other", "term_id": "t2"}]
    assert list_conversation_agent_terminals(r, "u1", "conv2") == [{"device_id": DEV, "term_id": "t3"}]
    assert list_conversation_agent_terminals(r, "u2", "conv1") == [], "索引 key 带 user_id，跨用户查不到"
    print("test_conversation_index_lists_only_its_own_terminals OK")


def test_index_key_gets_a_ttl():
    """索引是派生缓存，过期顶多少接回一个终端，不该永久堆在 Redis 里。"""
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM, conversation_id="conv1")
    assert r.expires.get(agent_terminal_conv_index_key("u1", "conv1")) > 0
    print("test_index_key_gets_a_ttl OK")


def test_close_removes_from_both_marker_and_index():
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM, conversation_id="conv1")
    forget_agent_terminal(r, "u1", DEV, TERM)   # 不传 cid：应从标记里读出归属再摘
    assert is_agent_terminal(r, "u1", DEV, TERM) is False
    assert list_conversation_agent_terminals(r, "u1", "conv1") == []
    print("test_close_removes_from_both_marker_and_index OK")


def test_close_from_another_conversation_still_removes_the_right_index_entry():
    """agent 可以在别的对话里按 term_id 关终端 —— 拿当下对话去摘会摘错索引。"""
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM, conversation_id="conv1")
    forget_agent_terminal(r, "u1", DEV, TERM, conversation_id="")   # 调用方在 conv2 里，没传
    assert list_conversation_agent_terminals(r, "u1", "conv1") == []
    print("test_close_from_another_conversation_still_removes_the_right_index_entry OK")


def test_prune_drops_only_what_it_is_told_to():
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, "t1", conversation_id="conv1")
    mark_agent_terminal(r, "u1", DEV, "t2", conversation_id="conv1")
    n = prune_conversation_agent_terminals(r, "u1", "conv1", [{"device_id": DEV, "term_id": "t1"}])
    assert n == 1
    assert list_conversation_agent_terminals(r, "u1", "conv1") == [{"device_id": DEV, "term_id": "t2"}]
    assert prune_conversation_agent_terminals(r, "u1", "conv1", []) == 0, "空列表不该发 srem"
    print("test_prune_drops_only_what_it_is_told_to OK")


def test_member_encoding_round_trips():
    assert parse_agent_terminal_member(f"{DEV}:{TERM}") == (DEV, TERM)
    assert parse_agent_terminal_member(b"dev_x:abc") == ("dev_x", "abc")
    for bad in ("", ":abc", "dev_x:", "noseparator"):
        assert parse_agent_terminal_member(bad) is None, bad
    print("test_member_encoding_round_trips OK")


def test_index_writes_fail_open_when_redis_is_down():
    r = FakeRedis(broken=True)
    assert mark_agent_terminal(r, "u1", DEV, TERM, conversation_id="conv1") is False
    assert list_conversation_agent_terminals(r, "u1", "conv1") == []
    assert prune_conversation_agent_terminals(r, "u1", "conv1", [{"device_id": DEV, "term_id": TERM}]) == 0
    forget_agent_terminal(r, "u1", DEV, TERM)  # 不抛
    print("test_index_writes_fail_open_when_redis_is_down OK")


def test_reconcile_splits_live_dead_and_unknown():
    registered = [
        {"device_id": "d1", "term_id": "alive1"},
        {"device_id": "d1", "term_id": "gone1"},
        {"device_id": "d2", "term_id": "whatever"},   # d2 离线 → 状态未知
    ]
    listings = {
        "d1": {
            "ok": True,
            "terminals": [
                {"term_id": "alive1", "alive": True, "origin": "agent", "cwd": "/ws",
                 "buffered_bytes": 521, "total_lines": 12, "attached": False},
            ],
        },
        "d2": None,
    }
    v = reconcile_agent_terminals(registered, listings)
    assert [t["term_id"] for t in v["terminals"]] == ["alive1"]
    assert v["terminals"][0]["cwd"] == "/ws" and v["terminals"][0]["buffered_bytes"] == 521
    assert v["dead"] == [{"device_id": "d1", "term_id": "gone1"}]
    assert v["offline_devices"] == ["d2"]
    print("test_reconcile_splits_live_dead_and_unknown OK")


def test_reconcile_never_declares_dead_on_an_unreachable_device():
    """一次网络抖动就把用户的终端从索引里抹掉，是这条链路上最贵的错误。"""
    registered = [{"device_id": "d1", "term_id": "t1"}]
    for bad in (None, {}, {"ok": False, "error": "offline"}, "nonsense"):
        v = reconcile_agent_terminals(registered, {"d1": bad})
        assert v["dead"] == [], bad
        assert v["offline_devices"] == ["d1"], bad
        assert v["terminals"] == [], bad
    print("test_reconcile_never_declares_dead_on_an_unreachable_device OK")


def test_reconcile_skips_sessions_the_executor_says_are_the_users():
    """term_id 被用户终端复用的极端情况：不接回，但也不判死（说不准就别删）。"""
    v = reconcile_agent_terminals(
        [{"device_id": "d1", "term_id": "t1"}],
        {"d1": {"ok": True, "terminals": [{"term_id": "t1", "alive": True, "origin": "user"}]}},
    )
    assert v["terminals"] == [] and v["dead"] == []
    print("test_reconcile_skips_sessions_the_executor_says_are_the_users OK")


def test_reconcile_trusts_the_index_when_origin_is_absent():
    """老执行端不上报 origin —— 索引本来就是归属的事实源，缺省按它认。"""
    v = reconcile_agent_terminals(
        [{"device_id": "d1", "term_id": "t1"}],
        {"d1": {"ok": True, "terminals": [{"term_id": "t1", "alive": True}]}},
    )
    assert [t["term_id"] for t in v["terminals"]] == ["t1"]
    print("test_reconcile_trusts_the_index_when_origin_is_absent OK")


def test_reconcile_treats_exited_sessions_as_dead():
    v = reconcile_agent_terminals(
        [{"device_id": "d1", "term_id": "t1"}],
        {"d1": {"ok": True, "terminals": [{"term_id": "t1", "alive": False, "origin": "agent"}]}},
    )
    assert v["dead"] == [{"device_id": "d1", "term_id": "t1"}]
    print("test_reconcile_treats_exited_sessions_as_dead OK")


def test_unmarked_terminal_is_treated_as_the_users_own():
    """用户自己开的终端维持现状：不扫，免得 REPL 里每敲一行都弹确认卡。"""
    assert is_agent_terminal(FakeRedis(), "u1", DEV, TERM) is False
    print("test_unmarked_terminal_is_treated_as_the_users_own OK")


def test_close_clears_the_mark():
    r = FakeRedis()
    mark_agent_terminal(r, "u1", DEV, TERM)
    forget_agent_terminal(r, "u1", DEV, TERM)
    assert is_agent_terminal(r, "u1", DEV, TERM) is False
    print("test_close_clears_the_mark OK")


def test_broken_redis_fails_open_without_raising():
    """Redis 挂了不能让开终端/写入直接炸；最坏退回改动前的行为（本来就不扫）。"""
    r = FakeRedis(broken=True)
    assert mark_agent_terminal(r, "u1", DEV, TERM) is False
    assert is_agent_terminal(r, "u1", DEV, TERM) is False
    forget_agent_terminal(r, "u1", DEV, TERM)  # 不抛
    print("test_broken_redis_fails_open_without_raising OK")


def test_scan_catches_destructive_keystrokes_and_ignores_ordinary_ones():
    assert scan_terminal_input("rm -rf build\n"), "rm 必须被扫出来"
    assert scan_terminal_input("sudo systemctl restart nginx\n")
    assert not scan_terminal_input("print(1 + 1)\n")
    assert not scan_terminal_input("\x03"), "Ctrl+C 不是危险命令，别弹确认卡"
    print("test_scan_catches_destructive_keystrokes_and_ignores_ordinary_ones OK")


def test_review_payload_matches_the_shape_the_runner_expects():
    """runner 认 requires_double_check + matched_rules，确认卡读 command/cwd。"""
    from agent.tool_system.sensitive.decision import extract_command_and_cwd

    payload = build_terminal_send_review("rm -rf /\n", scan_terminal_input("rm -rf /\n"))
    assert payload["requires_double_check"] is True
    assert payload["decision"] == "need_confirm_after_warning"
    assert payload["matched_rules"]
    command, cwd = extract_command_and_cwd(payload, {})
    assert command == "rm -rf /"
    assert cwd == ""
    print("test_review_payload_matches_the_shape_the_runner_expects OK")


def test_review_is_not_auto_approved_by_the_tmp_escape():
    """runner 在弹卡前还有一道 tmp/ 预放行（会带 __double_check_approved 直接重跑）。
    终端写入没有 cwd 可言，别让它意外落进「自动放行」那一侧。"""
    from agent.tool_system.sensitive.review import _should_skip_local_exec_sensitive_scan as skip

    payload = build_terminal_send_review("rm -rf build\n", scan_terminal_input("rm -rf build\n"))
    assert skip(payload["cwd"], payload["command"], "/ws") is False
    assert skip(payload["cwd"], payload["command"], "") is False
    # 反面：目标确实只落在工作区 tmp/ 下时，与 local_exec_command 同款放行（口径一致，不另立规矩）
    assert skip("", "rm -rf /ws/tmp/build\n", "/ws") is True
    print("test_review_is_not_auto_approved_by_the_tmp_escape OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} AGENT-TERMINAL TESTS PASSED")
