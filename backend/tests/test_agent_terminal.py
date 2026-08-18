"""agent 自建终端的两件服务端事：Cocoder 投影，与写入前的敏感扫描门。

两条都属于「不出错时看不见、出错时很难看」的链路：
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

from llm_system.cocoder_layout import apply_cocoder_layout_after_terminal_open as apply_open  # noqa: E402
from tools.agent_terminal import (  # noqa: E402
    agent_terminal_key,
    build_terminal_send_review,
    forget_agent_terminal,
    is_agent_terminal,
    mark_agent_terminal,
    scan_terminal_input,
)

DEV = "dev_abc"
TERM = "a1b2c3d4e5f6a1b2c3d4e5f6"
TERM_KEY = f"term:{DEV}:{TERM}"
OPEN_OK = {"ok": True, "term_id": TERM, "device_id": DEV, "cwd": "/ws"}


class FakeRedis:
    """够用的假 Redis：本模块只用 set/exists/delete，且要能模拟「读写都炸」。"""

    def __init__(self, *, broken=False):
        self.store = {}
        self.broken = broken

    def set(self, key, value, ex=None):
        if self.broken:
            raise RuntimeError("redis down")
        self.store[key] = value
        return True

    def exists(self, key):
        if self.broken:
            raise RuntimeError("redis down")
        return 1 if key in self.store else 0

    def delete(self, key):
        if self.broken:
            raise RuntimeError("redis down")
        self.store.pop(key, None)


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
    from tools.sensitive_decision import extract_command_and_cwd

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
    from tools.sensitive_review import _should_skip_local_exec_sensitive_scan as skip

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
