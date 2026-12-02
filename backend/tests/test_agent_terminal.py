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
from agent.tools.agent_terminal import (  # noqa: E402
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


CTRL_C = chr(3)
BACKSLASH = chr(92)


# ── keys 按键编码 ─────────────────────────────────────────────────────────────


# ── 字面量护栏 ────────────────────────────────────────────────────────────────


# ── P2：send 后「命令没提交」的续行提示符防呆 hint ─────────────────────────────


# ── 投影：帧的形态 ─────────────────────────────────────────────────────────────


# ── 投影：什么时候不投 ─────────────────────────────────────────────────────────


# ── close 反向同步：把终端 tab 从桶里摘掉 ──────────────────────────────────────


# ── 敏感扫描门 ────────────────────────────────────────────────────────────────


def test_reconcile_never_declares_dead_on_an_unreachable_device():
    """一次网络抖动就把用户的终端从索引里抹掉，是这条链路上最贵的错误。"""
    registered = [{"device_id": "d1", "term_id": "t1"}]
    for bad in (None, {}, {"ok": False, "error": "offline"}, "nonsense"):
        v = reconcile_agent_terminals(registered, {"d1": bad})
        assert v["dead"] == [], bad
        assert v["offline_devices"] == ["d1"], bad
        assert v["terminals"] == [], bad
    print("test_reconcile_never_declares_dead_on_an_unreachable_device OK")


def test_review_is_not_auto_approved_by_the_tmp_escape():
    """runner 在弹卡前还有一道 tmp/ 预放行（会带 __double_check_approved 直接重跑）。
    终端写入没有 cwd 可言，别让它意外落进「自动放行」那一侧。"""
    from agent.tools.sensitive.review import _should_skip_local_exec_sensitive_scan as skip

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
