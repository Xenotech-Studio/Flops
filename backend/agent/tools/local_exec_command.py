"""本地执行命令的构造 —— 环境包装、平台差异、后台化判定。

从 ``tools/sensitive_review.py`` 搬出。这 145 行原本住在安全审核模块里，
但它跟「这条命令危不危险」毫无关系，管的是**怎么把命令构造出来**：

* conda / venv 环境包装（``conda run`` 前缀、LD 兼容处理）
* 平台差异（执行端是 Windows 还是 POSIX、WSL、``cmd.exe /c``）
* 后台化判定（命令是否自己 ``nohup``/``&``/``setsid`` 脱离了托管）
* 环境参数校验（conda 名与路径的注入防护）
* **按能力裁剪工具 schema** —— 执行端不支持 conda/WSL 时，把对应字段从工具定义里
  摘掉。这不只是体验问题：留着模型看得见的字段，它就会去用，然后拿到一个执行端
  根本不认的参数
* 超时上限的实际取值

它与安全审核唯一的交集是二者都处理「本地命令」这个对象 —— 但一个关心
**怎么跑**，一个关心**该不该跑**。放在一起只会让两边都难以单独理解与复用。
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

# 本地工具超时策略（与 FlopsDesktop python_core 执行端一致）：
# - TOOL_TIMEOUT_CAP_SECONDS：全链路硬上限（24h，近似「不超时」）。
# - LLM 仅在字段缺省时被注入 TOOL_TIMEOUT_LLM_DEFAULT_SECONDS。
# - 服务端等待 WS、执行端子进程：参数缺省一律按「未提供 = 一天」处理，
#   不再使用 120/300 这类短 fallback —— 长任务被短超时砍掉是过去的一类事故源。
TOOL_TIMEOUT_CAP_SECONDS = 86400
TOOL_TIMEOUT_LLM_DEFAULT_SECONDS = 3600


_LOCAL_EXEC_CMD_EXE_SWITCH_RE = re.compile(r"(?i)\bcmd(?:\.exe)?\s+/[ck]\b")

_LOCAL_EXEC_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"]*\"")


def _strip_quoted_spans(command: str) -> str:
    """剥掉引号内的内容再做形态判断 —— 引号里的是**数据**，不是命令结构。

    `echo 'cmd /c'` 里的 `cmd /c` 是要打印的字符串，`curl 'a?x=1&y=2'` 里的 `&` 是
    URL 参数分隔符。两者都不该被当成 shell 语义。

    这个剥离此前只有 self_daemonizes 用，invokes_cmd 没用 —— 同一份命令，两个函数
    对「引号内算不算命令」给出相反的答案。
    """
    return _LOCAL_EXEC_QUOTED_SPAN_RE.sub("", command or "")


def _server_local_exec_invokes_cmd_exe(command: str) -> bool:
    """执行端在 Windows 上以 PowerShell 承载；cmd /c|/k 易引号错位。与执行端策略一致，在云端先拦。"""
    return bool(_LOCAL_EXEC_CMD_EXE_SWITCH_RE.search(_strip_quoted_spans(command)))

_LOCAL_EXEC_AMP_CONTROL_RE = re.compile(r"(?<![&|<>])&(?![&>])")

def _server_local_exec_self_daemonizes(command: str, background: bool) -> bool:
    """检测命令把真实工作进程甩到后台自我脱管（`nohup ... &` / `setsid` / 裸 `&`）。

    这种写法下被跟踪的外层 shell 立刻退出（任务卡 0 秒"完成"），真进程脱离
    bg_task_registry——任务面板看不到、local_task_stop 停不掉、结束也无通知。
    仅适用 Unix shell 语义（Windows PowerShell 的 `&` 是调用运算符，调用方需先排除）。

    - 引号内的 `&`（如 curl URL 参数）已剥除，不误伤；
    - `a & b & wait` 是"并行后收口"，外层 shell 会等到全部结束、跟踪正确，放行；
    - background=true：任何脱管形态都拦（执行端已托管，二次后台化纯粹有害）；
    - 同步调用：仅拦 nohup/setsid/disown 配合的强后台化意图（应改用 background=true）。
    """
    c = _strip_quoted_spans(command)
    if re.search(r"\bwait\b", c):
        return False
    has_amp = bool(_LOCAL_EXEC_AMP_CONTROL_RE.search(c))
    has_daemon_tool = bool(re.search(r"\bsetsid\b|\bdisown\b", c))
    if background:
        return has_amp or has_daemon_tool
    return has_daemon_tool or (bool(re.search(r"\bnohup\b", c)) and has_amp)

def _detect_executor_os_kind(executor_data: Optional[Dict[str, Any]]) -> str:
    """从 executor_data.device_name 的默认前缀粗略识别 OS：'windows' / 'unix' / ''（未知）。

    FlopsDesktop 默认取 f"{platform.system()}-{hostname}"，即 Windows- / Darwin- / Linux- 前缀。
    用户若手改 device_name 则可能丢失前缀，此时按未知处理，venv 分支会按 Unix 语法回退。
    """
    name = str((executor_data or {}).get("device_name") or "").strip()
    low = name.lower()
    if low.startswith("windows-") or low.startswith("windows_") or low == "windows":
        return "windows"
    if (
        low.startswith("darwin-")
        or low.startswith("darwin_")
        or low.startswith("linux-")
        or low.startswith("linux_")
        or low.startswith("mac-")
        or low.startswith("macos-")
        or low.startswith("freebsd-")
    ):
        return "unix"
    return ""

def _shell_quote_posix(s: str) -> str:
    """POSIX 单引号转义，保证含空格/特殊字符的路径在 sh 里被当作一个参数。"""
    return "'" + str(s).replace("'", "'\"'\"'") + "'"

_LOCAL_EXEC_CONDA_RUN_LD_SH_PREFIX = (
    'export LD_LIBRARY_PATH="${CONDA_PREFIX}/lib:${LD_LIBRARY_PATH:-}"; '
    'for d in "${CONDA_PREFIX}"/lib/python*/site-packages/torch/lib; do '
    '[ -d "$d" ] && export LD_LIBRARY_PATH="$d:${LD_LIBRARY_PATH}"; '
    "done; "
)

def _wrap_conda_run_env_profile_for_executor(
    *,
    conda_flag: str,
    raw_cmd: str,
    executor_data: Optional[Dict[str, Any]],
) -> str:
    """构造 `conda run ...` 整段。Windows 保持原样；非 Windows 在 conda 环境内先设置 LD_LIBRARY_PATH 再执行 raw_cmd。"""
    base = f"conda run {conda_flag} --no-capture-output "
    if _detect_executor_os_kind(executor_data) == "windows":
        return f"{base}{raw_cmd}"
    inner = _LOCAL_EXEC_CONDA_RUN_LD_SH_PREFIX + (raw_cmd or "").strip()
    return f"{base}bash -c {shlex.quote(inner)}"

_LOCAL_EXEC_ENV_PROFILE_KEYS = ("conda_env", "conda_prefix", "venv")

_LOCAL_EXEC_ENV_PROFILE_CAPABILITY = "executor.command.env_profile"

_LOCAL_EXEC_CONDA_CAPABILITY = "executor.command.conda"

_LOCAL_EXEC_WSL_CAPABILITY = "executor.command.wsl"

_LOCAL_EXEC_ENV_PROFILE_CONDA_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]+$")

_LOCAL_EXEC_ENV_PROFILE_PATH_FORBIDDEN_RE = re.compile(r'[`$"\n\r\x00]')

def _validate_local_exec_env_profile_args(args: Dict[str, Any]) -> Optional[str]:
    """返回错误描述；无错误返回 None。与执行端 `_validate_local_exec_env_profile` 规则严格一致。

    校验在两条路径（透传 / 服务端包装）之前执行，保证统一的安全策略；执行端同样做一遍（纵深防御）。
    """
    selected: List[Tuple[str, str]] = []
    for key in _LOCAL_EXEC_ENV_PROFILE_KEYS:
        v = str(args.get(key) or "").strip()
        if v:
            selected.append((key, v))
    if not selected:
        return None
    if len(selected) > 1:
        names = ", ".join(k for k, _ in selected)
        return (
            f"local_exec_command env profile 参数互斥，只能在 conda_env / conda_prefix / venv 三者中择一；"
            f"当前同时提供了: {names}。"
        )
    key, val = selected[0]
    if key == "conda_env":
        if not _LOCAL_EXEC_ENV_PROFILE_CONDA_NAME_RE.match(val):
            return (
                "conda_env 必须仅包含字母、数字、点、下划线、连字符（匹配 ^[A-Za-z0-9._-]+$）；"
                "其它字符可能被 shell 解释导致注入风险。"
            )
    else:
        if _LOCAL_EXEC_ENV_PROFILE_PATH_FORBIDDEN_RE.search(val):
            return (
                f"{key} 路径包含禁止字符（反引号、$、双引号、换行、NUL）；"
                "请改用普通文件路径或不要包含可被 shell 解释的特殊字符。"
            )
    return None

def _executor_supports_env_profile(executor_caps: Optional[List[Any]]) -> bool:
    caps = executor_caps if isinstance(executor_caps, list) else []
    return _LOCAL_EXEC_ENV_PROFILE_CAPABILITY in caps

def _wrap_local_exec_command_with_env_profile(
    args: Dict[str, Any],
    executor_data: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Optional[str]]:
    """【旧版执行端降级路径】为 local_exec_command 注入 conda/venv 前缀，并剥离服务端私有字段。

    调用前必须已经通过 `_validate_local_exec_env_profile_args`；本函数不再重复做互斥/注入校验。
    - 未提供三者时直接原样返回（仍会 pop 掉空字段以保持 payload 干净）。
    - conda_env / conda_prefix 跨平台一致：以 `conda run ... --no-capture-output` 为基座。
      非 Windows 执行端会在子命令前注入与 `conda activate` 等价的 `LD_LIBRARY_PATH`（见 `_wrap_conda_run_env_profile_for_executor`）。
    - venv 需 OS 分歧：Unix `. <venv>/bin/activate && <cmd>`；Windows PowerShell `& <venv>\\Scripts\\Activate.ps1; if ($?) { <cmd> }`。
      OS 通过 executor_data.device_name 前缀识别；此路径仅在新 capability 不可用时使用。
    - 包装后的 command 仍会进入现有的敏感命令扫描与双检流程（避免被 env profile 绕过）。
    """
    out = dict(args or {})
    conda_env = str(out.pop("conda_env", "") or "").strip()
    conda_prefix = str(out.pop("conda_prefix", "") or "").strip()
    venv = str(out.pop("venv", "") or "").strip()

    if not (conda_env or conda_prefix or venv):
        return out, None

    raw_cmd = str(out.get("command") or "").strip()
    if not raw_cmd:
        return out, "local_exec_command: command 为空，无法套用 env profile。"

    if conda_env:
        out["command"] = _wrap_conda_run_env_profile_for_executor(
            conda_flag=f'-n "{conda_env}"',
            raw_cmd=raw_cmd,
            executor_data=executor_data,
        )
        return out, None
    if conda_prefix:
        out["command"] = _wrap_conda_run_env_profile_for_executor(
            conda_flag=f"-p {shlex.quote(conda_prefix)}",
            raw_cmd=raw_cmd,
            executor_data=executor_data,
        )
        return out, None

    os_kind = _detect_executor_os_kind(executor_data)
    if os_kind == "windows":
        # PowerShell 不支持 &&，这里用 `if ($?) { ... }` 串联，activate 失败则不跑后续命令
        activate = venv.rstrip("/\\") + "\\Scripts\\Activate.ps1"
        out["command"] = f'& "{activate}"; if ($?) {{ {raw_cmd} }}'
        return out, None
    # Unix：未知平台也按 Unix 处理（venv 使用场景大多为 Linux/macOS）
    activate = venv.rstrip("/\\") + "/bin/activate"
    out["command"] = f". {_shell_quote_posix(activate)} && {raw_cmd}"
    return out, None

def build_flops_local_exec_command_description(
    *,
    has_conda: bool = True,
    has_wsl: bool = True,
) -> str:
    """Flops 产品层 ``local_exec_command`` 描述的唯一真源（注册与按能力投影共用）。"""
    parts = [
        "Execute a shell command on the local executor. Suitable for git clone, installing dependencies, running "
        "build/test commands. Returns exit_code/stdout/stderr. When calling, output the description field (purpose "
        "description) first, then command and the other fields, so the UI can stream it. Optionally pass device_id to "
        "pick which device runs it. ",
    ]
    if has_conda:
        parts.append(
            "**To run a command inside a conda/venv environment, pass one of "
            "`conda_env`/`conda_prefix`/`venv` -- do not write `conda run` / `conda activate` into `command`** -- the "
            "server wraps it for you (see the basic tools package docs for how the three are chosen between, "
            "`LD_LIBRARY_PATH` injection, etc.). "
        )
    else:
        parts.append(
            "Optionally pass `venv` (path to a Python venv directory) so the server runs the command inside that "
            "virtual environment instead of writing `source activate` in `command` (no online executor currently "
            "reports conda support, so `conda_env`/`conda_prefix` are omitted). "
        )
    parts.append(
        "**`tmp/` is exempt from review**: if `cwd` is set to the workspace-relative "
        "path `tmp/` or a subpath under `tmp/`, sensitive operations like `rm`, `mv`, etc. are auto-approved without "
        "waiting for a user confirmation prompt -- suitable for build-artifact cleanup, temp-file operations, etc. "
    )
    if has_wsl:
        parts.append(
            "**Transparent WSL2 execution**: when the executor has the `executor.command.wsl` capability (Windows only, "
            "with a WSL distro installed), you can pass `use_wsl=true` to send the command into the default WSL2 "
            "distribution's bash instead of native PowerShell; suitable for cases where Linux tools like grep/sed/awk/curl "
            "are more convenient; Unix executors ignore this field. "
        )
    else:
        parts.append(
            "(No online executor currently reports `executor.command.wsl`, so `use_wsl` is omitted.) "
        )
    env_param_hint = "conda_env/venv" if has_conda else "venv"
    parts.append(
        "**Background mode**: passing `background=true` returns "
        "immediately with `{task_id, pid, log_path}`, and the process runs independently detached from the parent "
        "conversation (stdout/stderr merged into the log file); suitable for long-running tasks that don't naturally "
        "terminate such as visualization processes, dev servers, watchers -- **do not** use background mode for "
        "short one-off commands. When a background task process ends, its status is automatically reported to you via "
        "a system-marked message; use `local_read_file` to read log_path if you want to check output midway; use "
        "`local_task_stop(task_id)` to stop it; use `local_task_list` to see all currently running background tasks on "
        "this machine. timeout_seconds has no effect in background mode. **This tool's stdin is closed**: it cannot run "
        "any program that requires input (interactive prompts, passwords, REPLs, ssh sessions all fail outright or hang "
        "until timeout), **and it also retains no state across commands** (every call is a fresh process -- the "
        "previous command's `cd` / `export` / `conda activate` is gone by the next one, so the environment must be set "
        f"via the {env_param_hint} parameters rather than typing activate yourself). For these two needs, use "
        "`local_terminal_open` to open a real interactive terminal instead."
    )
    return "".join(parts)


def _project_local_exec_command_tool_for_caps(
    tool: Dict[str, Any],
    union_caps: List[str],
) -> Dict[str, Any]:
    """根据执行端能力并集，裁剪 local_exec_command 的工具 schema。

    多 cap 投影（按需移除字段）：
    - `executor.command.conda` 缺失 → 移除 `conda_env` / `conda_prefix`，描述里的 conda 段一并裁掉。
      venv 永远保留（不依赖 conda）。
    - `executor.command.wsl` 缺失 → 移除 `use_wsl`，描述里的 WSL 段一并裁掉。

    不会改动输入对象：仅当需要裁剪时返回 deepcopy。
    """
    try:
        fn: Dict[str, Any] = tool.get("function") or {}
        if fn.get("name") != "local_exec_command":
            return tool
    except Exception:
        return tool
    caps = union_caps or []
    has_conda = _LOCAL_EXEC_CONDA_CAPABILITY in caps
    has_wsl = _LOCAL_EXEC_WSL_CAPABILITY in caps
    if has_conda and has_wsl:
        return tool
    import copy as _copy

    cloned = _copy.deepcopy(tool)
    fn_clone: Dict[str, Any] = cloned.get("function") or {}
    params: Dict[str, Any] = fn_clone.get("parameters") or {}
    props: Dict[str, Any] = params.get("properties") or {}
    if not has_conda:
        for k in ("conda_env", "conda_prefix"):
            props.pop(k, None)
    if not has_wsl:
        props.pop("use_wsl", None)
    params["properties"] = props

    # 与注册期共用同一描述真源，避免投影后遗漏 tmp/ 豁免、后台模式或交互终端提示。
    fn_clone["description"] = build_flops_local_exec_command_description(
        has_conda=has_conda,
        has_wsl=has_wsl,
    )
    return cloned


def _executor_effective_timeout_seconds_local_exec(arguments: Dict[str, Any]) -> int:
    """与 FlopsDesktop python_core shared/service/runtime_service._executor_timeout_seconds 一致。

    表示执行端对本次 run_tool.arguments 实际用于子进程等待的秒数（与发往 WS 的 payload 一致，已含服务端注入后的 timeout_seconds）。
    """
    cap = int(TOOL_TIMEOUT_CAP_SECONDS)
    raw = arguments.get("timeout_seconds")
    if raw is None or (isinstance(raw, str) and not str(raw).strip()):
        return cap
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return cap
    if v <= 0:
        return cap
    return max(1, min(v, cap))


__all__ = [
    "TOOL_TIMEOUT_CAP_SECONDS",
    "TOOL_TIMEOUT_LLM_DEFAULT_SECONDS",
    "_LOCAL_EXEC_CONDA_CAPABILITY",
    "_executor_effective_timeout_seconds_local_exec",
    "_project_local_exec_command_tool_for_caps",
    "_LOCAL_EXEC_WSL_CAPABILITY",
    "_detect_executor_os_kind",
    "_executor_supports_env_profile",
    "_server_local_exec_invokes_cmd_exe",
    "_server_local_exec_self_daemonizes",
    "_validate_local_exec_env_profile_args",
    "_wrap_local_exec_command_with_env_profile",
    "build_flops_local_exec_command_description",
]
