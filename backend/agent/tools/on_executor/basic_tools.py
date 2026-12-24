"""Flops 产品层注入 ``/tools/on_executor/basic`` 的完整工具 schema 覆盖。

框架 ``flops_agent.tools.on_executor.BASIC_TOOLS`` 保持产品中立；本模块持有
Flops 专属语义（``tmp/`` 审核豁免、服务端 Conda 包装、`local_terminal_open`、
`local_file_to_attachment_url` 及服务端视觉回注说明），在
``agent.tools.init_tool_registry`` 注册时注入，同时保留框架路由与能力标签。
"""
from __future__ import annotations

from typing import Any, Dict

from agent.tools.local_exec_command import build_flops_local_exec_command_description

FLOPS_LOCAL_EXEC_COMMAND_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "local_exec_command",
        "description": build_flops_local_exec_command_description(has_conda=True, has_wsl=True),
        "parameters": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": 'An extremely short purpose description of this command (a few words), for UI display, e.g.: list directory, install dependencies, run tests. Prefer outputting this field first. If omitted, the UI displays "Terminal Command".',
                },
                "command": {
                    "type": "string",
                    "description": "The command string, e.g. git clone https://...",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional. Working directory (relative to the local workspace root, or absolute)",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Optional. Maximum run time in seconds for the command, capped at 86400 (24h). 180 is recommended for short tasks; 3600 for longer builds/downloads. If the model omits this field, the system defaults to 3600. This parameter is ignored when background=true.",
                },
                "background": {
                    "type": "boolean",
                    "description": "Optional. true means enable background mode: the process runs "
                    "independently detached from the conversation, the tool returns "
                    "immediately with {task_id, pid, log_path}, and a system-marked "
                    "notification is sent automatically when it ends. Use only for "
                    "**commands expected to run long and that don't need stdout "
                    "immediately** (dev server, visualization process, watcher, "
                    "etc.). Do not enable it for short commands or ones where you "
                    "need to see the output to decide the next step right away.",
                },
                "use_wsl": {
                    "type": "boolean",
                    "description": "Optional, defaults to false. Only takes effect when the target "
                    "executor has the `executor.command.wsl` capability (Windows with a "
                    "WSL2 distro installed): when true, the command is transparently "
                    "sent into the default WSL2 distribution's bash instead of native "
                    "PowerShell; suitable for commands like grep/sed/awk/curl/find that "
                    "work more smoothly on Linux, or scripts/toolchains that need a "
                    "Linux subsystem. Unix executors ignore this field. Note: when "
                    "use_wsl=true the command should use bash syntax and Linux-style "
                    "paths (PowerShell syntax will not work).",
                },
                "device_id": {
                    "type": "string",
                    "description": "Optional. Target executor ID (device_id). If omitted, the device bound to the current session is used.",
                },
                "conda_env": {
                    "type": "string",
                    "description": "The conda environment **name** (e.g. `torch2`, must be located "
                    "under conda's default envs_dirs). Mutually exclusive with "
                    "conda_prefix/venv; see the basic tools package docs for usage details.",
                },
                "conda_prefix": {
                    "type": "string",
                    "description": "The **absolute path** to the conda environment directory "
                    "(use this when the environment isn't under the default "
                    "envs_dirs and can't be found by name). Mutually exclusive "
                    "with conda_env/venv; see the basic tools package docs for usage details.",
                },
                "venv": {
                    "type": "string",
                    "description": "Path to the Python venv directory. Mutually exclusive with conda_env/conda_prefix; see the basic tools package docs for usage details.",
                },
            },
            "required": ["command"],
        },
    },
}

FLOPS_LOCAL_READ_FILE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "local_read_file",
        "description": (
            "Read local file contents, **including images** -- this tool is the agent's entry point for looking at images.\n"
            "\n"
            "[Text] .md/.py/.json/.txt/.log/source code/config files etc.: returns a content string; large files support offset/limit paging for continued reads.\n"
            "\n"
            "[Images] .png/.jpg/.jpeg/.gif/.webp: **just call it once, and you'll be able to see the image content next turn** (screenshots, photos, diagrams, UI mocks all work).\n"
            "Strictly avoid the following wrong moves:\n"
            '  ✗ Telling the user "I can\'t view images directly" / "I\'m a text-only model" / "I have no vision tool" -- you **do** have one, this is it;\n'
            '  ✗ Asking the user to "post the image in chat" or "upload it to you" -- if they gave you a path, they want you to read it yourself;\n'
            "  ✗ Falling back to metadata commands like sips/file/exiftool/identify/`open` as a substitute;\n"
            '  ✗ Using local_file_to_attachment_url to return the user a download link as a "response";\n'
            '  ✗ Guessing in your thinking that "this tool will probably return binary garbage" -- it won\'t, **just call it first**.\n'
            "The server automatically feeds the image visually to the next LLM call after this turn's tool_result; at that point just describe/analyze what you see directly.\n"
            "\n"
            "Parameters: path or file_path (either one, relative to the workspace or absolute)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "device_id": {
                    "type": "string",
                    "description": "Optional. Target executor ID (device_id). If omitted, the device bound to the current session is used.",
                },
                "path": {
                    "type": "string",
                    "description": "File path (relative to the workspace root, or absolute)",
                },
                "file_path": {
                    "type": "string",
                    "description": "Synonym for path, either one works",
                },
                "max_bytes": {
                    "type": "integer",
                    "description": "Optional. Maximum bytes to read, defaults to 200000",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional. Line number to start reading from (1-based), used for paging through large files",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional. Maximum number of lines returned per call, used to control the length of a single read",
                },
            },
            "required": [],
        },
    },
}

FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS: Dict[str, Dict[str, Any]] = {
    "local_exec_command": FLOPS_LOCAL_EXEC_COMMAND_TOOL,
    "local_read_file": FLOPS_LOCAL_READ_FILE_TOOL,
}

__all__ = [
    "FLOPS_LOCAL_EXEC_COMMAND_TOOL",
    "FLOPS_LOCAL_READ_FILE_TOOL",
    "FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS",
]
