"""本地命令构造单测 —— 按能力裁剪工具 schema、平台差异、后台化判定。

裁剪不只是体验问题：**留着模型看得见的字段，它就会去用**，然后拿到一个执行端
根本不认的参数 —— 表现为一次莫名其妙的失败，而模型并不知道自己错在哪。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.local_exec_command import (  # noqa: E402
    _LOCAL_EXEC_CONDA_CAPABILITY as CONDA,
    _LOCAL_EXEC_WSL_CAPABILITY as WSL,
    _executor_effective_timeout_seconds_local_exec as timeout_of,
    _project_local_exec_command_tool_for_caps as project,
    _server_local_exec_invokes_cmd_exe as invokes_cmd,
    _server_local_exec_self_daemonizes as self_daemonizes,
)


def tool_with(*fields):
    return {
        "type": "function",
        "function": {
            "name": "local_exec_command",
            "description": "跑命令。conda: 用 conda_env 指定环境。WSL: 用 use_wsl 切换。",
            "parameters": {"type": "object", "properties": {f: {"type": "string"} for f in fields}},
        },
    }


def props(tool):
    return set(tool["function"]["parameters"]["properties"])


# ── 按能力裁剪 ───────────────────────────────────────────────────────────────

def test_conda_fields_removed_when_unsupported():
    out = project(tool_with("command", "conda_env", "conda_prefix", "venv"), [WSL])
    assert "conda_env" not in props(out) and "conda_prefix" not in props(out)
    assert "venv" in props(out)          # venv 不依赖 conda，永远保留
    print("test_conda_fields_removed_when_unsupported OK")


def test_wsl_field_removed_when_unsupported():
    out = project(tool_with("command", "use_wsl"), [CONDA])
    assert "use_wsl" not in props(out)
    print("test_wsl_field_removed_when_unsupported OK")


def test_all_fields_kept_when_fully_capable():
    tool = tool_with("command", "conda_env", "use_wsl")
    out = project(tool, [CONDA, WSL])
    assert props(out) == props(tool)
    print("test_all_fields_kept_when_fully_capable OK")


def test_input_object_is_never_mutated():
    """裁剪必须返回副本 —— 工具定义是进程级共享的，就地改会污染其它会话。"""
    tool = tool_with("command", "conda_env", "use_wsl")
    before = props(tool)
    project(tool, [])
    assert props(tool) == before
    print("test_input_object_is_never_mutated OK")


def test_description_explains_why_a_field_is_absent():
    """裁掉字段的同时要在描述里说明原因 —— 否则模型只会疑惑「文档提过的参数呢」。"""
    out = project(tool_with("command", "use_wsl"), [])
    desc = out["function"]["description"]
    assert "use_wsl" in desc and ("未声明" in desc or "不暴露" in desc)
    print("test_description_explains_why_a_field_is_absent OK")


def test_projection_tolerates_odd_shapes():
    for bad in [{}, {"function": {}}, {"function": {"parameters": {}}}]:
        project(bad, [])          # 不该抛
    print("test_projection_tolerates_odd_shapes OK")


# ── 超时 ─────────────────────────────────────────────────────────────────────

def test_timeout_is_capped():
    assert timeout_of({"timeout_seconds": 10 ** 9}) <= 10 ** 6
    assert timeout_of({}) > 0                          # 没给也要有个默认
    print("test_timeout_is_capped OK")


def test_timeout_ignores_garbage():
    for bad in [{"timeout_seconds": "abc"}, {"timeout_seconds": None}, {"timeout_seconds": -5}]:
        assert timeout_of(bad) > 0
    print("test_timeout_ignores_garbage OK")


# ── 平台与后台化 ─────────────────────────────────────────────────────────────

def test_cmd_exe_invocation_detected():
    assert invokes_cmd("cmd /c dir") and invokes_cmd("CMD.EXE /K echo hi")
    assert not invokes_cmd("ls -la")
    print("test_cmd_exe_invocation_detected OK")


def test_quoted_text_is_data_not_command_structure():
    """引号里的内容是**数据**，不参与形态判断（本轮统一口径）。

    此前只有 self_daemonizes 做这个剥离，invokes_cmd 没做 —— 同一份命令，两个函数
    对「引号内算不算命令」给出相反的答案。误报的后果是某些 shell 包装决策偏保守。
    """
    assert not invokes_cmd("echo 'cmd /c'")
    assert not invokes_cmd('printf "run cmd /k here"')
    assert invokes_cmd("echo 'x' && cmd /c dir")   # 引号外的真调用仍然拦得住
    print("test_quoted_text_is_data_not_command_structure OK")


def test_self_daemonizing_detected():
    """命令自己脱离托管时要能认出来。

    后果很具体：外层 shell 立刻退出 → 任务卡 0 秒「完成」，真进程脱离登记表 ——
    面板看不到、停不掉、结束也不通知。
    """
    assert self_daemonizes("nohup sleep 100 &", background=False)
    assert self_daemonizes("setsid ./run.sh", background=False)
    assert self_daemonizes("./run.sh & disown", background=False)
    assert not self_daemonizes("sleep 100", background=False)
    print("test_self_daemonizing_detected OK")


def test_background_mode_is_stricter_not_looser():
    """声明了 background=true 时拦得**更严**：执行端已经托管，二次后台化纯粹有害。

    同步调用只拦「nohup/setsid 式的强后台化意图」；而 background 模式下连裸 `&`
    都拦 —— 直觉容易搞反（以为声明了后台就该放行），故单独钉住。
    """
    assert self_daemonizes("./run.sh &", background=True)          # 裸 & 也拦
    assert not self_daemonizes("./run.sh &", background=False)     # 同步调用则放行
    print("test_background_mode_is_stricter_not_looser OK")


def test_parallel_then_wait_is_allowed():
    """`a & b & wait` 是「并行后收口」—— 外层 shell 会等到全部结束，跟踪正确。"""
    assert not self_daemonizes("./a.sh & ./b.sh & wait", background=False)
    assert not self_daemonizes("./a.sh & ./b.sh & wait", background=True)
    print("test_parallel_then_wait_is_allowed OK")


def test_ampersand_inside_quotes_is_not_backgrounding():
    assert not self_daemonizes("echo 'a & b'", background=False)
    assert not self_daemonizes('grep "x && y" f', background=False)
    print("test_ampersand_inside_quotes_is_not_backgrounding OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} LOCAL-EXEC-COMMAND TESTS PASSED")
