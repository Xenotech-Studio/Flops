"""Static tool definitions & config constants.

Pure data: the executor tool schemas, capability-requirement index, the
per-domain tool index, the title-agent tool set, and assorted runtime
config constants.  No product logic lives here anymore — the ~60 helper
functions that used to share this file (title agent, memory steward,
message normalization, sensitive-command review, tool routing) moved to
dedicated cohesive modules (see title_agent / memory_steward /
message_normalize / sensitive_review / tool_routing).

Extracted from server.py.
"""

from __future__ import annotations

from typing import Any, Dict, List

import os


__all__ = [
    'visitor_userinfo_keys',
    'self_userinfo_keys_mask',
    'LOCAL_EXECUTOR_TTL_SECONDS',
    'LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS',
    'SUBAGENT_SESSION_DEVICE_TTL_SECONDS',
    'SENSITIVE_REVIEW_WAIT_SECONDS',
    'SENSITIVE_REVIEW_TTL_SECONDS',
    'ASK_USER_QUESTION_WAIT_SECONDS',
    'ASK_USER_QUESTION_TTL_SECONDS',
    'SUSPEND_RESUME_USER_INPUT',
    'SUSPENDED_USER_INPUT_TTL_SECONDS',
    'TITLE_AGENT_TOOLS',
    'LOCAL_EXECUTOR_TOOLS',
    'LOCAL_TOOL_CAPABILITY_REQUIREMENTS',
    'LOCAL_EXECUTOR_TOOLS_BY_DOMAIN',
    'RESOURCE_NODE_TOOLS',
    'RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS',
    'RESOURCE_NODE_TOOLS_BY_DOMAIN',
    'TOOL_LIST_CONVERSATIONS',
    'TOOL_REQUEST_CONVERSATION_ACCESS',
]


visitor_userinfo_keys = ["id", "nickname", "avatarUrl"]


self_userinfo_keys_mask = ["password"]


LOCAL_EXECUTOR_TTL_SECONDS = 90


LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS = 10


SUBAGENT_SESSION_DEVICE_TTL_SECONDS = 2592000  # 30 天：subagent 会话 → 所属执行端记录


SENSITIVE_REVIEW_WAIT_SECONDS = 180


SENSITIVE_REVIEW_TTL_SECONDS = 600


ASK_USER_QUESTION_WAIT_SECONDS = 1800


ASK_USER_QUESTION_TTL_SECONDS = 2400


try:
    import config as _cfg_sr  # type: ignore
    # 从 config.py 读：config.py 是 --reload 监测的文件，改它即触发 worker 重启重读 → 热切换开关。
    SUSPEND_RESUME_USER_INPUT = bool(getattr(_cfg_sr, "SUSPEND_RESUME_USER_INPUT", False))
except Exception:
    SUSPEND_RESUME_USER_INPUT = (os.getenv("SUSPEND_RESUME_USER_INPUT", "0").strip().lower() in ("1", "true", "yes", "on"))  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化，非运行时可变状态


SUSPENDED_USER_INPUT_TTL_SECONDS = int(os.getenv("SUSPENDED_USER_INPUT_TTL_SECONDS", str(7 * 24 * 3600)))


TITLE_AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "suggest_conversation_title",
            "description": "根据对话内容判断是否需要更新对话标题，以及若需要则给出新标题。标题应简短（建议不超过20字），概括对话主题。若当前标题已合适或对话尚未形成明确主题，则 need_update 为 false，可不填 new_title。",
            "parameters": {
                "type": "object",
                "properties": {
                    "need_update": {"type": "boolean", "description": "是否需要更新标题"},
                    "new_title": {"type": "string", "description": "若 need_update 为 true 时给出新标题，简短概括对话主题，建议不超过20字"},
                },
                "required": ["need_update"],
            },
        },
    }
]


LOCAL_EXECUTOR_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "local_exec_command",
            "description": "在本地执行端上执行命令行命令。适合 git clone、安装依赖、运行构建/测试命令。返回 exit_code/stdout/stderr。调用时请先输出 description（目的描述），再输出 command 等其余字段，便于界面流式展示。可选传 device_id 指定在哪台设备执行。**要在 conda/venv 环境里跑命令，就传 `conda_env`/`conda_prefix`/`venv` 三选一，别把 `conda run` / `conda activate` 写进 command**——服务端会包装（三者如何取舍、`LD_LIBRARY_PATH` 注入等详见基础工具包说明）。**`tmp/` 免审核**：若 `cwd` 设为工作区相对路径 `tmp/` 或 `tmp/子路径`，则 `rm`、`mv` 等敏感操作自动放行，无需等待用户确认弹窗——适合构建产物清理、临时文件操作等。**WSL2 透明执行**：当执行端具备 `executor.command.wsl` 能力（仅 Windows + 已装 WSL 发行版）时，可传 `use_wsl=true` 把命令送入 WSL2 默认发行版的 bash 执行，而非原生 PowerShell；适合 grep/sed/awk/curl 等 Linux 工具更顺手的场景；Unix 执行端忽略此字段。**后台模式**：传 `background=true` 时立即返回 `{task_id, pid, log_path}`，进程脱离父对话独立跑（stdout/stderr 合并到 log 文件）；适合可视化进程、dev server、watcher 等不会自然结束的长跑任务，**不要**对短时一次性命令开后台。后台任务进程结束时会以 isMeta 消息把状态自动告诉你；想中途查看输出用 `local_read_file` 读 log_path；想中止用 `local_task_stop(task_id)`；想看本机当前所有后台任务用 `local_task_list`。后台模式下 timeout_seconds 不生效。**本工具的 stdin 是关闭的**：跑不了任何需要输入的程序（交互提问、密码、REPL、ssh 会话都不行——它们会直接失败或干等到超时），**也不保留任何跨命令状态**（每次都是新进程，上一条的 `cd` / `export` / `conda activate` 到下一条就没了，所以环境要靠 conda_env/venv 参数而不是自己敲 activate）。这两类需求请改用 `local_terminal_open` 开一个真交互式终端。",
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "description": "该命令的极简短目的描述（几个字），用于界面展示，例如：列出目录、安装依赖、运行测试。请优先输出此字段。不填则界面显示为「终端命令」。"},
                    "command": {"type": "string", "description": "命令字符串，例如 git clone https://..."},
                    "cwd": {"type": "string", "description": "可选。工作目录（相对本地工作区根目录或绝对路径）"},
                    "timeout_seconds": {"type": "integer", "description": "可选。命令最长运行秒数，上限86400（24h）。短时任务建议180；较久构建/下载建议3600。若模型不填此字段，系统会默认3600。background=true 时本参数被忽略。"},
                    "background": {"type": "boolean", "description": "可选。true 表示开后台模式：进程脱离对话独立跑，工具立即返回 {task_id, pid, log_path}，结束时自动 isMeta 通知。仅对**预期长跑且不需要立即拿 stdout 的命令**使用（dev server、可视化进程、watcher 等）。短命令、需要看输出立即决策的命令，不要开。"},
                    "use_wsl": {"type": "boolean", "description": "可选，默认 false。仅当目标执行端具备 `executor.command.wsl` 能力时有效（Windows + 已装 WSL2 发行版）：true 时把命令透明送入 WSL2 默认发行版的 bash 执行，而非原生 PowerShell；适合 grep/sed/awk/curl/find 等在 Linux 下更顺手的命令、需 Linux 子系统的脚本/工具链等。Unix 执行端忽略此字段。注意：use_wsl=true 时命令应使用 bash 语法、路径用 Linux 风格（PowerShell 语法不会生效）。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "conda_env": {"type": "string", "description": "conda 环境**名**（如 `torch2`，须在 conda 默认 envs_dirs 里）。与 conda_prefix/venv 互斥；用法详见基础工具包说明。"},
                    "conda_prefix": {"type": "string", "description": "conda 环境目录的**绝对路径**（环境不在默认 envs_dirs、按名找不到时用它）。与 conda_env/venv 互斥；用法详见基础工具包说明。"},
                    "venv": {"type": "string", "description": "Python venv 目录路径。与 conda_env/conda_prefix 互斥；用法详见基础工具包说明。"}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_list_files",
            "description": "列出本地工作区目录内容，适合查看项目结构。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "path": {"type": "string", "description": "目录路径（相对工作区根目录或绝对路径）"},
                    "max_depth": {"type": "integer", "description": "可选。递归深度，默认2"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_search_files",
            "description": "在本地执行端目录树内全文检索（等价 grep -rn，纯 Python 引擎）。默认按**字面量**匹配且大小写不敏感；is_regex=true 时 query 按 Python re 语法解释（非法正则返回 ok:false + error，不会中断会话）。默认跳过 .git/node_modules/__pycache__/.venv/dist/build/release/target 等依赖/产物目录与 package-lock.json/*.min.js 等锁文件/压缩产物（可用 exclude_patterns 覆盖，传 [] 则全不排除）、非文本扩展名文件与超 1.5MB 的大文件；include_patterns 可把范围限定到某些文件/目录（如 [\"src/\", \"*.py\"]）。最多返回 200 个匹配行、总耗时上限 10 秒；结果 truncated=true 表示被截断，此时应缩小 path 范围或换更精确的关键词再搜。返回 files:[{path(相对起始目录), matches:[{line,col,text}]}] + total_matches/files_scanned。找「某段代码在哪」优先用本工具，别用 local_exec_command 跑 grep。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "query": {"type": "string", "description": "搜索内容。默认按字面量子串匹配；is_regex=true 时按 Python 正则解释"},
                    "path": {"type": "string", "description": "可选。起始目录（相对工作区根目录或绝对路径），默认工作区根目录。已知项目位置时尽量传子目录，更快也更少噪音"},
                    "is_regex": {"type": "boolean", "description": "可选，默认 false（字面量匹配）。true 时 query 按 Python re 语法解释"},
                    "case_sensitive": {"type": "boolean", "description": "可选，默认 false（大小写不敏感）"},
                    "max_results": {"type": "integer", "description": "可选。最多返回的匹配行数，默认与硬上限均为 200"},
                    "include_patterns": {"type": "array", "items": {"type": "string"}, "description": "可选。只搜命中这些规则的文件（files to include），语法同 exclude_patterns（gitignore 子集）、语义对偶：src/ 表示任意层级 src 目录下的全部文件；*.py 表示所有 .py 文件；/dist、dist/assets/ 表示起始目录下该路径之下的文件。不传或空列表 = 不限制。与 exclude_patterns 同时生效：结果 = 匹配 include 且不匹配 exclude"},
                    "exclude_patterns": {"type": "array", "items": {"type": "string"}, "description": "可选。排除规则列表，gitignore 子集语法：纯目录名精确剪枝任意层级（node_modules）；名称 glob 同时匹配文件和目录（*.lock、test_*）；尾 / 只匹配目录（build/、test_*/）；含 / 锚定起始目录下的路径（/dist、dist/assets）。不支持 ! 取反与 **。不传用默认排除列表（.git/node_modules 等目录 + package-lock.json/*.min.js 等文件）；显式传值则完全按传入的算，传 [] 表示不排除任何东西"},
                    "exclude_dirs": {"type": "array", "items": {"type": "string"}, "description": "Legacy，新代码用 exclude_patterns。要排除的目录名列表（按名字精确剪枝，任意层级生效）；显式传了优先于 exclude_patterns"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_read_file",
            "description": "读取本地文件内容,**包括图片**——本工具就是 agent 看图的入口。\n\n【文本】.md/.py/.json/.txt/.log/源码/配置文件等:返回 content 字符串;大文件 offset/limit 分页续读。\n\n【图片】.png/.jpg/.jpeg/.gif/.webp:**直接调一次,下一轮你就能看到图像内容**(截图/拍照/示意图/UI mock 都行)。\n严禁以下错误姿势:\n  ✗ 跟用户说\"我无法直接看图\"/\"我是文本模型\"/\"没有视觉工具\"——你**有**,就是本工具;\n  ✗ 让用户\"把图发到聊天里\"或\"上传给你\"——他给你路径就是要你自己读;\n  ✗ fallback 到 sips/file/exiftool/identify/`open` 等元数据命令替代;\n  ✗ 用 local_file_to_attachment_url 给用户返一个下载链接当作\"答复\";\n  ✗ 在 thinking 里凭脑补判断\"这工具大概会返二进制乱码\"——它不会,**你先调再说**。\n服务端会在本轮 tool_result 之后自动把图片以视觉形态喂给下一轮 LLM call,你那时直接描述/分析画面就行。\n\n参数:path 或 file_path(二选一,相对工作区或绝对路径)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "path": {"type": "string", "description": "文件路径（相对工作区根目录或绝对路径）"},
                    "file_path": {"type": "string", "description": "与 path 同义，二选一即可"},
                    "max_bytes": {"type": "integer", "description": "可选。最多读取字节数，默认200000"},
                    "offset": {"type": "integer", "description": "可选。从第几行开始读（1-based），用于大文件分页续读"},
                    "limit": {"type": "integer", "description": "可选。单次最多返回行数，用于控制单次读取长度"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_write_file",
            "description": "在本地工作区创建或覆盖写入整个文件。路径用 path 或 file_path（二选一）；content 为要写入的完整内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "path": {"type": "string", "description": "文件路径（相对工作区根目录或绝对路径）"},
                    "file_path": {"type": "string", "description": "与 path 同义，二选一即可"},
                    "content": {"type": "string", "description": "要写入的完整文件内容（整文件覆盖）"}
                },
                "required": ["content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_edit_file",
            "description": "对本地文件做精确替换：在文件中找到与 old_string/oldText 完全一致的一段文本，替换为 new_string/newText。用于小范围修改。路径用 path 或 file_path；old 与 new 可用 old_string/new_string 或 oldText/newText。new 可为空表示删除该段。**old_string 必须在文件内唯一**——若出现多次会直接报错（回报命中次数），此时应在 old_string 里加上更多周边上下文使其唯一，或传 replace_all=true 替换全部。new_string 不得与 old_string 完全相同。成功返回里带 replaced_count / match_lines（命中行号）/ diff（unified diff），据此确认改动是否落在预期位置。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "path": {"type": "string", "description": "文件路径（相对工作区根目录或绝对路径）"},
                    "file_path": {"type": "string", "description": "与 path 同义，二选一即可"},
                    "old_string": {"type": "string", "description": "要替换的精确原文（必须与文件内连续片段完全一致，且在文件内唯一；不唯一会报错）"},
                    "oldText": {"type": "string", "description": "与 old_string 同义，二选一即可"},
                    "new_string": {"type": "string", "description": "替换后的内容，可为空表示删除该段；不得与 old_string 完全相同"},
                    "newText": {"type": "string", "description": "与 new_string 同义，二选一即可"},
                    "replace_all": {"type": "boolean", "description": "默认 false。为 true 时替换文件内 old_string 的全部出现；用于批量改名等场景。false 时若 old_string 不唯一会报错。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_detect_run_summary",
            "description": "根据项目目录探测推荐的运行/构建命令摘要（例如 npm scripts、python 入口等）。可选传 device_id 指定在哪台设备执行。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "path": {"type": "string", "description": "可选。项目路径（相对工作区根目录或绝对路径）"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_file_to_attachment_url",
            "description": "在本地执行端读取一个文件，经 Flops 上传至腾讯云 COS，返回可公网访问的 HTTPS URL（与用户在聊天中通过「+」添加附件同源）。供把本地路径交给其它需要「可下载链接」的能力（如 doc_paper_import_from_pdf_url、或让用户在当前客户端点链接下载）。path/file_path 为工作区相对路径或（若执行端允许）绝对路径。可选 folder 为 COS 子路径前缀。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多机时传或已 select 默认端。"},
                    "path": {"type": "string", "description": "要上传的本地文件路径（相对 workspace_root 或绝对路径）"},
                    "file_path": {"type": "string", "description": "与 path 同义，二选一"},
                    "folder": {
                        "type": "string",
                        "description": "可选。COS 对象键的前缀子目录，对应 /api/file_to_url 的 form 字段 folder。",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "可选。上传 HTTP 超时秒数，默认 7200，上限与执行端工具超时 cap 一致；大文件可适当增大。",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_url_to_workspace_file",
            "description": "从**腾讯云 COS** 的 HTTPS 直链（*.myqcloud.com）下载文件，保存到本执行端上的目标目录。directory/dest_dir 为目录路径（相对 workspace_root 或绝对路径，不存在则自动创建）。可选 filename 指定保存文件名；不传则从 URL 或响应头 Content-Disposition 推断。用于把聊天附件/同类链接落到本机（如用户桌面，若 workspace 或系统策略允许可配置 allow_paths_outside_workspace 等）。**禁止**非 COS 的 URL 以降低误用与 SSRF 风险。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多机时传或已 select 默认端。"},
                    "url": {"type": "string", "description": "以 https 开头的腾讯云 COS 公网直链（主机名须为 *.myqcloud.com）"},
                    "directory": {
                        "type": "string",
                        "description": "保存目标目录，相对工作区根或绝对路径。",
                    },
                    "dest_dir": {
                        "type": "string",
                        "description": "与 directory 同义，二选一",
                    },
                    "filename": {
                        "type": "string",
                        "description": "可选。保存时使用的文件名；不填则根据 URL/响应头推断",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "可选。下载超时（秒），默认 120。",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_cursor_agent",
            "description": "在本地执行端上运行 Cursor CLI Agent，完成代码级/项目级任务。支持多轮：不传 resume_session_id 表示新开一轮对话；传上一轮返回的 session_id 表示接着该会话继续。适用场景：项目或代码深度分析、架构/工作原理梳理、多文件关联理解、生成结构化技术报告、修 bug、按说明改代码等。仅当执行端上报 executor.cursor.agent 时可用。cwd 必须为相对 workspace_root 的路径（如 FlowSeries/Flops）；不确定项目路径时先用 local_list_files 确认。返回中含 session_id，下一轮继续时传入 resume_session_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "prompt": {"type": "string", "description": "发给 Cursor Agent 的任务描述或追问内容。"},
                    "cwd": {"type": "string", "description": "可选。工作目录，必须为相对 workspace_root 的相对路径（如 FlowSeries/Flops）。"},
                    "resume_session_id": {"type": "string", "description": "可选。上一轮 local_cursor_agent 返回的 session_id。传入则在该 Cursor 会话中继续对话；不传则新开一轮会话。用户说「继续」「接着改」「在刚才那个对话里」时应传此参数。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。流式输出连续无新 chunk 超过该秒数则结束子进程，上限86400。短时建议180；长任务建议3600。若模型不填，系统默认3600。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。Cursor Agent 总运行时长上限（秒），0 表示不按总时长截断；上限86400。需要硬上限时可设 3600 等。"},
                    "model": {"type": "string", "description": "可选。Cursor 使用的模型，如 auto、claude-4、gpt-5 等。不填则用 Cursor 默认。"}
                },
                "required": ["prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_cursor_agent_list_sessions",
            "description": "列出本执行端上、指定项目目录下已进行过的 Cursor 会话（含 session_id、首条 prompt 摘要、创建时间）。用于用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」时：先调本工具按 cwd 列出会话，根据 prompt_preview 或时间帮用户定位，再对选中的 session_id 调用 local_cursor_agent(..., resume_session_id=该 id) 继续。仅当执行端上报 executor.cursor.agent 时可用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "cwd": {"type": "string", "description": "可选。工作目录（相对 workspace_root），如 FlowSeries/Flops。不填则列出工作区根目录下的会话。"},
                    "limit": {"type": "integer", "description": "可选。最多返回条数，默认 20，最大 100。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_claude_agent",
            "description": "在本地执行端上运行 Claude Code CLI Agent，完成代码级/项目级任务。支持多轮：不传 resume_session_id 表示新开一轮对话；传上一轮返回的 session_id 表示接着该会话继续。适用场景：项目或代码深度分析、架构/工作原理梳理、多文件关联理解、生成结构化技术报告、修 bug、按说明改代码等。仅当执行端上报 executor.claude.agent 时可用。cwd 必须为相对 workspace_root 的路径（如 FlowSeries/Flops）；不确定项目路径时先用 local_list_files 确认。返回中含 session_id，下一轮继续时传入 resume_session_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（device_id）。不填则使用当前会话绑定的设备。"},
                    "prompt": {"type": "string", "description": "发给 Claude Code Agent 的任务描述或追问内容。"},
                    "cwd": {"type": "string", "description": "可选。工作目录，必须为相对 workspace_root 的相对路径（如 FlowSeries/Flops）。"},
                    "resume_session_id": {"type": "string", "description": "可选。上一轮 local_claude_agent 返回的 session_id。传入则在该 Claude 会话中继续对话；不传则新开一轮会话。用户说「继续」「接着改」「在刚才那个对话里」时应传此参数。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。流式输出连续无新 chunk 超过该秒数则结束子进程，上限86400。短时建议180；长任务建议3600。若模型不填，系统默认3600。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。Claude Agent 总运行时长上限（秒），0 表示不按总时长截断；上限86400。需要硬上限时可设 3600 等。"},
                    "model": {"type": "string", "description": "可选。Claude 使用的模型，如 sonnet、opus、haiku 或完整模型名（claude-sonnet-4-6 等）。不填则用执行端 Claude 默认模型。"}
                },
                "required": ["prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_claude_agent_list_sessions",
            "description": "列出本执行端上、指定项目目录下已进行过的 Claude Code 会话（含 session_id、首条 prompt 摘要、创建时间）。用于用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」时：先调本工具按 cwd 列出会话，根据 prompt_preview 或时间帮用户定位，再对选中的 session_id 调用 local_claude_agent(..., resume_session_id=该 id) 继续。仅当执行端上报 executor.claude.agent 时可用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "cwd": {"type": "string", "description": "可选。工作目录（相对 workspace_root），如 FlowSeries/Flops。不填则列出工作区根目录下的会话。"},
                    "limit": {"type": "integer", "description": "可选。最多返回条数，默认 20，最大 100。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_start",
            "description": "新开一个 subagent 会话去完成任务/答疑。subagent 是一类「子 agent」：由 agent_type 指定用哪种——claude=Claude Code CLI、cursor=Cursor CLI（均在执行端本地运行，适合代码级/项目级任务）；flops=一个新的 Flops 云端对话（作为可编排的子 agent，适合让另一个 Flops agent 独立跑一段委托任务）。返回中含 session_id，下一轮在同一会话继续要把它传给 subagent_continue。\n\n**track 必填，每次显式选择**：sync=阻塞等它跑完、结果直接在本工具返回里（仅 claude/cursor 支持）；notify=异步开启、立刻返回 session_id 不阻塞、它完成后会主动通知你（把完成事件送回本对话唤醒你）；none=异步开启、开了就不追踪、之后你要主动用 subagent_get_session 查它状态/结果才看得到。你自己判断：要马上拿结果继续用 sync；开了让它后台跑、完成时想被叫醒用 notify；纯派发出去不关心回执用 none。\n\n约束：flops 型只支持 track=notify/none（不支持 sync）。需先 open_tool_packages 打开 /tools/subagent；claude/cursor 还需对应执行端在线并具备能力（claude→executor.claude.agent、cursor→executor.cursor.agent）。cwd/device_id/model 等仅 claude/cursor 适用。\n\n**给子 agent 发图片（image_urls，仅 flops 型）**：任务涉及看图/截图/图表/UI/照片等视觉内容时，把图片的 COS HTTPS 直链放进 image_urls，子 agent 才能真正“看到”这些图（就像用户发图给它一样）——视觉模型直接看，非视觉模型会得到提示并可用 read_image 工具旁路看。图片 URL 从哪来：用户发给你的图、或本地文件经 local_file_to_attachment_url 转出的 COS 直链。同时 prompt 里要用文字说明上下文（图文结合，别只丢图不说要它干嘛）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "flops"], "description": "子 agent 类型：claude=Claude Code CLI，cursor=Cursor CLI，flops=新开一个 Flops 云端对话作为子 agent。用户点名哪个就用哪个；代码/项目类默认 claude。"},
                    "track": {"type": "string", "enum": ["sync", "notify", "none"], "description": "必填，结果关注度/执行模式：sync=阻塞等结果（仅 claude/cursor）；notify=异步、完成主动通知本对话；none=异步、不追踪、需主动查。无默认，每次必须显式给出。"},
                    "prompt": {"type": "string", "description": "发给子 agent 的任务描述（图文结合时也在这里写清楚要它对图做什么）。"},
                    "image_urls": {"type": "array", "items": {"type": "string"}, "description": "可选，仅 flops 型有效。要发给子 agent 看的图片 COS HTTPS 直链数组（最多 4 张）。放这里的图会作为子 agent 首条消息的视觉内容被它看到；必须是可公网访问的 https 直链（用户发的图 / local_file_to_attachment_url 的结果）。子 agent 的模型需具备视觉能力，或它可用 read_image 工具旁路看。claude/cursor 型忽略本参数。"},
                    "device_id": {"type": "string", "description": "可选。claude/cursor 的目标执行端 ID；多机在线时必填或先 select_default_executor_for_current_session。flops 型忽略。"},
                    "cwd": {"type": "string", "description": "可选。claude/cursor 的工作目录，**建议绝对路径**（如 /home/ubuntu/e-store-servers），避免相对路径被拼到 workspace_root 后出错；也可相对 workspace_root。flops 型忽略。"},
                    "model": {"type": "string", "description": "可选。子 agent 使用的模型（claude：sonnet/opus/haiku 或完整名；cursor：auto/claude-4/gpt-5 等；flops：Flops 模型 id）。不填用其默认。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。claude/cursor：流式连续无新输出超过该秒数则结束，上限86400；不填默认3600。flops 型忽略。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。claude/cursor：总运行时长上限（秒），0=不按总时长截断，上限86400。flops 型忽略。"}
                },
                "required": ["agent_type", "track", "prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_continue",
            "description": "在已有 subagent 会话里继续对话/追加任务。把上一轮 subagent_start/subagent_continue 返回的 session_id 与同一 agent_type 传入即可。用户说「继续」「接着改」「在刚才那个会话里」时用本工具。\n\n**track 必填（每次显式选择、不继承上次）：请按任务性质选——需要立即拿到结果继续当前对话用 sync；长任务放后台、完成时要被通知用 notify；放后台且不关心回执用 none。不传会直接报错。** （上一轮是 notify 起的、想接着后台跑，就再传一次 notify，不会自动沿用。）\n\n需已打开 /tools/subagent;executor 类型同 subagent_start 的设备/能力要求。\n\n**track 三档语义（同 subagent_start）**：sync=阻塞等它跑完、结果直接在返回里（仅 claude/cursor）；notify=异步续接、立刻返回不阻塞本轮、完成后通知你；none=异步续接、不追踪。flops 型只支持 notify/none（不支持 sync）。\n\n**续接时也能发图片（image_urls，仅 flops 型）**：本轮要给子 agent 补看新的图/截图时，把 COS HTTPS 直链放进 image_urls（同 subagent_start 的用法）。\n\n**flops 型（向任意 Flops 对话发消息）**：session_id 可以是**任意** Flops 对话 id（不必是本对话 spawn 的子对话，可用 subagent_find_sessions(scope=all) 找到 id）。分档：明文自有对话 / 本对话自 spawn 的加密子对话（有钥）→ 直接把消息投给它并唤醒它跑；**无钥的加密对话** → 本次调用会**挂起本轮**并请用户在客户端授权『向该对话发消息』，批准后自动续跑把消息真正发到目标对话、拒绝则返回拒绝——你无需重试，等待即可（可选 reason 会展示在授权弹窗里说明用途）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "flops"], "description": "与被续接会话相同的子 agent 类型。"},
                    "session_id": {"type": "string", "description": "要续接的会话 ID（上一轮返回的 session_id；flops 型可为任意 Flops 对话 id）。"},
                    "track": {"type": "string", "enum": ["sync", "notify", "none"], "description": "必填（每次显式，不继承上次）：sync=阻塞等它跑完、结果直接在返回里、在父对话内联可见（仅 claude/cursor）；notify=后台续接、立刻返回不阻塞本轮、完成后通知你；none=后台续接、不追踪、需主动 subagent_get_session 查。想接着后台跑就传 notify，想这轮就等到结果传 sync。flops 型只支持 notify/none。"},
                    "prompt": {"type": "string", "description": "本轮追问/追加任务内容。"},
                    "reason": {"type": "string", "description": "可选，仅 flops 型向无钥加密对话发消息时用：会展示在授权弹窗里说明『agent 想向 XX 对话发消息用于 …』。"},
                    "image_urls": {"type": "array", "items": {"type": "string"}, "description": "可选，仅 flops 型有效。本轮追加给子 agent 看的图片 COS HTTPS 直链数组（最多 4 张），用法同 subagent_start。claude/cursor 型忽略。"},
                    "device_id": {"type": "string", "description": "可选。executor 类型的目标执行端 ID;应与该会话所在执行端一致。"},
                    "cwd": {"type": "string", "description": "可选。工作目录，建议绝对路径；续接通常可不传，执行端会按 session 自动定位原始 cwd。"},
                    "model": {"type": "string", "description": "可选。模型，同 subagent_start。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。同 subagent_start。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。同 subagent_start。"}
                },
                "required": ["agent_type", "session_id", "track", "prompt"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_find_sessions",
            "description": "查找已有的 subagent 会话（用于用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」「还在跑的有哪些」时定位）。按 agent_type 去对应后端实时查（claude→读执行端 ~/.claude 原生会话），返回 session_id、标题、首条 prompt 摘要、更新时间、消息数、是否运行中；据此对选中的 session_id 调 subagent_get_session 看内容或 subagent_continue 续接。支持多字段组合筛选。需已打开 /tools/subagent。\n\n**flops 型的 scope（范围）**：scope=spawned（默认）只列注册的 subagent 会话（本用户经 subagent_start 起的 Flops 子对话）；scope=all 列**全部** Flops 对话（不限 subagent，把任意对话当可编排候选，返回 conversations 列表含 id/标题/是否加密），其中**加密对话的标题需用户授权才能看到明文**——有不可见标题时本次调用会挂起并请用户在客户端授权批量解密（可传 request_title_decrypt=false 只取 id 不触发弹窗）。scope=all 取代了旧的 list_conversations。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "flops"], "description": "要查的子 agent 类型。"},
                    "scope": {"type": "string", "enum": ["spawned", "all"], "description": "可选，仅 flops 型。spawned（默认）=只列注册的 subagent 子会话；all=列全部 Flops 对话（含加密标题授权流）。"},
                    "device_id": {"type": "string", "description": "可选。executor 类型的目标执行端 ID;不填则用当前会话默认执行端。"},
                    "cwd": {"type": "string", "description": "可选。限定在该项目下查，建议绝对路径；不填则跨所有项目。"},
                    "keyword": {"type": "string", "description": "可选。关键词;在会话内容里全文匹配（不分大小写）。flops scope=all 时按标题/预览过滤（仅对明文/已授权标题生效）。"},
                    "encrypted_only": {"type": "boolean", "description": "可选，仅 flops scope=all。true 只列加密对话。"},
                    "request_title_decrypt": {"type": "boolean", "description": "可选，仅 flops scope=all，默认 true。有加密标题不可见时是否触发『请用户授权批量解密标题』的挂起授权。"},
                    "running": {"type": "boolean", "description": "可选。为 true 时只返回当前正在运行中的会话。"},
                    "updated_after": {"type": "string", "description": "可选。只返回该时间之后更新的会话;ISO8601 或 YYYY-MM-DD。"},
                    "updated_before": {"type": "string", "description": "可选。只返回该时间之前更新的会话;ISO8601 或 YYYY-MM-DD。"},
                    "limit": {"type": "integer", "description": "可选。最多返回条数，默认 20，最大 100。"}
                },
                "required": ["agent_type"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_get_session",
            "description": "查看某个 subagent 会话的内容（对话/工具调用记录）。会话可能很长，**按需取**而非全量：mode=outline 先看每步一行的大纲(默认)，再用 mode=range(offset/limit 或 tail) 取某区间、或 mode=grep(keyword) 在会话内检索命中段(可带 context 上下文)。claude→读执行端原生 transcript。先用 subagent_find_sessions 定位 session_id 再调本工具。需已打开 /tools/subagent。\n\n**flops 型（读任意 Flops 对话）**：session_id 可以是**任意** Flops 对话 id（不必是本对话 spawn 的子对话，可用 subagent_find_sessions(scope=all) 或 list_conversations 找到 id）。返回其尾部消息内容。分档：明文自有对话 / 本对话自 spawn 的加密子对话（有钥）→ 直接返回内容；**无钥的加密对话** → 本次调用会**挂起本轮**并请求用户在客户端授权，批准后自动续跑并把内容作为返回值给你、拒绝则返回拒绝——你无需重试，等待即可（可选 reason 会展示在授权弹窗里说明用途）。这条路径取代了旧的 request_conversation_access。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "flops"], "description": "会话所属的子 agent 类型。"},
                    "session_id": {"type": "string", "description": "要查看的会话 ID（来自 subagent_find_sessions / subagent_start 返回）。"},
                    "device_id": {"type": "string", "description": "可选。executor 类型的目标执行端 ID。"},
                    "cwd": {"type": "string", "description": "可选。该会话所在工作目录，建议绝对路径；给定可加速定位。"},
                    "mode": {"type": "string", "enum": ["outline", "range", "grep", "full"], "description": "取数方式：outline=每步一行大纲+总数(默认，最省)；range=按区间取完整步(配 offset/limit 或 tail)；grep=按 keyword 在会话内检索(配 context)；full=全量(有上限)。"},
                    "offset": {"type": "integer", "description": "range 模式起始步序号(从 0 起)。"},
                    "limit": {"type": "integer", "description": "range 模式返回步数(默认 30)。"},
                    "tail": {"type": "integer", "description": "range 模式取最后 N 步(与 offset/limit 二选一)。"},
                    "keyword": {"type": "string", "description": "grep 模式的检索词(不分大小写，匹配文本/工具入参/输出)。"},
                    "context": {"type": "integer", "description": "grep 模式每个命中前后附带的相邻步数(默认 0，上限 10)。"}
                },
                "required": ["agent_type", "session_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "install_skill_on_executor",
            "description": "在指定执行端安装技能（Skill），解压到 workspace 下 .flops/skills/（兼容 skills/）。**二选一**：(A) **ClawHub**：registry=clawhub + skill_slug；(B) **公开 GitHub**：github_url（https://github.com/owner/repo 或 …/tree/ref）。两种路径均为：服务端拉 zip → 上传 COS、Redis 缓存 URL → 执行端从 COS HTTPS 下载并解压；需 Redis 与 COS（与 file_to_url 同凭证）。GitHub 源 zip 在执行端仍剥单层根目录并校验 SKILL.md。与 GitHub 互斥时不要传 registry/skill_slug；目录名默认取仓库名，可显式 skill_slug 自定义。**不允许**与 native 内置技能同名（slug 或落盘目录基名命中均会被拒，error_code=native_slug_conflict）。须先 open_tool_packages(/tools/skills)；多机在线时传 device_id 或先 select_default_executor_for_current_session。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多台在线且会话未绑定时必填。"},
                    "registry": {"type": "string", "description": "ClawHub 时必填：clawhub。使用 github_url 时不要填。", "enum": ["clawhub"]},
                    "skill_slug": {"type": "string", "description": "ClawHub 时必填（或 slug 等同名字段）。GitHub 时可选：自定义安装目录名；不填则用仓库名。"},
                    "version": {"type": "string", "description": "可选。ClawHub 语义化版本；不填则 latest。"},
                    "skills_relative_path": {"type": "string", "description": "可选。相对 workspace_root 的安装路径，须在 .flops/skills/ 或 skills/ 下；不填则 .flops/skills/{skill_slug或仓库名}。"},
                    "overwrite": {"type": "boolean", "description": "可选。目标目录已存在时是否先删除再写入，默认 false。"},
                    "clawhub_site": {"type": "string", "description": "可选。ClawHub 站点根 URL，默认 https://clawhub.ai。"},
                    "github_url": {"type": "string", "description": "公开 GitHub 仓库 HTTPS 链接，如 https://github.com/owner/repo 或 https://github.com/owner/repo/tree/main。与 registry/skill_slug（ClawHub）二选一；仅 github.com。"},
                    "github_ref": {"type": "string", "description": "可选。GitHub 分支或 tag（未在 URL 的 /tree/… 中指定时使用）；默认依次尝试 main。"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "invoke_skill_on_executor",
            "description": "在执行端**初步注入**已安装技能：读 SKILL.md、合 overlay、注入可见性+正文（isMeta）。同轮**可能**在 **invoke 之后** 静默插入打开 `/tools/on_executor/basic` 便于 local_*。成功**只**=初稿入会话；对辅文重要的技能，**宜**在后续轮次用技能根 `local_list_files` 再 `local_read_file` 若干关键文件，再自然收束，**不**求读完全部文件。须已 open /tools/skills、executor.skills.invoke；多机时带 device_id 或先 select 默认端。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多台在线且会话未绑定时必填。"},
                    "skill_slug": {"type": "string", "description": "技能 slug（对应 .flops/skills/{slug}/、skills/{slug}/ 或你安装时使用的目录名）。也可用 slug、package_slug、skill_name 或 skill。"},
                    "skills_relative_path": {"type": "string", "description": "可选。相对 workspace_root 的技能目录，须在 .flops/skills/ 或 skills/ 下；不填则自动在 .flops/skills/{skill_slug} 与 skills/{skill_slug} 中查找 SKILL.md。"},
                    "args": {"type": "string", "description": "可选。传入技能的参数/用户原话片段，将出现在注入正文前的「本技能调用参数」段。"},
                },
                "required": ["skill_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workspace_skills_on_executor",
            "description": "查询指定执行端 workspace 下已记录的技能列表（Redis 字段 workspace_skills：执行端连接/心跳上报或 install 后合并）。纯服务端读取，不要求该端当前在线；多机在线且未设置当前对话默认执行端时须传 device_id。须先用 open_tool_packages 打开路径 /tools/skills 对应的工具包。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id（或可被 _resolve 的名称片段）；多台在线且会话未绑定时必填。"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_skills_on_registry",
            "description": "按自然语言/任务意图在技能 registry 中语义搜索（首阶段 ClawHub 向量检索），返回候选 slug、名称、版本与相关度分数。纯服务端请求 registry，**不需要**执行端在线。须先打开「Skills 工具包」/tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {
                    "registry": {"type": "string", "description": "技能 registry，首阶段仅 clawhub。", "enum": ["clawhub"]},
                    "query": {"type": "string", "description": "搜索语句，描述任务或所需能力。"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 25，最大 200。"},
                    "clawhub_site": {"type": "string", "description": "可选。ClawHub 站点根 URL，默认 https://clawhub.ai。"},
                },
                "required": ["registry", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_hot_skills_on_registry",
            "description": "浏览 registry 技能热榜/排序列表（如 trending、downloads、newest），用于用户尚无明确搜索词时的发现。纯服务端请求 registry，**不需要**执行端在线。须先打开 /tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {
                    "registry": {"type": "string", "description": "技能 registry，首阶段仅 clawhub。", "enum": ["clawhub"]},
                    "sort": {
                        "type": "string",
                        "description": "排序；默认 trending。可选 newest、downloads、rating（stars）、installs、installsAllTime。",
                    },
                    "limit": {"type": "integer", "description": "最多返回条数，默认 25，最大 200。"},
                    "clawhub_site": {"type": "string", "description": "可选。ClawHub 站点根 URL。"},
                },
                "required": ["registry"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_skill_detail_from_registry",
            "description": "拉取 registry 上某技能的详情（元数据、moderation、latest 等，不安装）。可选附带版本历史首页。纯服务端，**不需要**执行端在线。须先打开 /tools/skills。确定 slug 后用于装前审阅。",
            "parameters": {
                "type": "object",
                "properties": {
                    "registry": {"type": "string", "description": "技能 registry，首阶段仅 clawhub。", "enum": ["clawhub"]},
                    "skill_slug": {"type": "string", "description": "技能 slug（与 clawhub install <slug> 一致）。也可用 slug、package_slug、skill_name 或 skill。"},
                    "include_versions": {"type": "boolean", "description": "可选。为 true 时附带版本列表（分页首页）。"},
                    "versions_limit": {"type": "integer", "description": "可选。版本列表条数上限，默认 25，最大 200。"},
                    "clawhub_site": {"type": "string", "description": "可选。ClawHub 站点根 URL。"},
                },
                "required": ["registry", "skill_slug"],
            },
        },
    },
    # ── 云端全局技能工具 ──────────────────────────────────────────────────────
    {
        "type": "function",
        "function": {
            "name": "invoke_skill",
            "description": "激活**云端全局技能**（native 内置技能或用户已全局安装的纯提示词技能），把 SKILL.md 正文注入当前对话。**不需要执行端**；服务端直接从内存（native）或 Redis（用户全局）读取并注入。先用 list_global_skills 查看已有哪些云端技能；若所需技能未安装到云端，需用 install_global_skill（FlopsHub 技能）或 transfer_skill_to_global（从本地转移）安装后再 invoke。须先 open /tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_slug": {"type": "string", "description": "技能 slug（native 内置技能名或用户全局安装的技能名）。"},
                    "args": {"type": "string", "description": "可选。传给技能的参数或用户原话片段，会出现在注入正文前的「本技能调用参数」段。"},
                },
                "required": ["skill_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_global_skills",
            "description": "列出当前用户的云端全局技能（用户已全局安装）与所有 native 内置技能。纯服务端，不需执行端。须先 open /tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "install_global_skill",
            "description": "从 **FlopsHub**（第一方 registry）把一个**纯提示词技能**直接安装到用户云端全局（无需先装到本地）。若该技能在 FlopsHub 中标记为非纯提示词（is_pure_prompt=false），则拒绝并提示改用 install_skill_on_executor 安装到本地。安装成功后可用 invoke_skill 激活。须先 open /tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_slug": {"type": "string", "description": "FlopsHub 技能 slug。"},
                },
                "required": ["skill_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "transfer_skill_to_global",
            "description": "把**已在本地执行端安装**的技能「转移为全局安装」：服务端向执行端读取该技能的 SKILL.md 正文 → AI mini agent 评估是否为纯提示词技能 → 若是则写入用户云端全局（不删除本地版本）；若非纯提示词则拒绝并说明原因。需执行端在线；多机时传 device_id。须先 open /tools/skills。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_slug": {"type": "string", "description": "已在本地安装的技能 slug。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多台在线且会话未绑定时必填。"},
                    "skills_relative_path": {"type": "string", "description": "可选。相对 workspace_root 的技能目录；不填则自动在 .flops/skills/{slug} 与 skills/{slug} 中查找。"},
                },
                "required": ["skill_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_typer_test",
            "description": "【测试】在本地执行端模拟打字机：逐字输出 message，用于验证工具结果流式。需执行端实现并向 stream 推送 stdout_append。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。"},
                    "message": {"type": "string", "description": "要逐字输出的内容", "default": ""},
                    "delay_per_char": {"type": "number", "description": "每字间隔秒数", "default": 0.05},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_progress_test",
            "description": "【测试】在本地执行端模拟进度条：步进 total 步，用于验证工具结果流式更新。需执行端实现并向 stream 推送 set(progress/current/total)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。"},
                    "total": {"type": "integer", "description": "总步数", "default": 10},
                    "delay": {"type": "number", "description": "每步间隔秒数", "default": 0.3},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_flowdrive_download",
            "description": (
                "在本执行端把 FlowDrive 网盘文件或腾讯云 COS 直链下载到本机磁盘。"
                "ref 接受多种形态："
                "(1) 自身网盘路径（可选前导 `/`），如 `公司资料/产品手册.pdf`；"
                "(2) `drive://<userid|~>/<path>`（`~` 表示当前登录用户）；"
                "(3) `id=<UUID>`（严格、不含斜杠的 UUID 直引）；"
                "(4) FlowDrive 网页 URL `https://drive.xenotech.studio/<userid>/<path>`（跨用户须命中 publicShare 链）；"
                "(5) 腾讯云 COS HTTPS 直链（`*.myqcloud.com`，可不需登录态）。"
                "**禁止**：`drive://` 缺省 userid（必须显式给）、裸 UUID（必须用 `id=<UUID>` 形式）、其他域名 URL。"
                "output_path 可选；未给定时按 FlowDrive 元数据中的文件名落到 cwd；指向已有目录则在其下按推断文件名落盘。"
                "用于把指定网盘资源（自己的 / 别人公开分享的 / 直链）固定下载到这台执行端。需 executor.files.write。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端 device_id；多机时传或已 select 默认端。"},
                    "ref": {
                        "type": "string",
                        "description": "上述 5 种形态之一。例：`公司资料/foo.pdf`、`drive://steven/公司/x.pdf`、`drive://~/公司/x.pdf`、`id=6f9d8a3e-1c2b-4f5a-9abc-1234567890ab`、`https://drive.xenotech.studio/steven/公司/x.pdf`、`https://flowdrive-12345.cos.ap-shanghai.myqcloud.com/raw/x.bin?sign=...`。",
                    },
                    "output_path": {
                        "type": "string",
                        "description": "可选。本地保存路径（绝对或相对工作区根）。若指向已有目录，则在其下按推断文件名落盘；不传则以推断文件名落到 cwd。",
                    },
                },
                "required": ["ref"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_task_list",
            "description": "列出本机执行端当前内存中所有后台任务（local_exec_command 以 background=true 启动的进程），含 running / exited / killed 状态。**注册表在执行端本机内存里维护，执行端进程重启会清空**（不代表进程没了，只代表 Flops 看不到了）。可选 running_only 只看仍在跑的。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "running_only": {"type": "boolean", "description": "可选。true 表示只返回 status=running 的任务，默认 false 全部返回。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_task_stop",
            "description": "中止本机执行端上的一个后台任务。先 SIGTERM 整个进程组、等 grace_seconds 仍活就 SIGKILL（Windows 走 taskkill /F /T）。**优先使用本工具**而非自己写 `kill <pid>`——后者杀不掉孙进程。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "task_id": {"type": "string", "description": "要中止的后台任务 ID（local_exec_command background 返回的 task_id；也可由 local_task_list 拿到）。"},
                    "grace_seconds": {"type": "number", "description": "可选。SIGTERM 后等待秒数，默认 3。0 表示立即强杀。"}
                },
                "required": ["task_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_task_wait",
            "description": "**显式阻塞**等指定后台任务完成（最多 timeout_seconds 秒，上限 180）。已经退出的会立即返回。完成时返回 final_status / exit_code / log_tail，省一次 local_read_file。**仅当你确实需要在等结果再决定下一步**才用，否则继续 isMeta 通知模式。每个 wait 会占用执行端一个工作线程槽位，**并行 wait 数量请控制在 1~2 个**，避免阻塞其它本地工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "task_id": {"type": "string", "description": "要等待的后台任务 ID（local_exec_command background 返回的 task_id；也可由 local_task_list 拿到）。"},
                    "timeout_seconds": {"type": "number", "description": "可选。最长等待秒数，默认 30；执行端硬上限 180（超过被 clamp）。"}
                },
                "required": ["task_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_terminal_read",
            "description": "**只读**回看执行端上某个交互式终端（Cocoder 终端面板里用户自己开的那种）的 scrollback。**本工具永远不会向用户的 shell 写入任何输入**，只是把已经滚过去的输出解码成纯文本给你看。典型场景：用户在聊天里引用了一段终端输出（你会在 isMeta 的资源引用里看到 term_id 与 anchor_sha256），你想看那段前后的上下文；或用户说「看看我那个终端里跑成什么样了」。两种模式：`mode=\"tail\"` 取最后 lines 行（默认 200，上限 2000）；`mode=\"around\"` 用 anchor_sha256（对**规范化后**文本求的 sha256）在缓冲区里做内容寻址，命中后回它前 before 行、后 after 行——终端一直在滚，行号会漂，内容寻址才稳。anchor 不命中时返回 anchor_found:false 并**降级给出尾部内容**，不报错。终端已被杀/TTL 过期 → 返回 alive:false（结构化，不是错误）。输出里 TUI 全屏区段（vim/htop 等，进过 alternate screen）无法还原成文本，会被折叠成一行占位说明。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "term_id": {"type": "string", "description": "终端会话 ID。来自用户引用的资源里的 term_id；不知道有哪些终端时先用 local_terminal_list。"},
                    "mode": {"type": "string", "enum": ["tail", "around"], "description": "tail=取末尾若干行；around=按 anchor_sha256 内容寻址取上下文。默认 tail。"},
                    "lines": {"type": "integer", "description": "可选，仅 mode=tail。取末尾多少行，默认 200，上限 2000。"},
                    "anchor_sha256": {"type": "string", "description": "可选，仅 mode=around。锚点文本规范化后的 sha256 十六进制串（用户引用终端片段时由客户端算好一并带上）。"},
                    "anchor_text": {"type": "string", "description": "可选，仅 mode=around。直接给锚点原文（服务端自己规范化后求 sha256 再找）。与 anchor_sha256 二选一，都给时以 anchor_sha256 为准。"},
                    "nth_from_end": {"type": "integer", "description": "可选，仅 mode=around。同一段文本在缓冲区里重复出现时取倒数第几个匹配，默认 1（最靠后的那次）。"},
                    "before": {"type": "integer", "description": "可选，仅 mode=around。锚点之前取多少行，默认 40，上限 500。"},
                    "after": {"type": "integer", "description": "可选，仅 mode=around。锚点之后取多少行，默认 40，上限 500。"}
                },
                "required": ["term_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_terminal_send",
            "description": "向一个**已经开着的交互式终端**写入输入——可以是用户自己开的（Cocoder 终端面板里那种），也可以是你用 local_terminal_open 开的。**等价于在那个终端里敲了这些键**，因此**可能触发正在运行的命令**（回答 y/N 提问、给 REPL 喂一行代码、按回车让排队的命令跑起来），也可能打断它。两个输入通道：**文本用 `data`**（原样送进 PTY，末尾没有 `\\n` 就只是把字符放进那一行、不会执行），**控制键用 `keys`**（`keys=[\"ctrl_c\"]` 打断当前前台进程、`[\"ctrl_d\"]` 送 EOF、`[\"esc\"]`、`[\"tab\"]` 补全、`[\"enter\"]` 回车、方向键翻历史）。两者可同时给，**先写 data 再按 keys**（如 data=\"git status\" + keys=[\"enter\"]）；要**先打断再输入**请分两次调用，中间读一眼确认打断真的生效了。**默认写完立即返回、不回带输出**；想看这一下敲进去之后出了什么，传 `read_after_ms`（等若干毫秒把新增输出一并带回来）——REPL 里一问一答就靠它，别每次都另起一轮 local_terminal_read。注意终端**没有「命令执行完毕」的信号**：read_after_ms 到点就返回，命令可能还在跑，要接着看就再 local_terminal_read(mode=\"tail\")。何时用它、何时不用：交互式提示卡住了、要中断跑飞的进程、要在某个已有环境/已 cd 好的会话里接着敲，用它；只是想跑一条独立命令拿结果，用 local_exec_command（那才有 exit_code 与输出回传）。term_id 不知道就先 local_terminal_list。终端不存在或已退出会返回 ok:false，**它不会凭空开一个新终端**——要新终端用 local_terminal_open。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "term_id": {"type": "string", "description": "目标终端会话 ID。来自 local_terminal_open（你自建的，返回值里就有）/ local_terminal_list；**要写用户在 Cocoder 面板手开的终端、或会话重启后已丢失的 term_id，用根级 cocoder_workspace_state 查**；或用户引用终端片段时带的 term_id。必须是该执行端上当前活着的终端。"},
                    "read_after_ms": {"type": "integer", "description": "可选。写完后等这么多毫秒，把**这段时间内新产出的输出**一并回带（read_after.lines）。上限 15000，超了按上限截断。适合「敲一行、看结果」的交互：给 REPL 喂表达式、回答提问后确认它继续了、执行短命令后核对输出。**别拿它等长任务**——它只是定时到点就返回，不是等命令结束；长任务该用 local_exec_command(background=true)。不传则写完立即返回。"},
                    "data": {"type": "string", "description": "要写入的原始文本（与 keys 至少给一个）。**要执行一条命令必须自带结尾换行**（如 \"git status\\n\"，或用 keys=[\"enter\"]）。**Windows PowerShell 例外**：裸 `\\n` 在那里是续行不是提交（命令会卡在 PSReadLine 的 `>> ` 提示符不执行），回车得是 CR —— 执行端 core≥0.2.27 已自动把 data 里的 `\\n` 归一为回车（老版本请改用 keys=[\"enter\"]）。本参数是普通 JSON 字符串：`\\n` `\\t` `\\r` 这些**是**合法 JSON 转义，可以直接写；但 **JSON 没有 `\\x` 转义**——写 `\\x03` 要么让整个调用变成非法 JSON、要么被上游修成字面 `03` 敲进用户的 shell。**控制键一律用 keys 参数**（`keys=[\"ctrl_c\"]`），实在要在 data 里内嵌控制字符只能用 JSON 标准转义 `\\u0003`。单次上限 16KB，但终端自己的行编辑缓冲只有 ~1KB：**别塞超长的单行**（会被终端丢字节），长内容改用 local_write_file 落文件再在终端里执行它。"},
                    "keys": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "ctrl_c", "ctrl_d", "ctrl_z", "esc", "tab", "enter", "backspace",
                                "up", "down", "left", "right", "home", "end", "delete",
                                "page_up", "page_down",
                                "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
                            ],
                        },
                        "description": "要按的控制键，按顺序依次送出（与 data 至少给一个）。**这是发控制字符的正确姿势——完全不需要任何转义**：打断当前前台进程用 `[\"ctrl_c\"]`（等价 Ctrl+C），退出 REPL / 送 EOF 用 `[\"ctrl_d\"]`，挂起用 `[\"ctrl_z\"]`，退出 vim 插入模式用 `[\"esc\"]`，补全用 `[\"tab\"]`，回车用 `[\"enter\"]`，翻命令历史用 `[\"up\"]`。与 data 同时给时**先写 data 再按 keys**（data=\"git status\" + keys=[\"enter\"] = 敲完再回车）。",
                    }
                },
                "required": ["term_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_terminal_open",
            "description": (
                "在执行端上**新开一个长驻的真交互式终端**（PTY），返回 term_id；之后用 local_terminal_send 写输入、"
                "local_terminal_read 看输出、local_terminal_close 关掉。**只在需要「跨命令保持状态」或「程序要读 stdin」时用**："
                "① REPL（python / node / psql / redis-cli…）要反复求值并保留变量、保留加载了几十秒的数据；"
                "② ssh 会话连一次跑多条；③ `conda activate` / `source` / `cd` 之后的命令要继承环境；"
                "④ 程序会弹交互提问（密码、y/N、选项、`git rebase -i`）；⑤ 要 Ctrl+C 打断某个正跑着的东西；"
                "⑥ 程序需要真 TTY（彩色/进度条/全屏 UI 在管道下行为不同甚至拒跑）。"
                "**只是想跑一条命令拿结果，一律用 local_exec_command**——那条路才有 exit_code 和完整输出回传；"
                "**跑很久但不需要交互**（构建、训练、dev server）用 local_exec_command(background=true)，它有任务托管、"
                "完成通知和 local_task_stop。**终端没有退出码、也没有「命令跑完了」的信号**：要判断进度只能读输出尾部，"
                "写入时带上 read_after_ms 是最省回合的做法。**用完请 local_terminal_close**——会话是有限资源"
                "（和用户自己开的终端共用槽位），你最多同时持有 3 个；忘了关会白占着直到超时回收。"
                "开出来的终端默认也会出现在用户客户端的代码工作区里（show_in_workspace），用户点开就能看到你从头到尾干了什么、"
                "也能直接接手在里面敲——无头/CLI 环境下没有界面，但终端本身照常可用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "cwd": {"type": "string", "description": "可选。终端的初始工作目录（相对工作区根目录或绝对路径），解析口径与 local_exec_command 的 cwd 一致。不填用工作区根目录。目录不存在会直接报错，不会静默换目录。"},
                    "cols": {"type": "integer", "description": "可选。终端宽度（列），默认 80，范围 2~500。除非程序对宽度敏感（表格/进度条），否则不用传。"},
                    "rows": {"type": "integer", "description": "可选。终端高度（行），默认 24，范围 2~300。"},
                    "show_in_workspace": {"type": "boolean", "description": "可选，默认 true。true 时把这个终端同时挂进用户当前对话的代码工作区（Cocoder）终端面板，用户能看见并可直接接手；false 则只有你自己用（用户界面上不出现）。无头环境下本参数无副作用。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_terminal_close",
            "description": (
                "关掉一个终端会话（销毁 PTY 与其中的 shell，等价于用户点掉那个终端 tab）。"
                "**自己用 local_terminal_open 开的、以及用户自己开的，都能关**；返回里的 origin 告诉你刚关的是哪种。"
                "自己开的干完活就关：会话槽位和用户的终端共用，你最多同时持有 3 个。"
                "**关用户的终端要先看清楚**——那是他屏幕上正用着的 shell，里面可能跑着东西、"
                "存着一整个会话的上下文（已 cd 的目录、已激活的环境、REPL 里的变量），关了就没了、无法恢复。"
                "先用 local_terminal_list 看 origin、用 local_terminal_read 看它在干什么；"
                "除非用户明确要求（「把那个终端关了」）或你有充分把握它已经没用了，否则别动用户的终端。"
                "已经退出/不存在的 term_id 返回 ok:true（幂等，可安全重试）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"},
                    "term_id": {"type": "string", "description": "要关闭的终端会话 ID（local_terminal_open 返回的那个，或 local_terminal_list 里的任意一个）。"}
                },
                "required": ["term_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_terminal_list",
            "description": "列出执行端上当前存在的交互式终端会话：term_id / 是否存活 / 初始 cwd / 已缓冲行数 / 是否 attach 着客户端 / **origin**（user=用户自己开的，agent=你用 local_terminal_open 开的；只有后者能被 local_terminal_close 关掉）。用于「用户提到某个终端但没给 term_id」时先找到它，或核对自己还持有哪些终端没关。只读，不影响任何会话。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填则使用当前会话绑定的设备。"}
                },
                "required": []
            }
        }
    },
    # ── 内建浏览器（browser use）：仅桌面执行端（executor.browser 能力）可用 ──
    # 网页由 FlopsDesktop 内建 Chromium(WebContentsView) 渲染，用户可自己在浏览器 tab 里
    # 打开/登录网站；这些工具让 agent 操作用户当前看到的同一个浏览器。
    {
        "type": "function",
        "function": {
            "name": "local_browser_navigate",
            "description": "在内建浏览器里导航。传 url 打开某网址（会智能补 https://，非网址则当搜索词）；或传 action 做 back/forward/reload/stop。new_tab=true 则在新标签页打开 url。导航后默认等页面加载完再返回当前 url/title。**典型起手式**：先 navigate 到目标页，再 local_browser_read 看内容与可交互元素。需要登录的站点若用户已在浏览器里登录，会话自动复用。**若返回 `active_window_changed:true`**：这一步打开/切到了新标签页（常见于 target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要打开的网址或搜索词。与 action 二选一。"},
                    "action": {"type": "string", "enum": ["back", "forward", "reload", "stop"], "description": "导航动作，与 url 二选一。"},
                    "new_tab": {"type": "boolean", "description": "可选。true 时在新标签页打开 url。**与 window_id 互斥**——要在已有的某个窗口里导航就别传 new_tab，同时传会报错。"},
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID（须为带内建浏览器的桌面端）。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_read",
            "description": "读取内建浏览器当前活动标签页的快照：返回 url、title、可见正文文本（截断到 max_chars），以及**带 ref 编号的可交互元素清单**（链接/按钮/输入框等，每项含 ref/tag/label/value）。**click 与 type 都靠这里返回的 ref 定位元素**——所以操作前、或页面变化后，应先 read 拿到最新 ref（ref 会随每次 read 重排，别用旧的）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_chars": {"type": "integer", "description": "可选。正文最多返回多少字符，默认 6000。"},
                    "max_elements": {"type": "integer", "description": "可选。可交互元素最多返回多少个，默认 120。"},
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则读**当前活动标签页**（常态）。要读某个特定窗口时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）。只读操作不会切走用户正在看的标签页。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_click",
            "description": "点击当前页面上某个可交互元素。ref 来自最近一次 local_browser_read 返回的元素编号。优先走进程内 CDP 派发可信鼠标事件（兼容多数站点），失败降级到 JS click。点击后默认等一小会儿加载。若 ref 已失效（页面变过）会报错，此时先重新 read。**若返回 `active_window_changed:true`**：这一步打开/切到了新标签页（常见于 target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "integer", "description": "要点击的元素 ref 编号（来自 local_browser_read）。"},
                    "on_dialog": {
                        "type": "string",
                        "enum": ["ask", "accept", "dismiss"],
                        "description": (
                            "这一步若触发页面确认框（confirm/alert）时怎么答，**默认 ask**。"
                            "ask=按取消并把问题原文带回来给你看（安全，确认框拦住的动作没发生，可重试）；"
                            "accept=按确定；dismiss=按取消且不打算重试。"
                            "点「删除/清空/提交」这类按钮时，若已确定要执行就直接传 accept，省一次往返。"
                        ),
                    },
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["ref"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_handle_dialog",
            "description": (
                "应答页面弹出的 JS 对话框（alert / confirm）。accept=true 点「确定」，false 点「取消」。"
                "\n\n**什么时候需要它**：点了「删除」「提交」这类按钮后，很多站点会 confirm() 二次确认。"
                "这种对话框**不是 DOM**，read/query 看不到、click 也点不到。服务端已接管它，"
                "并把内容放进 local_browser_read / get_state / hover 返回值里的 `pendingDialog` 字段"
                "（形如 {type, message, url}）——看到它就说明有个框在等你应答，页面 JS 此刻是**暂停**的，"
                "**其余浏览器命令都会卡住直到你应答**。读一下 message 判断该点确定还是取消，然后调本工具。"
                "\n\n没人应答的话约 30 秒后会自动按「取消」处理，以免整个窗口卡死。"
                "\n\n注意：Electron 的内建浏览器**不支持 window.prompt**（页面调用它会直接报错），"
                "prompt_text 参数仅为协议完整性保留，不要指望靠它填写输入框。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "accept": {"type": "boolean", "description": "true=确定，false=取消。默认 true。"},
                    "prompt_text": {"type": "string", "description": "（保留，当前环境无效）prompt 的输入内容。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["accept"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_query",
            "description": (
                "按 CSS selector 或可见文本查找页面上的**任意**元素，并当场给它们分配 ref。"
                "\n\n**什么时候必须用它**：local_browser_read 返回的是「可交互元素」精简清单，"
                "判定规则必然有漏网之鱼——最典型的是 `div + 框架 onClick` 的列表项/卡片/表格行"
                "（侧栏对话条目、文件行、看板卡都是这种），它们在 read 的清单里根本不出现。"
                "此时**不要放弃、也不要猜坐标**：用本工具按 selector（如 `.conversation-item`）或"
                "按可见文本拿到 ref，之后 hover / click / type 照常使用。"
                "\n\nselector 与 text 二选一。text 匹配**包含**该文本的最内层元素（不会把外层容器一并返回）。"
                "返回每个元素的 ref / tag / class / label / rect / visible。"
                "\n\n**visible=false 是有用信息**，不是错误：说明元素存在但当前不可见（常见于 opacity:0 的"
                "悬停按钮），通常意味着要先 local_browser_hover 它的父行。"
                "\n\n注意：每次 read / query / hover 都会**重排 ref**，只有最近一次返回的 ref 有效。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {"type": "string", "description": "CSS 选择器，如 .conversation-item 或 [data-testid=row]。与 text 二选一。"},
                    "text": {"type": "string", "description": "可见文本（子串匹配，取最内层命中元素）。与 selector 二选一。"},
                    "limit": {"type": "integer", "description": "最多返回几个（默认 50，上限 200）。"},
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则读**当前活动标签页**（常态）。要读某个特定窗口时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）。只读操作不会切走用户正在看的标签页。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_hover",
            "description": (
                "把鼠标移到某个元素上并停住（只悬停、不点击），用于触发**只有 hover 才出现**的界面："
                "列表行末尾的操作按钮、卡片上的编辑/删除图标、导航栏的下拉菜单、tooltip。"
                "\n\n**典型范式（很常见，请记住）**：你 read 到一个列表，想删除其中某一行，但元素清单里"
                "根本没有「删除」按钮——因为它只在鼠标悬停该行时才渲染出来。此时不要瞎猜坐标，"
                "而是：① local_browser_hover(ref=<那一行的 ref>) → ② 本工具返回悬停后**刷新过的元素清单**，"
                "新冒出来的按钮就在里面 → ③ 对新按钮的 ref 调 local_browser_click。"
                "\n\n实现上派发真实鼠标移动事件（CDP），站点自己的 mouseenter 处理器会正常执行，"
                "因此后续 click 有效；不是靠改样式硬把元素显出来。ref 来自最近一次 local_browser_read；"
                "ref 失效（页面变过）会报错，此时先重新 read。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "integer", "description": "要悬停的元素 ref 编号（来自 local_browser_read）。"},
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["ref"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_type",
            "description": "向输入框/文本域/可编辑区输入文本。ref 指定目标元素（来自 local_browser_read）；不传 ref 则输入到当前焦点元素。默认 clear=true 先清空再输入。submit=true 时输入后回车提交（适合搜索框、登录框）。走进程内 CDP insertText，能正确触发 React 受控组件。**登录场景**：分别 type 用户名、密码，再点登录按钮（更稳）或对密码框 submit=true。**若返回 `active_window_changed:true`**（submit 后常见）：这一步打开/切到了新标签页（target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "integer", "description": "目标输入元素 ref（来自 local_browser_read）；不传则用当前焦点。"},
                    "text": {"type": "string", "description": "要输入的文本。"},
                    "submit": {"type": "boolean", "description": "可选。true 时输入后按回车提交。"},
                    "clear": {"type": "boolean", "description": "可选，默认 true。先清空原有内容再输入。"},
                    "on_dialog": {
                        "type": "string",
                        "enum": ["ask", "accept", "dismiss"],
                        "description": (
                            "这一步若触发页面确认框（confirm/alert）时怎么答，**默认 ask**。"
                            "ask=按取消并把问题原文带回来给你看（安全，确认框拦住的动作没发生，可重试）；"
                            "accept=按确定；dismiss=按取消且不打算重试。"
                            "点「删除/清空/提交」这类按钮时，若已确定要执行就直接传 accept，省一次往返。"
                        ),
                    },
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_scroll",
            "description": "滚动当前页面。direction: up/down 按 amount 像素滚动（默认 600），top/bottom 直达顶/底，left/right 横向滚动。返回滚动后的 y 与最大可滚动高度，据此判断是否到底。",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "top", "bottom", "left", "right"], "description": "滚动方向。"},
                    "amount": {"type": "integer", "description": "可选。up/down/left/right 时滚动的像素量，默认 600。"},
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["direction"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_screenshot",
            "description": "截取内建浏览器当前活动标签页的可视区域截图。**下一轮你就能直接看到这张图**（服务端会把它以视觉形态喂给下一次 LLM 调用）——用于确认页面实际长相、看验证码/图形、核对操作结果。想看某处细节可先 local_browser_scroll 定位再截。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则读**当前活动标签页**（常态）。要读某个特定窗口时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）。只读操作不会切走用户正在看的标签页。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_press_key",
            "description": "在当前焦点元素上按一个特殊键（进程内 CDP 派发）。支持 Enter/Tab/Escape/Backspace/ArrowUp/ArrowDown/ArrowLeft/ArrowRight。用于关闭弹层(Escape)、切换焦点(Tab)、下拉选择等。普通文本输入请用 local_browser_type。**若返回 `active_window_changed:true`**（Enter 提交后常见）：这一步打开/切到了新标签页（target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "键名，如 Enter、Tab、Escape、ArrowDown。"},
                    "on_dialog": {
                        "type": "string",
                        "enum": ["ask", "accept", "dismiss"],
                        "description": (
                            "这一步若触发页面确认框（confirm/alert）时怎么答，**默认 ask**。"
                            "ask=按取消并把问题原文带回来给你看（安全，确认框拦住的动作没发生，可重试）；"
                            "accept=按确定；dismiss=按取消且不打算重试。"
                            "点「删除/清空/提交」这类按钮时，若已确定要执行就直接传 accept，省一次往返。"
                        ),
                    },
                    "window_id": {"type": "string", "description": "可选。目标窗口 —— 不填则操作**你的当前标签页**（常态；即 local_browser_windows 里 agent_active=true 的那个）。要在某个特定窗口上操作时，填 local_browser_windows 返回的 window_id（形如 `dev-x:win-abc`，短写 `win-abc` 也接受）。只能指定**本对话**的窗口（含共享进本对话的）；别的对话的窗口会被拒绝。注意：在**用户屏幕上没显示的**标签上操作时他看不到过程（返回值会带 off_screen=true），完成后可用 local_browser_read 带同一个 window_id 确认结果。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["key"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_tabs",
            "description": "管理内建浏览器标签页。op=list 列出所有标签(id/title/url/active)；op=new 新建标签(可带 url)并切为你的当前标签；op=select 把你的当前标签切到指定 id；op=close 关闭指定 id 的标签。多数操作只需在当前标签上进行，一般 list 用于了解当前有哪些页面。**用完请收拾**：某个页面确定不再需要时用 op=close 关掉它——浏览器窗口是执行端机器上的真实资源(各占一个渲染进程)，长期堆积会占用对方机器的内存。只是暂时不看、后续还要回来用的页面则保留着，不必反复开关。\n\n**注意 op=new / op=select 切的是「你的」当前标签**（后续不带 window_id 的命令都落在它上面），不一定同时切换用户屏幕上显示的那一页：用户可以关掉「跟随 Agent」，自己浏览别的标签页，那时你新开的标签在后台打开、不打断他。返回里 activeId = 用户正在看的那个，agentActiveId = 你的当前标签。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["list", "new", "select", "close"], "description": "操作类型。"},
                    "id": {"type": "string", "description": "op=select/close 时的标签页 id（来自 op=list）。"},
                    "url": {"type": "string", "description": "op=new 时可选的初始网址。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["op"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_wait_change",
            "description": "等内建浏览器里的页面**发生变化**，而不是自己反复调 read 轮询。\n\n典型场景：页面弹出扫码框/验证码/需要用户在别处点确认——你无法推进，只能等真人做完那件事。做法是**先把画面给用户看**（local_browser_screenshot），说明要他做什么，然后调本工具等。\n\n**两种模式，用 background 控制**：\n· 默认 `background=false`（阻塞）：等到条件满足或超时才返回。适合「预期几秒到几十秒内一定会变」的等待，例如点了提交等跳转。**上限 180 秒**，且期间整轮对话被占住、用户插不进话，所以别拿它等人。\n· `background=true`（后台）：立即返回 `wait_id`，你可以继续做别的事；页面一变（或超时）你会收到一条通知消息。**等真人操作（扫码、手机确认、去别的设备处理）一律用这个**，超时可以给到几百秒。\n\n**超时不等于失败**：返回 `timed_out:true` 只是说这段时间内没动静。阻塞式超时了应当改用 `background=true` 再等，或者问用户一句，而不是原地重试。\n变化判定默认看「URL 变了」+「页面可见文字变了」（文字变化要连续两次采样一致才认，避免被页面上的时钟/轮播骗到）。知道具体元素时用 `selector_appears` / `selector_gone` 更准，例如等二维码节点消失。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "string", "description": "可选。等哪个窗口 —— 不填则等**你的当前标签页**（常态）。"},
                    "until": {
                        "type": "object",
                        "description": "变化条件，多个条件是**或**的关系（任一命中即返回）。不传则默认 {url_changed:true, text_changed:true}。",
                        "properties": {
                            "url_changed": {"type": "boolean", "description": "URL 变了就算（默认 true）。注意很多站点扫码成功并不换 URL，只是弹层消失，所以别只依赖它。"},
                            "text_changed": {"type": "boolean", "description": "页面可见文字变了就算（默认 true）。最通用；已做防抖（连续两次一致才认）。"},
                            "selector_appears": {"type": "string", "description": "可选。等这个 CSS 选择器**出现**（例如登录成功后才有的元素）。"},
                            "selector_gone": {"type": "string", "description": "可选。等这个 CSS 选择器**消失**（例如二维码/加载遮罩）。知道选择器时这条最准。"}
                        }
                    },
                    "timeout_seconds": {"type": "integer", "description": "等多久。阻塞式默认 90、上限 180；后台式默认 600、上限 1800。"},
                    "background": {"type": "boolean", "description": "true = 后台等待，立即返回 wait_id，结果稍后以通知消息送达。等真人操作请用 true。"},
                    "poll_interval_ms": {"type": "integer", "description": "可选。轮询间隔起始值，默认 1000ms，内部会自动退避到 3s。一般不用传。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_wait_cancel",
            "description": "取消一个用 `local_browser_wait_change(background=true)` 起的后台等待。传它返回的 wait_id。取消后不会再收到该等待的通知。等待已经结束或 id 不存在时返回 cancelled:false，不算错误。",
            "parameters": {
                "type": "object",
                "properties": {
                    "wait_id": {"type": "string", "description": "要取消的等待 id（来自 local_browser_wait_change 的返回值）。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。"}
                },
                "required": ["wait_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_windows",
            "description": "列出**当前对话**拥有/引用的浏览器窗口（资源注册表）。返回每个窗口的 window_id、owner（第一归属对话）、shared_with（共同引用的其它对话）、url、title、passive（是否站点自己弹出的被动窗口）、active、agent_active。用于了解本对话手上有哪些浏览器窗口，以及哪些是网站自己新开的。\n\n**active 与 agent_active 不是一回事**：active = **用户屏幕上**正在显示的那个窗口；agent_active = **你自己**的当前工作窗口（不带 window_id 的命令落在它上面）。用户可以关掉「跟随 Agent」自己浏览别的页面，这时两者就是不同的窗口——你在后台标签里干活不会打断他，也不必为此把他的视图切回来。\n\n**传窗口身份时用 window_id 这个字段**：形如 `dev-x:win-abc`，前缀标明它长在哪台执行端，所以你拿到就能直接用、不必再查一次是哪台机器；可原样传给任何接受 window_id 参数的工具。返回里的 local_id 是同一个窗口在执行端内部的短写法（`win-abc`），工具同样接受，但它不带机器信息，跨设备转述时优先用 window_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_window_conversations",
            "description": "反查一个浏览器窗口现在被哪些对话交互着。传 window_id（来自 local_browser_windows），返回 owner（第一归属对话）、shared_with（引用它的其它对话）、interacting（此刻正把它设为活动且在前台看的对话）、executor_id（它所在执行设备）、url/title。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "string", "description": "目标窗口 id。用 local_browser_windows 返回的 window_id 字段（完整形式 `dev-x:win-abc`）；短形式 `win-abc` 同样接受。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["window_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_share_window",
            "description": "把一个已存在的浏览器窗口共享给另一个对话（FlowDoc 式多对话共享）：该窗口随后同时属于原对话与目标对话，两边都能查到、都能操作同一个页面。传 window_id 与 target_conversation_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "string", "description": "要共享的窗口 id。用 local_browser_windows 返回的 window_id 字段（完整形式 `dev-x:win-abc`）；短形式 `win-abc` 同样接受。"},
                    "target_conversation_id": {"type": "string", "description": "共享到的目标对话 id。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["window_id", "target_conversation_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_unshare_window",
            "description": "取消某对话对一个共享窗口的引用（与 local_browser_share_window 相反）。窗口从目标对话解引用；若无任何对话再引用它，其浏览器窗口会被关闭释放。传 window_id 与 target_conversation_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "string", "description": "要解引用的窗口 id。用 local_browser_windows 返回的 window_id 字段（完整形式 `dev-x:win-abc`）；短形式 `win-abc` 同样接受。"},
                    "target_conversation_id": {"type": "string", "description": "从哪个对话解引用。"},
                    "device_id": {"type": "string", "description": "可选。目标执行端ID。不填用当前会话绑定设备。"}
                },
                "required": ["window_id", "target_conversation_id"]
            }
        }
    },
]


LOCAL_TOOL_CAPABILITY_REQUIREMENTS = {
    "local_exec_command": ["executor.command.exec"],
    "local_list_files": ["executor.files.list"],
    "local_search_files": ["executor.files.search"],
    "local_read_file": ["executor.files.read"],
    "local_stat_file": ["executor.files.read"],
    # 磁盘透镜：单列能力位（不复用 files.list），非模型工具，只经 /api/cocoder/disk_scan_* 调用。
    "local_disk_scan_start": ["executor.files.disk_scan"],
    "local_disk_scan_snapshot": ["executor.files.disk_scan"],
    "local_disk_scan_stop": ["executor.files.disk_scan"],
    "local_write_file": ["executor.files.write"],
    "local_edit_file": ["executor.files.write"],
    "local_file_to_attachment_url": ["executor.files.read"],
    # Cocoder 非文本预览：单列能力位（不复用 files.read），让老执行端在 UI 上被识别为
    # 「不支持预览」而不是调过去才撞 Unknown local tool。非模型工具，只经 /api/cocoder/preview_url 调用。
    "local_file_to_preview_url": ["executor.files.preview_url"],
    "local_url_to_workspace_file": ["executor.files.write"],
    "local_flowdrive_download": ["executor.files.write"],
    "local_detect_run_summary": ["executor.project.run_summary"],
    "install_skill_on_executor": ["executor.skills.install"],
    "invoke_skill_on_executor": ["executor.skills.invoke"],
    "list_workspace_skills_on_executor": [],
    "search_skills_on_registry": [],
    "list_hot_skills_on_registry": [],
    "get_skill_detail_from_registry": [],
    "local_cursor_agent": ["executor.cursor.agent"],
    "local_cursor_agent_list_sessions": ["executor.cursor.agent"],
    "local_claude_agent": ["executor.claude.agent"],
    "local_claude_agent_list_sessions": ["executor.claude.agent"],
    "local_task_list": ["executor.task.list"],
    "local_task_stop": ["executor.task.stop"],
    "local_task_wait": ["executor.task.wait"],
    "local_terminal_read": ["executor.terminal"],
    "local_terminal_list": ["executor.terminal"],
    # 写输入单列一位：老执行端只有读实现，沿用 executor.terminal 会把写工具也暴露给它们
    # （模型调了才在执行端撞 unknown tool）。执行端升级后自然带上这位。
    "local_terminal_send": ["executor.terminal.input"],
    # agent 自建/关闭终端再单列一位：同上，只有带 open_session 的执行端才该看得见这两个。
    "local_terminal_open": ["executor.terminal.open"],
    "local_terminal_close": ["executor.terminal.open"],
    # 内建浏览器（browser use）——桌面执行端专属
    "local_browser_navigate": ["executor.browser"],
    "local_browser_read": ["executor.browser"],
    "local_browser_click": ["executor.browser"],
    "local_browser_hover": ["executor.browser"],
    "local_browser_query": ["executor.browser"],
    "local_browser_handle_dialog": ["executor.browser"],
    "local_browser_type": ["executor.browser"],
    "local_browser_scroll": ["executor.browser"],
    "local_browser_screenshot": ["executor.browser"],
    "local_browser_press_key": ["executor.browser"],
    "local_browser_tabs": ["executor.browser"],
    "local_browser_windows": ["executor.browser"],
    "local_browser_window_conversations": ["executor.browser"],
    "local_browser_share_window": ["executor.browser"],
    "local_browser_unshare_window": ["executor.browser"],
    # 等待画面变化：**要求两位**。executor.browser 一位不能省——BROWSER_TOOL_NAMES 是从这张
    # 表里筛 "executor.browser" 派生的，少了它这两个工具就不吃「浏览器工具必须显式带
    # device_id」那道闸。executor.browser.wait 则把老执行端挡在外面：它们照报
    # executor.browser，却没有 wait.change 分支、也没有 /core/browser/wait_event 路由，
    # 后台式等待会静默失联（详见执行端 _capabilities 里的同名注释）。
    "local_browser_wait_change": ["executor.browser", "executor.browser.wait"],
    "local_browser_wait_cancel": ["executor.browser", "executor.browser.wait"],
    # 跨机中继（非 LLM 工具，无 schema）：远端 UI 经 /api/cobrowser/exec 直连本机浏览器，能力门同 browser。
    "local_browser_relay": ["executor.browser"],
    # 仅供 bg_tasks 详情 HTTP 端点内部使用，不进 agent 工具包
    "local_task_detail": ["executor.task.detail"],
    "local_typer_test": [],
    "local_progress_test": [],
    # 云端全局技能工具（纯服务端，无 executor 需求）
    "invoke_skill": [],
    "list_global_skills": [],
    "install_global_skill": [],
    # transfer_skill_to_global 需要读 executor 的文件
    "transfer_skill_to_global": ["executor.skills.invoke"],
}


# 浏览器工具集合：从能力表派生，新增浏览器工具自动纳入，不会漏同步。
#
# 这些工具**必须显式带 device_id**，不吃「会话默认执行端」的回落
# （见 tools/executor_target.py::browser_device_required_refusal）。浏览器窗口是物理上
# 长在某台机器上的资源，开在哪台必须是本次调用的明确选择；"默认用哪台"只留在前端视图层。
BROWSER_TOOL_NAMES = frozenset(
    name for name, caps in LOCAL_TOOL_CAPABILITY_REQUIREMENTS.items() if "executor.browser" in caps
)


LOCAL_EXECUTOR_TOOLS_BY_DOMAIN = {
    "/tools/on_executor/basic": [
        "local_exec_command",
        "local_list_files",
        "local_search_files",
        "local_read_file",
        "local_stat_file",
        "local_write_file",
        "local_edit_file",
        "local_file_to_attachment_url",
        "local_url_to_workspace_file",
        "local_detect_run_summary",
        "local_task_list",
        "local_task_stop",
        "local_task_wait",
        "local_typer_test",
        "local_progress_test",
    ],
    # 终端：需要显式打开。read 只要有 term_id 就能用（无害），但 list 会枚举用户所有终端会话，
    # 属于「主动窥视」；send 更进一步——它替用户按键；open 则是自己造一个长驻 shell。全部放进
    # 独立包，由用户/模型显式 open 后才可见（send/open 另有能力位 executor.terminal.input /
    # executor.terminal.open 把老执行端挡在外面）。
    "/tools/on_executor/cocoder": [
        "local_terminal_read",
        "local_terminal_list",
        "local_terminal_send",
        "local_terminal_open",
        "local_terminal_close",
    ],
    # 内建浏览器工具包（虚拟包：工具由桌面执行端提供，服务端无 handler）。
    "/tools/on_executor/cobrowser": [
        "local_browser_navigate",
        "local_browser_read",
        "local_browser_click",
        "local_browser_hover",
        "local_browser_query",
        "local_browser_handle_dialog",
        "local_browser_type",
        "local_browser_scroll",
        "local_browser_screenshot",
        "local_browser_press_key",
        "local_browser_tabs",
        "local_browser_windows",
        "local_browser_window_conversations",
        "local_browser_share_window",
        "local_browser_unshare_window",
        "local_browser_wait_change",
        "local_browser_wait_cancel",
    ],
    # 统一 subagent 工具包（与 executor 解耦：有些 agent 类型才需要 executor）
    "/tools/subagent": [
        "subagent_start",
        "subagent_continue",
        "subagent_find_sessions",
        "subagent_get_session",
        "subagent_stop",
    ],
    "/tools/flowdrive": ["local_flowdrive_download"],
}


# =====================================================================
# 资源节点能力工具（Phase 1：微信）。与 executor（local_*）平行的一条路由：
# 经 resource_node WS 的 INVOKE 帧下发到「当前用户绑定、且 capabilities 含 resource.wechat」
# 的资源节点执行。能力命名空间 resource.*（与 executor.* 分离）。
# 契约见 FlopsResourceNode/docs/ws-auth-protocol.md §8。
# =====================================================================
RESOURCE_NODE_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_list_accounts",
            "description": "列出用户资源节点上可用的微信账号资源。每个已登录的微信窗口 = 一个账号资源，返回 resource_id（后续所有微信工具用它指定目标）、account_key、key_source（wxid_dir=跨微信重启稳定；window=仅本次窗口有效）、status、session_count。多台节点、或要确保不发错账号时，先调本工具拿 resource_id；只有一台节点一个账号时可以省略，其它工具不带 resource_id 也能工作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_list_sessions",
            "description": "列出资源节点上微信的会话列表（左侧聊天列表里的好友/群）。返回每个会话的 name（会话名）、summary（列表里显示的摘要文本）、unread（是否有未读）。发消息前必须先调用本工具确认目标会话真实存在——resource_node_wechat_send 会在节点侧再次按 session_list 校验，猜测的名字会被 target_not_found 拒绝。本工具不占用微信窗口焦点，可以放心用来判断哪些会话有新消息。微信能力仅在「用户已在该资源节点登录 + 节点在 Windows 上、微信已登录且无障碍可用」时才可用；不可用时本工具不会出现在工具列表里。",
            "parameters": {
                "type": "object",
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "可选但推荐。目标微信账号资源 id，形如 wechat:{node_id}:{account_key}，由 resource_node_wechat_list_accounts 返回。带上它时节点会校验当前登录的还是不是同一个微信号，换号了直接报 account_mismatch，而不是把消息发错账号。"
                    },
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_read",
            "description": "读取指定微信会话里最后一条消息的文本。target_name 必须是 resource_node_wechat_list_sessions 返回过的会话名，否则 target_not_found。注意：节点侧读正文要切到该会话，会短暂占用微信窗口焦点（打断用户），所以别拿它对一堆会话连续轮询；想知道哪些会话有新消息，用 list_sessions 的 unread/summary。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_name": {
                        "type": "string",
                        "description": "会话名（须在 list_sessions 结果中存在）"
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "可选但推荐。目标微信账号资源 id，形如 wechat:{node_id}:{account_key}，由 resource_node_wechat_list_accounts 返回。带上它时节点会校验当前登录的还是不是同一个微信号，换号了直接报 account_mismatch，而不是把消息发错账号。"
                    },
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": [
                    "target_name"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_send",
            "description": "通过资源节点上的微信，向指定会话发送一条文本消息。必须先用 resource_node_wechat_list_sessions 确认 target_name 存在，不要凭空猜名字：节点侧会枚举 session_list 校验，target 不在列表会返回 target_not_found（附 available_sessions）。target_name 用会话在列表中显示的名字（好友备注名/群名）。这是不可撤回的对外动作：默认直接发出，不会二次确认——所以发之前自己想清楚发给谁、发什么，拿不准就先问用户。若用户在节点侧开启了确认门禁，则会先弹确认卡给他过目；被拒绝时不要换个说法重试，先问清楚要发什么。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_name": {
                        "type": "string",
                        "description": "目标会话名（须在 list_sessions 结果中存在）"
                    },
                    "text": {
                        "type": "string",
                        "description": "要发送的文本内容"
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "可选但推荐。目标微信账号资源 id，形如 wechat:{node_id}:{account_key}，由 resource_node_wechat_list_accounts 返回。带上它时节点会校验当前登录的还是不是同一个微信号，换号了直接报 account_mismatch，而不是把消息发错账号。"
                    },
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": [
                    "target_name",
                    "text"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_resolve_link",
            "description": "把微信里的**链接卡片**（消息显示成 [Link] 标题+来源的那种卡片）解析成真实 URL。解析的是该会话当前可见消息里**最近的一条**链接卡片。卡片的 URL 在微信界面上根本不显示、也读不出来，所以节点是靠「右键卡片 → 用默认浏览器打开 → 从地址栏读回地址」拿到的——这意味着三个真实代价，调用前想清楚值不值：① 会在用户电脑上弹出/切到浏览器并打开一个标签页（读完自动关掉，用户自己的其它标签页不动）；② 会抢走窗口焦点约 1 秒；③ 会把这个会话标记成已读。所以别拿它扫一堆会话，只在用户确实想知道某个链接是什么、或你需要打开它的内容时才用。常态约 1 秒返回；浏览器没在运行时要等冷启动，约 7 秒，返回里 cold_start=true。拿到的是卡片的原始链接（可能是 b23.tv 这类短链），要看内容再自行抓取。错误：no_link_card（这个会话里没有链接卡片）、resolve_timeout（浏览器没在时限内显示出地址）、unsupported_browser（用户的默认浏览器不是 Chrome/Edge 这类 Chromium 浏览器，读不了地址栏）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_name": {
                        "type": "string",
                        "description": "会话名（须在 list_sessions 结果中存在）"
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "可选但推荐。目标微信账号资源 id，形如 wechat:{node_id}:{account_key}，由 resource_node_wechat_list_accounts 返回。带上它时节点会校验当前登录的还是不是同一个微信号。"
                    },
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": [
                    "target_name"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_watch",
            "description": "给某个微信会话挂一个新消息监听器，然后**立刻返回** watch_id——不要在这里等消息。之后那个会话一有新消息，系统会主动以 isMeta 消息通知你（对话正在跑就直接插进来；对话已经停了会把它唤醒），通知里带会话名、发信人和正文。体验和 local_exec_command(background=true) 一样：委托出去、该干嘛干嘛、有结果自然会找你。监听是持续的，直到你 resource_node_wechat_unwatch，或节点/微信下线。read_body=true（默认）时会读消息正文——节点为此要短暂切到该会话，只在用户空闲时才动手；用户一直在用电脑就先只推元信息（正文标记为 deferred），别当成消息是空的。同一会话重复挂多个监听没有意义，挂之前先用 resource_node_wechat_list_watches 看看。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_name": {
                        "type": "string",
                        "description": "要监听的会话名（须在 list_sessions 结果中存在）"
                    },
                    "read_body": {
                        "type": "boolean",
                        "description": "可选，默认 true。是否读消息正文（要短暂占用微信窗口焦点）。只想知道「有人发消息了」就设 false，更不打扰用户。"
                    },
                    "wake": {
                        "type": "boolean",
                        "description": "可选，默认 true。对话已经停了时，新消息是否唤醒这个对话让你立刻处理。设 false 则消息排队，等用户下次说话时你才看到。"
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "可选但推荐。目标微信账号资源 id，形如 wechat:{node_id}:{account_key}，由 resource_node_wechat_list_accounts 返回。带上它时节点会校验当前登录的还是不是同一个微信号，换号了直接报 account_mismatch，而不是把消息发错账号。"
                    },
                    "node_id": {
                        "type": "string",
                        "description": "可选。目标资源节点 node_id。传了 resource_id 就不必再传；多台节点具备微信能力且未传 resource_id 时必填。"
                    }
                },
                "required": [
                    "target_name"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_unwatch",
            "description": "撤掉一个微信新消息监听器。撤掉后该会话的新消息不再通知你。watch_id 来自 resource_node_wechat_watch 的返回或 resource_node_wechat_list_watches。用户说「不用再盯着了」「别再提醒我」时就调它——别放着不管，监听会一直占着节点资源。",
            "parameters": {
                "type": "object",
                "properties": {
                    "watch_id": {
                        "type": "string",
                        "description": "要撤掉的监听 id"
                    }
                },
                "required": [
                    "watch_id"
                ]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "resource_node_wechat_list_watches",
            "description": "列出当前挂着的微信监听器。默认只列**本对话**挂的；all_conversations=true 可以看这个账号下所有对话挂的。返回 watch_id、会话名、所在节点、read_body/wake 设置、创建时间。挂新监听前先看一眼，避免同一个会话重复挂。",
            "parameters": {
                "type": "object",
                "properties": {
                    "all_conversations": {
                        "type": "boolean",
                        "description": "可选，默认 false。true 则列出你（当前用户）所有对话挂的监听，不只本对话。"
                    }
                },
                "required": []
            }
        }
    }
]

RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS = {
    "resource_node_wechat_list_accounts": [
        "resource.wechat"
    ],
    "resource_node_wechat_list_sessions": [
        "resource.wechat"
    ],
    "resource_node_wechat_read": [
        "resource.wechat"
    ],
    "resource_node_wechat_send": [
        "resource.wechat"
    ],
    "resource_node_wechat_resolve_link": [
        "resource.wechat"
    ],
"resource_node_wechat_watch": [
        "resource.wechat"
    ],
    "resource_node_wechat_unwatch": [
        "resource.wechat"
    ],
    "resource_node_wechat_list_watches": [
        "resource.wechat"
    ]
}

RESOURCE_NODE_TOOLS_BY_DOMAIN = {
    "/tools/on_resource_node/wechat": [
        "resource_node_wechat_list_accounts",
        "resource_node_wechat_list_sessions",
        "resource_node_wechat_read",
        "resource_node_wechat_send",
        "resource_node_wechat_resolve_link",
        "resource_node_wechat_watch",
        "resource_node_wechat_unwatch",
        "resource_node_wechat_list_watches"
    ]
}


# ── 跨对话访问工具（把其他 Flops 对话当作 sub agent 候选）——挂 /tools/subagent 域，纯服务端 ──
# 与 subagent_* 执行体系并列：list_conversations 列全部对话当候选；request_conversation_access
# 拿某对话内容——自己 spawn 的加密子对话（父 meta 有镜像 key）或自己的明文对话=免授权直读（档 A）；
# 他人/无凭据的加密对话=需用户在客户端授权、客户端帮忙解密回传（档 B，见 access/decision 端点）。
TOOL_LIST_CONVERSATIONS: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_conversations",
        "description": "【已废弃·请改用 subagent_find_sessions(agent_type=flops, scope=all)】列出全部 Flops 对话已收敛进 subagent_find_sessions 的 scope=all（同样的加密标题挂起授权流）。本工具保留仅作迁移期兼容。列出当前用户的全部 Flops 对话作为可访问/可委托候选，返回 id/更新时间/标题/是否加密/title_source/是否本对话自 spawn 子对话；有加密标题不可见时挂起请用户授权批量解密（request_title_decrypt=false 关掉）。要看某对话内容改用 subagent_get_session(agent_type=flops, session_id=对话id)。",
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "可选。按标题/预览关键词过滤（对明文标题 + 已授权解密缓存的标题生效；仍是密文的加密标题匹配不到）。"},
                "encrypted_only": {"type": "boolean", "description": "可选。true 只列加密对话。"},
                "request_title_decrypt": {"type": "boolean", "description": "可选，默认 true。有加密标题不可见时是否触发『请用户授权批量解密标题』的客户端弹窗。只想要 id、不想打扰用户时传 false。"},
                "limit": {"type": "integer", "description": "可选。最多返回条数，默认 50，最大 200。"}
            },
            "required": []
        }
    }
}

TOOL_REQUEST_CONVERSATION_ACCESS = {
    "type": "function",
    "function": {
        "name": "request_conversation_access",
        "description": "【已废弃·请改用 subagent_get_session(agent_type=flops, session_id=目标对话id)】读取另一个 Flops 对话的内容已收敛进 subagent_get_session 的 flops 分支（同样的免授权直读/无钥挂起授权两档）。本工具保留仅作迁移期兼容，行为与 subagent_get_session 一致。请求读取另一个 Flops 对话的内容：档 A（本对话自 spawn 的加密子对话或本用户明文对话）直接返回内容；档 B（无可达密钥的加密对话）挂起本轮请用户授权后续起拿到内容。",
        "parameters": {
            "type": "object",
            "properties": {
                "target_conversation_id": {"type": "string", "description": "要访问的目标对话 id（来自 list_conversations）。"},
                "reason": {"type": "string", "description": "访问理由（会展示给用户看，档 B 授权弹窗里说明『agent 想访问 XX 用于 …』）。"},
                "limit": {"type": "integer", "description": "可选。返回消息条数上限（取尾部），默认 20，最大 100。"}
            },
            "required": ["target_conversation_id", "reason"]
        }
    }
}
