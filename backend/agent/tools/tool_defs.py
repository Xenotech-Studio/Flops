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
    'TOOL_CONVERSATION_SUBSCRIPTION',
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
    import config as _cfg_sr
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
    {'type': 'function',
     'function': {'name': 'subagent_list_models',
                  'description': '查询同一 agent_type/设备/工作目录下的 CLI 或 Flops 用户渠道模型目录。models[].id 原样用于 start/continue '
                                 '的 model。目录不保证账号调用权限；已知拒绝项会排除。不会发送推理请求。',
                  'parameters': {'type': 'object',
                                 'properties': {'agent_type': {'type': 'string',
                                                               'enum': ['claude', 'cursor', 'codex', 'agy', 'flops']},
                                                'device_id': {'type': 'string',
                                                              'description': '沿用 start 的设备选择；CLI 必须在目标设备查询，flops '
                                                                             '忽略。'},
                                                'cwd': {'type': 'string',
                                                        'description': '沿用 start 的目录解析；目录配置可影响 CLI '
                                                                       '模型，建议绝对路径。flops 忽略。'},
                                                'refresh': {'type': 'boolean',
                                                            'default': False,
                                                            'description': '重新调用提供方查询机制；提供方内部缓存无法强制失效时会明确标注。'}},
                                 'required': ['agent_type']}}},
    {
        "type": "function",
        "function": {
            "name": "local_document_parse",
            "description": "document-parse：在执行端只读解析 PDF/DOCX（含聊天附件 COS HTTPS URL）。path/file_path/url 三选一，本地路径沿用工作区规则；URL 临时下载后清理。返回 metadata、blocks 和全文 text；index 从 0 开始，char_start/char_end 为全文 Unicode 字符的左闭右开偏移，块间两个换行。PDF page 从 1 开始；DOCX 无渲染页码，page/page_count 为 null。无 OCR、不写回；锚点仅适用于 metadata.sha256 对应的文档版本。上限 50 MiB。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "本地文件路径或 HTTPS URL"
                    },
                    "file_path": {
                        "type": "string",
                        "description": "path 的别名"
                    },
                    "url": {
                        "type": "string",
                        "description": "COS 或公网 HTTPS 下载链接"
                    },
                    "device_id": {
                        "type": "string",
                        "description": "可选目标执行端 ID"
                    }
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
            "description": "新开一个 subagent 会话。`title` 必填非空白（独立于 `prompt`）；返回 `session_id` 供 `subagent_continue` 续接。`agent_type`：claude/cursor/codex/agy（执行端本地 CLI，须执行端在线且具备对应 `executor.<type>.agent` 能力，适用 cwd/device_id/model）、flops（云端新 Flops 对话）。\n\n`track` 必填且无默认：sync=阻塞等结果（仅本地 CLI）；notify=异步开启、完成通知本对话；none=异步不追踪。flops 仅支持 notify/none。需已打开 /tools/subagent。\n\n`image_urls`（仅 flops）：传入 COS HTTPS 图片直链（最多 4 张）并在 prompt 说明上下文。Flops 跨对话返回 `authorization`（not_required/pre_existing/just_granted）与 `authorized_at`（无需或未知时为 null）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "pattern": "\\S", "description": "必填，非空白显式标题。建议中文≤15字/英文≤30字母，简洁且有区分度；仅建议，不硬限。"},
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "codex", "agy", "flops"], "description": "子 agent 类型：claude、cursor、codex、agy=Antigravity CLI，flops=新开 Flops 对话。agy 的代理仅每次从服务器 config.py 注入，不写本机配置。"},
                    "track": {"type": "string", "enum": ["sync", "notify", "none"], "description": "必填，结果关注度/执行模式：sync=阻塞等结果（仅 claude/cursor/codex）；notify=异步、完成主动通知本对话；none=异步、不追踪、需主动查。无默认，每次必须显式给出。"},
                    "message_id": {"type": "string", "description": "可选，Codex / Claude：重试时沿用同一 ID 与相同正文/选项，避免重复送达；省略时由工具调用生成。"},
                    "prompt": {"type": "string", "description": "发给子 agent 的任务描述（图文结合时也在这里写清楚要它对图做什么）。"},
                    "image_urls": {"type": "array", "items": {"type": "string"}, "description": "可选，仅 flops 型有效。要发给子 agent 看的图片 COS HTTPS 直链数组（最多 4 张）。放这里的图会作为子 agent 首条消息的视觉内容被它看到；必须是可公网访问的 https 直链（用户发的图 / local_file_to_attachment_url 的结果）。子 agent 的模型需具备视觉能力，或它可用 read_image 工具旁路看。claude/cursor/codex 型忽略本参数。"},
                    "agent_id": {"type": "string", "description": "可选，仅 flops 型有效。让子对话绑定哪个 agent（人设/记忆来源）。**不填＝与本对话保持一致**（绝大多数情况都不用填）。只有要让子对话用**另一个** agent 的身份时才指定；若那个 agent 是加密 agent 且本对话没有它的密钥，本次调用会挂起并请用户授权，批准后自动续跑建起子对话。"},
                    "device_id": {"type": "string", "description": "可选。claude/cursor/codex 的目标执行端 ID；多机在线时必填或先 select_default_executor_for_current_session。flops 型忽略。"},
                    "cwd": {"type": "string", "description": "可选。claude/cursor/codex 的工作目录，**建议绝对路径**（如 /home/ubuntu/e-store-servers），避免相对路径被拼到 workspace_root 后出错；也可相对 workspace_root。flops 型忽略。"},
                    "model": {"type": "string", "description": "可选。子 agent 使用的模型（claude：sonnet/opus/haiku 或完整名；cursor：auto/claude-4/gpt-5 等；codex：codex 支持的模型名；flops：Flops 模型 id）。不填用其默认。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。claude/cursor/codex：流式连续无新输出超过该秒数则结束，上限86400；不填默认3600。flops 型忽略。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。claude/cursor/codex：总运行时长上限（秒），0=不按总时长截断，上限86400。flops 型忽略。"}
                },
                "required": ["agent_type", "track", "prompt", "title"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_continue",
            "description": "在已有 subagent 会话内续接/追加任务（传同 `agent_type` 与原 `session_id`）。禁传 `title`；可选 `update_title` 随必填 `prompt` 改名。Codex 工作中自动走原生 steering，`delivery.status=accepted` 仅表接收、`execution_status=completed` 才表完成；`unknown` 先查原会话，勿换 `message_id` 盲重发；忙时不可切 model/cwd。需已打开 /tools/subagent。\n\n`track` 必填且每次显式指定、不继承上次（sync 仅本地 CLI；flops 仅 notify/none）。`image_urls`（仅 flops）可补发 COS HTTPS 图片直链。\n\nflops 型 `session_id` 可为任意 Flops 对话：有钥直投；缺钥加密对话或加密 agent 时本轮挂起请用户授权（可选 `reason`），批准后自动续跑、拒绝则返回拒绝，无需重试。授权结果以 `authorization`（just_granted/pre_existing/not_required）及 `authorized_at` 判断，勿用 grade/access 代替；待决/失败按 status/error 判断。",
            "parameters": {
                "type": "object",
                "properties": {
                    "update_title": {"type": "string", "pattern": "\\S", "description": "可选，随消息更新非空白标题，省略保持原名；建议中文≤15字/英文≤30字母，不硬限。禁止 title 字段，prompt 仍必填。"},
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "codex", "agy", "flops"], "description": "与被续接会话相同的子 agent 类型。"},
                    "session_id": {"type": "string", "description": "要续接的会话 ID（上一轮返回的 session_id；flops 型可为任意 Flops 对话 id）。"},
                    "track": {"type": "string", "enum": ["sync", "notify", "none"], "description": "必填（每次显式，不继承上次）：sync=阻塞等它跑完、结果直接在返回里、在父对话内联可见（仅 claude/cursor/codex）；notify=后台续接、立刻返回不阻塞本轮、完成后通知你；none=后台续接、不追踪、需主动 subagent_get_session 查。想接着后台跑就传 notify，想这轮就等到结果传 sync。flops 型只支持 notify/none。"},
                    "prompt": {"type": "string", "description": "本轮追问/追加任务内容。"},
                    "reason": {"type": "string", "description": "可选，仅 flops 型向无钥加密对话发消息时用：会展示在授权弹窗里说明『agent 想向 XX 对话发消息用于 …』。"},
                    "image_urls": {"type": "array", "items": {"type": "string"}, "description": "可选，仅 flops 型有效。本轮追加给子 agent 看的图片 COS HTTPS 直链数组（最多 4 张），用法同 subagent_start。claude/cursor/codex 型忽略。"},
                    "device_id": {"type": "string", "description": "可选。executor 类型的目标执行端 ID;应与该会话所在执行端一致。"},
                    "cwd": {"type": "string", "description": "可选。工作目录，建议绝对路径；续接通常可不传，执行端会按 session 自动定位原始 cwd。"},
                    "model": {"type": "string", "description": "可选。模型，同 subagent_start。"},
                    "stream_idle_timeout_seconds": {"type": "integer", "description": "可选。同 subagent_start。"},
                    "timeout_seconds": {"type": "integer", "description": "可选。同 subagent_start。"},
                    "message_id": {"type": "string", "description": "可选，Codex / Claude。一次消息的幂等 ID；重试同一输入必须复用，换正文/选项必须换 ID。省略时自动使用工具调用 ID。送达 unknown 时先查原会话，不得盲目重发。"},
                    "force": {"type": "boolean", "description": "可选，默认 false。Codex 始终走原生 steering，force 不会接管旧 exec 或启动第二 writer。claude/cursor 型：该会话上一轮后台 task 仍在跑时，本工具会拒绝（error_code=subagent_session_busy）而不是并发开第二个进程——同一会话并发会让 codex 报 active writer 冲突、让 claude 重复干活。**只有你已确认它确实停了/卡死**（如 subagent_get_session 返回 running=false）才传 true 顶替；「执行端离线」「还没收到完成通知」都不是重派的理由。"}
                },
                "required": ["agent_type", "session_id", "track", "prompt"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_find_sessions",
            "description": "查找已有的 subagent 会话（用于用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」「还在跑的有哪些」时定位）。按 agent_type 去对应后端实时查（claude→读执行端 ~/.claude 原生会话；codex→读执行端 codex 原生会话），返回 session_id、标题、首条 prompt 摘要、更新时间、消息数、是否运行中；据此对选中的 session_id 调 subagent_get_session 看内容或 subagent_continue 续接。支持多字段组合筛选。需已打开 /tools/subagent。\n\n**flops 型的 scope（范围）**：scope=spawned（默认）只列注册的 subagent 会话（本用户经 subagent_start 起的 Flops 子对话）；scope=all 列**全部** Flops 对话（不限 subagent，把任意对话当可编排候选，返回 conversations 列表含 id/标题/是否加密），其中**加密对话的标题需用户授权才能看到明文**——有不可见标题时本次调用会挂起并请用户在客户端授权批量解密（可传 request_title_decrypt=false 只取 id 不触发弹窗）。scope=all 取代了旧的 list_conversations。\n\nFlops 跨对话操作成功返回 authorization（not_required=本次操作无需授权；pre_existing=复用历史批准的凭证；just_granted=本次刚批准）和 authorized_at（批准记录中的时间；无需授权或历史时间未知时为 null）。titles_decision 保留 approve/reject 的决策结果含义，不表示授权发生时间；标题已可用的历史凭证会直接复用。scope=spawned 只列登记元信息，authorization=not_required。",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "codex", "agy", "flops"], "description": "要查的子 agent 类型。"},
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
            "strict": False,
            "description": (
                "查看已知 session_id 的会话。需打开 /tools/subagent。"
                "claude/cursor/codex/agy 读执行端原生 transcript，省略 mode 默认 outline；"
                "grok 读取 X 研究结果，仅用 limit 控制尾部消息数。"
                "\n\nFlops：普通读取或 @对话 整对话引用必须属于当前用户，且省略 msg_id、run_id（勿传空串或占位值）。"
                "推荐显式 mode=outline，按用户消息及其后所有回复和工具消息分轮，"
                "total_blocks 是轮数，按 next_offset 翻页。range 用 offset/limit 或只用 tail；grep 用 keyword，"
                "可带 context，offset/limit 对展开并去重后的匹配轮次分页。full 首次最多 30 轮，余下改用 range。"
                "轮内正文及工具详情有上限，见 truncated。省略 mode 保留旧式尾部 20 条消息读取，可用 limit 调整。"
                "\n\nFlops 精确引用：只传 session_id 和一个真实 msg_id（用户消息）或 run_id（完成工作），另一个省略。"
                "勿填 /、空占位或猜 ID；mode 等参数对精确引用无效。失败看 fields/hint，保持原读取范围。"
                "\n\nFlops 普通读取缺少密钥时按原授权流程挂起，等待自动续跑；精确引用失效时重新取得原引用。"
                "授权结果用 authorization（just_granted/pre_existing/not_required）及 authorized_at 判断，"
                "待决或失败用 status/error 判断。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_type": {"type": "string", "enum": ["claude", "cursor", "codex", "agy", "flops"], "description": "会话所属的子 agent 类型。"},
                    "session_id": {"type": "string", "description": "要查看的会话 ID（来自 subagent_find_sessions / subagent_start 返回）。"},
                    "msg_id": {"type": "string", "description": "可省略，仅 Flops 精确读取用户消息。从引用原样复制 msg_id；普通整对话读取或使用 run_id 时完全省略，勿传空串、/、null 或占位值。"},
                    "run_id": {"type": "string", "description": "可省略，仅 Flops 精确读取已完成工作及其工具调用/结果。从引用或通知复制 run_id；普通整对话读取或使用 msg_id 时完全省略，勿传空串、/、null 或占位值。旧 run 失效时保持原范围。"},
                    "device_id": {"type": "string", "description": "可选。executor 类型的目标执行端 ID。"},
                    "cwd": {"type": "string", "description": "可选。该会话所在工作目录，建议绝对路径；给定可加速定位。"},
                    "mode": {"type": "string", "enum": ["outline", "range", "grep", "full"], "description": "Flops 普通读取建议 outline，省略时保留旧式尾部读取；CLI 默认 outline。range 取区间，grep 按词搜索，full 有上限。精确引用和 grok 省略。"},
                    "offset": {"type": "integer", "description": "从 0 起。Flops outline/range 对轮次分页，grep 对命中及上下文轮次分页；CLI 仅 range 使用。"},
                    "limit": {"type": "integer", "description": "Flops 普通无 mode 为尾部消息数（默认 20），显式 outline/range/grep 为轮数（默认 30；outline 上限 100，range/grep 上限 30）；CLI range 为步数；grok 为尾部消息数。"},
                    "tail": {"type": "integer", "description": "仅 range。取最后 N 步（Flops 为 1–30 轮）；使用 tail 时省略 offset 和 limit。"},
                    "keyword": {"type": "string", "description": "仅 grep。大小写无关的字面子串，匹配消息文本、工具名、工具参数和工具结果文本。"},
                    "context": {"type": "integer", "description": "仅 grep。每个命中前后附带的相邻步数（Flops 为轮数），默认 0，上限 10。"}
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
            "strict": False,
            "description": "在内建浏览器里导航。传 url 打开某网址（会智能补 https://，非网址则当搜索词）；或传 action 做 back/forward/reload/stop。**url 与 action 严格二选一（互斥，同时传会报错）**；new_tab=true 仅配合 url 在新标签页打开，**与 action、window_id 互斥**。导航后默认等页面加载完再返回当前 url/title。**典型起手式**：先仅传 url navigate 到目标页，再 local_browser_read 看内容与可交互元素。需要登录的站点若用户已在浏览器里登录，会话自动复用。**若返回 `active_window_changed:true`**：这一步打开/切到了新标签页（常见于 target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要打开的网址或搜索词。**与 action 互斥**——打开网页只传 url，不要同时传 action（同时传会报错）。"},
                    "action": {"type": "string", "enum": ["back", "forward", "reload", "stop"], "description": "在已有页面上执行的导航动作，**与 url、new_tab 互斥**——打开新网址时不要传 action。"},
                    "new_tab": {"type": "boolean", "description": "可选。true 时在新标签页打开 url（必须配合 url）。**与 action、window_id 互斥**——同时传会报错。"},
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
            "name": "local_browser_console",
            "description": (
                "查询或显式清空内建浏览器普通网页的 Console 日志。action 缺省为 query，保持旧调用兼容；"
                "clear 清空整个目标窗口缓冲，不接受查询筛选参数。数据从该窗口当前本机 session 创建时开始采集，"
                "只保存在 Desktop 内存中的有界环形缓冲区；窗口休眠、关闭或应用重启后即丢失，不采集无痕窗口。"
                "只能读取本对话拥有或明确共享给本对话的窗口，不切换用户标签。返回 capture_id、capture_started_at、"
                "查询可覆盖全部、当前或指定 document_seq。序号、清空代次/边界、dropped_entries 与 truncated 用于判断采集起点和缺口；"
                "此工具不会执行 JavaScript、向页面注入代码或开启远程调试；它也不能查询网络目标。"
                "level 为 debug/info/log/warn/error；明显的未捕获异常以 type=exception 标注，其余为 type=console。"
                "日志可能含页面敏感信息，仅在确有诊断需要时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": ["string", "null"], "description": "可选。目标普通窗口；不填或 null 则读本对话的当前活动标签。只能访问本对话拥有或共享进本对话的窗口。"},
                    "action": {"type": "string", "enum": ["query", "clear"], "default": "query", "description": "可选。query=查询（默认，兼容旧调用）；clear=显式清空目标窗口的整个 Console 内存缓冲，并忽略严格工具网关可能补入的查询字段。"},
                    "levels": {"type": ["array", "null"], "items": {"type": "string", "enum": ["debug", "info", "log", "warn", "error"]}, "description": "可选；null/空数组等同不筛选。只返回这些级别。"},
                    "since_seq": {"type": ["integer", "null"], "minimum": 0, "description": "可选；null 等同不提供。只返回 seq 大于此值的日志，用于增量读取。"},
                    "limit": {"type": ["integer", "null"], "minimum": 1, "maximum": 100, "description": "可选；null 使用默认值。最多返回条数，默认 50、上限 100；另有 64 KiB 输出上限。"},
                    "document_scope": {"type": ["string", "null"], "enum": ["all", "current", "specified", None], "default": "all", "description": "可选，仅 query；null 等同 all。all=全部文档代次（默认、兼容旧调用）；current=以本次查询开始时的当前 document_seq 筛选；specified=按 document_seq 精确筛选。"},
                    "document_seq": {"type": ["integer", "null"], "minimum": 0, "description": "可选，仅 query 且 document_scope=specified 时必须提供；all/current/clear 会忽略 null 或网关填充值。文档代次来自此前查询结果。"},
                    "device_id": {"type": ["string", "null"], "description": "可选。目标执行端ID；不填或 null 用当前会话绑定设备。"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_click",
            "description": "点击当前页面上某个可交互元素。ref 来自最近一次 local_browser_read 返回的元素编号。只在实际命中目标或其后代后走进程内 CDP 派发可信鼠标事件；无法验证或无法建立可信输入通道会明确失败，不用 JS click 伪造成功。成功仅表示交互已派发，不表示业务效果已确认，随后应 read 验证。若 ref 已失效（页面变过）会报错，此时先重新 read。**若返回 `active_window_changed:true`**：这一步打开/切到了新标签页（常见于 target=_blank / window.open）——该读新标签而不是盯着旧窗口：用**不带 window_id** 的 local_browser_read 读活动页，或按返回的 `active_window_id` 读；`new_window_ids` 列出本次新开的窗口。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": ["string", "integer"], "description": "要点击的最新元素 ref（如 g3:17；兼容旧整数调用）。"},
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
                "\n\nselector 与 text 至少传一个；同时传时先按 selector 取候选，再按 text 过滤（AND）。"
                "text 匹配**包含**该文本的最内层元素（不会把外层容器一并返回）。"
                "visible_only=true 时只返回可见元素；within 可指定最近一次采样的 ref，仅查询其后代。两者可组合。"
                "返回每个元素的 ref / tag / class / label / rect / visible。"
                "\n\n**visible=false 是有用信息**，不是错误：说明元素存在但当前不可见（常见于 opacity:0 的"
                "悬停按钮），通常意味着要先 local_browser_hover 它的父行。"
                "\n\n注意：每次 read / query / hover 都会**重排 ref**，只有最近一次返回的 ref 有效。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {"type": "string", "description": "CSS 选择器，如 .conversation-item 或 [data-testid=row]。可与 text 组合过滤。"},
                    "text": {"type": "string", "description": "文本（忽略大小写的子串匹配，取最内层命中元素）。可与 selector 组合过滤。"},
                    "visible_only": {"type": "boolean", "default": False, "description": "默认 false；为 true 时只返回 visible=true 的元素，过滤在 limit 截断前执行。"},
                    "within": {"type": ["string", "integer"], "description": "可选。最近一次 read/query/hover 返回的 ref（如 g3:17，兼容整数），只查询该元素的后代，不包含自身。本次 query 仍会重排 ref。"},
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
                    "ref": {"type": ["string", "integer"], "description": "要悬停的最新元素 ref（如 g3:17；兼容旧整数调用）。"},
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
            "description": "向输入框/文本域/可编辑区输入文本。ref 来自最近 read/query；不传则用当前焦点。默认 action=type、clear=true 替换原值，clear=false 保留原有追加/插入行为。type 必须传非空 text，空文本或缺失文本拒绝且不清空。只有明确要求清空时才用 action=clear，省略 text 或传空字符串，不能 submit。placeholder 只是提示，不是已填值，不要为了去掉提示而清空。可编辑下拉的输入仅过滤候选，不代表完成选择。使用 CDP insertText 替换，不先删除；输入失败/超时可能结果未知，先回读，不要盲重试。submit=true 输入成功后回车提交。若返回 active_window_changed:true，用不带 window_id 的 local_browser_read 或返回的 active_window_id 读取新活动页。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["type", "clear"], "description": "默认 type 输入非空文本；clear 仅用于明确要求清空，不能 submit。"},
                    "ref": {"type": ["string", "integer"], "description": "最新目标输入元素 ref（如 g3:17；兼容旧整数调用）；不传则用当前焦点。"},
                    "text": {"type": "string", "description": "type 操作必填的非空文本；clear 操作省略或为空字符串。"},
                    "submit": {"type": "boolean", "description": "可选。true 时输入后按回车提交。"},
                    "clear": {"type": "boolean", "description": "默认 true 替换原值，false 保留原有追加/插入行为。此参数不授权空文本清空；明确清空用 action=clear。"},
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
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_scroll",
            "description": (
                "滚动当前页面。direction 模式支持 up/down/left/right 按 amount 像素滚动（默认 600），"
                "以及 top/bottom 直达顶/底，返回 y 和 maxY。"
                "mode=coordinates 在指定视口坐标派发滚轮，须提供 x/y/delta_x/delta_y，至少一轴增量非零。"
                "浏览器自动选择滚轮派发节奏，坐标模式需支持指针手势的桌面执行端。"
                "指针移向坐标时会触发真实 hover。dispatch_status 和回执时长描述输入派发，页面位移或缩放需另行确认。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "top", "bottom", "left", "right"], "description": "文档滚动方向。"},
                    "amount": {"type": "integer", "description": "可选。方向滚动的像素量，默认 600。"},
                    "mode": {"type": "string", "enum": ["coordinates"], "description": "按视口坐标派发滚轮时填写。"},
                    "x": {"type": "number", "minimum": 0, "description": "命中点横坐标，主帧视口 CSS 像素。"},
                    "y": {"type": "number", "minimum": 0, "description": "命中点纵坐标，主帧视口 CSS 像素。"},
                    "delta_x": {"type": "number", "description": "滚轮横向增量，CSS 像素，正值向右。"},
                    "delta_y": {"type": "number", "description": "滚轮纵向增量，CSS 像素，正值向下。"},
                    "modifiers": {"type": "array", "items": {"type": "string", "enum": ["Alt", "Control", "Meta", "Shift"]}},
                    "window_id": {"type": "string", "description": "目标窗口 ID，限本对话可操作窗口。省略时用 agent 当前工作窗口。"},
                    "device_id": {"type": "string", "description": "目标执行端 ID。调用时显式指定。"}
                },
                "oneOf": [
                    {
                        "required": ["direction"],
                        "not": {"anyOf": [{"required": [key]} for key in ("mode", "x", "y", "delta_x", "delta_y", "modifiers")]},
                    },
                    {
                        "required": ["mode", "x", "y", "delta_x", "delta_y"],
                        "not": {"anyOf": [{"required": ["direction"]}, {"required": ["amount"]}]},
                    },
                ],
            },
        }
    },
    {
        "type": "function",
        "function": {
            "name": "local_browser_drag",
            "description": (
                "按视口坐标完成一次鼠标拖拽。在 path 首点按下，持键依次经过后续点，在末点抬起。"
                "坐标应取自同一窗口的最新画面。浏览器自动选择拖动节奏，指针移向首点时会触发真实 hover。可用于画布平移、节点拖动和框选。"
                "dispatch_status 和回执时长描述输入派发，business_effect_confirmed=false 时须读回核对。"
                "派发部分完成或结果未知时，先核对页面再决定后续操作。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "array", "minItems": 2, "maxItems": 200,
                        "items": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number", "minimum": 0},
                                "y": {"type": "number", "minimum": 0},
                            },
                            "required": ["x", "y"],
                            "additionalProperties": False,
                        },
                        "description": "2 到 200 个主帧视口 CSS 像素坐标点。",
                    },
                    "button": {"type": "string", "enum": ["left", "middle", "right"], "default": "left"},
                    "modifiers": {"type": "array", "items": {"type": "string", "enum": ["Alt", "Control", "Meta", "Shift"]}},
                    "on_dialog": {"type": "string", "enum": ["ask", "accept", "dismiss"], "default": "ask"},
                    "window_id": {"type": "string", "description": "目标窗口 ID，限本对话可操作窗口。省略时用 agent 当前工作窗口。"},
                    "device_id": {"type": "string", "description": "目标执行端 ID。"},
                },
                "required": ["path", "device_id"],
            },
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
            "name": "local_browser_shared_tabs",
            "description": "管理共享标签 v2。op=new 只在明确指定的 device_id 上创建网页实体，同时建立跨设备可见的共享标签；op=list 列出本对话共享标签及哪些设备有实体；op=open_local 只在该 device_id 建立实体；op=close_local 只关闭该设备实体、不删除共享标签；op=delete 删除共享标签并请求回收各设备实体。不会把 agent 自动改路由到远端，device_id 始终是本次明确目标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["list", "new", "open_local", "close_local", "delete"]},
                    "url": {"type": "string", "description": "op=new 时的网址；缺省打开新标签页。"},
                    "shared_tab_id": {"type": "string", "description": "op=open_local/close_local/delete 的共享标签 id。"},
                    "generation": {"type": "integer", "description": "变更操作需传 list 返回的 generation。"},
                    "device_id": {"type": "string", "description": "必填：本次操作所在的物理执行端。"}
                },
                "required": ["op", "device_id"]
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
    # ── 桌面控制（Computer Use，macOS / Windows 统一跨平台契约）──
    {
        "type": "function",
        "function": {
            "name": "local_computer_screen_info",
            "description": (
                "只读查询目标桌面端的显示器列表（display_id、主屏标记、逻辑尺寸与物理尺寸、scale_factor）、"
                "当前鼠标逻辑位置、操作系统平台、用户 Computer Use 总开关状态以及权限/会话就绪状态（不截屏、不操作桌面）。"
                "必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_list_windows",
            "description": (
                "【默认独立模式 · 只读】列出目标桌面端上可绑定的普通应用窗口最小脱敏元数据（window_id、pid、app_name、bundle_id、title、display_id、bounds）。"
                "自动过滤锁屏、安全授权、钥匙串与密码管理器等敏感窗口；不截屏、不移动真人鼠标、不改变窗口焦点。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "max_windows": {"type": "integer", "minimum": 1, "maximum": 64, "default": 48, "description": "可选。最多返回的窗口数量（1..64，默认 48）。"},
                    "include_offscreen": {"type": "boolean", "default": False, "description": "可选。是否包含未显示在当前屏幕上的普通窗口（默认 false）。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_bind_window",
            "description": (
                "【默认独立模式】将指定普通应用窗口（pid + window_id，来自 local_computer_list_windows）独占绑定给当前对话，返回 binding_id 与 session_frame_generation。"
                "不同对话可并发绑定不同窗口互不干扰；同窗口已被另一对话绑定或属于受保护敏感窗口时拒绝。不动真人鼠标、不激活窗口。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pid": {"type": "integer", "description": "必填。目标窗口所属进程 PID（来自 local_computer_list_windows）。"},
                    "window_id": {"type": "integer", "description": "必填。目标窗口系统 ID（macOS CGWindowID，来自 local_computer_list_windows）。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["pid", "window_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_unbind_window",
            "description": (
                "【默认独立模式】解除当前对话对已绑定窗口（binding_id）的独占绑定并中止该绑定上的在途独立操作。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "binding_id": {"type": "string", "description": "必填。由 local_computer_bind_window 返回的 binding_id。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["binding_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_window_observe",
            "description": (
                "【默认独立模式 · 主动只读观察（不可替代）】对当前对话已绑定的窗口（binding_id）执行单窗后台截图（ScreenCaptureKit，可看被遮挡/后台窗口）与有界脱敏辅助功能控件树采集（自动跳过密码框读值）。"
                "适用场景：操作前定位目标坐标/控件、主动复查异步加载或动画后的界面变化、或真人操作后等待停手复核；即使 local_computer_window_action 支持交互后自动看一眼，本工具仍是独立的主动观察入口。"
                "返回最新 session_frame_generation、human_control_state（active / paused_for_human / collaborating）及本帧临时有效的 element_ref 与 supported_actions；不移动真人鼠标、不抢焦点、不隐藏提示框。"
                "普通观察请省略 collaboration_decision，或显式传 null / 'none'（绝不改变窗口协作状态）。"
                "仅当真人真实物理输入导致该窗口已进入暂停（paused_for_human）并经用户通过 ask_user_question 或直接在目标窗口暂停边框明确选择后，才可传非中性值："
                "collaboration_decision='allow_for_binding' 与 wait_for_human_release=true 等真人停手并重新观察（权限仅限当前 binding_id 生命周期，解绑/停止/断连即撤销）；"
                "或 collaboration_decision='keep_paused' 维持当前已暂停状态（不能把 active 窗口置为暂停）。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "binding_id": {"type": "string", "description": "必填。由 local_computer_bind_window 返回的 binding_id。"},
                    "include_screenshot": {"type": "boolean", "default": True, "description": "可选。是否同时返回该绑定窗口的独立截图（默认 true）。"},
                    "include_ui_tree": {"type": "boolean", "default": True, "description": "可选。是否同时采集该窗口的有界 AX 控件树与 element_ref（默认 true）。"},
                    "max_depth": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5, "description": "可选。AX 树最大遍历深度（1..8，默认 5）。"},
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 250, "default": 120, "description": "可选。AX 树最大返回节点数（1..250，默认 120）。"},
                    "timeout_ms": {"type": "integer", "minimum": 200, "maximum": 3000, "default": 1500, "description": "可选。单次观察超时毫秒数（200..3000）。"},
                    "collaboration_decision": {
                        "type": ["string", "null"],
                        "enum": ["none", "allow_for_binding", "keep_paused", None],
                        "default": None,
                        "description": (
                            "可选（普通观察请省略、传 null 或 'none'，绝不改变窗口状态）。"
                            "仅当窗口因真人真实物理输入已处于 paused_for_human 且用户通过 ask_user_question 明确选择后才可传非中性值："
                            "'allow_for_binding' 允许本绑定生命周期内与真人协作操作该窗口（解绑/取消/急停/断连自动撤销）；"
                            "'keep_paused' 仅用于维持已处于 paused_for_human 的暂停状态（绝不会把 active 窗口置为暂停）。"
                            "严禁在未获用户明确同意前传入 'allow_for_binding'。"
                        ),
                    },
                    "wait_for_human_release": {
                        "type": "boolean",
                        "default": False,
                        "description": "可选。为 true 时先可中断等待真人在本窗口的物理操作停手（默认静置 1.5s），停手后再执行最新截图/控件树观察；超时返回 human_input_still_active。",
                    },
                    "wait_timeout_ms": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 15000,
                        "default": 8000,
                        "description": "可选（配合 wait_for_human_release=true）。等待真人停手的最大毫秒数（500..15000，默认 8000）。",
                    },
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["binding_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_window_action",
            "description": (
                "【默认独立模式 · 后台窗口通用操作（窗口局部坐标点击/拖拽 + 窗口键盘输入/按键 + AX 辅助动作）】"
                "对已绑定窗口执行独立操作，全程不移动真人鼠标、不抢前台焦点、支持多对话异窗并发、绝不静默退回共享真人键鼠。"
                "主路径为「截图 + 窗口局部坐标 + 独立键盘」：① 窗口局部坐标（click / double_click / right_click 传 x,y；drag 传 from_x,from_y,to_x,to_y，坐标取自该窗口最新 local_computer_window_observe 截图的 window_logical 顶左坐标系）；"
                "② 独立键盘（type 传 text，支持 ASCII 与中文 Unicode，可附带可选定位点击 x,y；press_key 传 key 与可选 modifiers 与可选定位点击 x,y，自动成对释放按键与修饰键），通过公开 macOS NSEvent→CGEventPostToPid 定向投递，无需输入框暴露 AX。"
                "辅助路径：③ AX 语义动作（press / set_checkbox / set_value / increment / decrement / confirm / cancel / scroll_to_visible），须传 element_ref，支持读回验证。"
                "诚实限制：这不是系统第二硬件鼠标/键盘；坐标动作返回 outcome_state='dispatched_coord'、键盘动作返回 outcome_state='dispatched_keyboard' 仅表示事件已定向派发。"
                "交互后自动被动观察（默认开启，observe_after_ms=500，可调 0..5000，设 0 关闭）：每次成功派发动作后默认非阻塞/可中断等待 500ms 并自动执行一次等效 window_observe，将后继截图直接回注视觉通道并附最新 session_frame_generation / window / ui_tree / human_control_state / post_observe。"
                "注意语义：这是「交互后被动看一眼」的快捷采样，不是独立 local_computer_window_observe 的替代品，也绝不自动断言业务成功（画面变化需由你结合截图核验；若交互触发长动画/网络加载或操作前定位/主动复查，请显式调用 local_computer_window_observe）；若动作已派发但后续观察失败/被中断，返回中动作与 post_observe 分开报告且 retry_safe=false，严禁盲目重放动作。"
                "macOS 后台坐标投递方面：drag 自动采用非激活首击拖拽（clickCount=0 按下 + clickCount=1 拖拽/抬起，无 Command 修饰键、不抢焦点，coord_delivery_profile='first_mouse_drag'），可覆盖多数 acceptsFirstMouse=false 原生/SwiftUI/Metal/AVLayer/WKWebView 画布并保持 Chromium 拖拽；"
                "click 默认 click_delivery='standard'（保障 Chromium/Electron DOM click 合成），若后台原生/SwiftUI/自定义视图忽略 standard 点击，可显式改用 click_delivery='non_activating'（clickCount=0 按下，无 Command 副作用，但不合成 Chromium/WebKit DOM click）；"
                "仍不保证对读取全局鼠标位置（NSEvent.mouseLocation）、检查 NSEvent.pressedMouseButtons、要求 isKeyWindow/isActive、依赖 WindowServer NSTrackingArea 悬停或独立子窗口（不同 CGWindowID）的视图生效；独立模式目前不支持通用 macOS 后台 hover/mouse_move（受 WindowServer NSTrackingArea 限制，网页悬停请用 CoBrowser）；直接 Unicode 输入不驱动拼音 IME 候选框；"
                "组合键方面：primary+a（Cmd+A）在 macOS 后台已通过标准编辑键（Cmd+Up → Cmd+Shift+Down）通用适配各类文本输入框（Chrome/Electron input/textarea/contenteditable、AppKit NSTextField、SwiftUI TextField，但不用于非编辑网页全文选中）；其余绑定在 macOS NSMenu 的 Cmd+ 菜单快捷键（如 Cmd+C/V/X/Z/F/R/L/T/W）在后台因 keyWindow==nil 可能被菜单消费后丢弃（返回 shortcut_background_limitation 提示），应改用 type、标准编辑键（Cmd+Arrow*/Cmd+Backspace/Shift+Arrow*/Ctrl+A/E）、CoBrowser 或显式 shared_hardware；"
                "同一进程（PID）多窗并行绑定时因 macOS 键盘按进程路由会被安全拒绝（same_pid_keyboard_window_ambiguous）；密码框（AXSecureTextField）与系统安全输入态（Secure Event Input）一律拒绝。"
                "人机边界：仅切回查看该窗口、点击或输入其它应用窗口、点击桌面空白或 HUD 按钮、或目标应用自激活（诚实返回 focus_stolen_by_target=true）均不视为对本窗的真人接管；当真人对本绑定窗口发生真实物理点击/滚动/键入时，客户端会保留绑定、暂停本窗口（paused_for_human，窗口边框显示可点击的「允许 AI 继续协作 / 保持暂停 / 停止」控制条）并在未获授权前硬拒绝后续动作（human_collaboration_required），须通过 ask_user_question 请用户选择（用户也可直接在目标窗口暂停边框点击，两端原子去重不会重复恢复）；协作模式下若真人正在输入会自动让开（human_input_active_yield），调用 window_observe(wait_for_human_release=true) 停手重观察后继续，不再重复询问；派发后中断或 outcome_unknown（dispatched=true / retry_safe=false）严禁盲目重试，必须先重观察核对状态。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "binding_id": {"type": "string", "description": "必填。已绑定的窗口 binding_id。"},
                    "expected_session_frame_generation": {"type": "string", "description": "必填。来自最近一次 local_computer_window_observe 的 session_frame_generation；过期即拒。"},
                    "element_ref": {"type": "string", "description": "仅 AX 语义动作必填（来自最近一次 local_computer_window_observe 的控件引用）；坐标动作（click/double_click/right_click/drag）与键盘动作（type/press_key）不传。"},
                    "action": {
                        "type": "string",
                        "enum": [
                            "press",
                            "set_checkbox",
                            "set_value",
                            "increment",
                            "decrement",
                            "confirm",
                            "cancel",
                            "scroll_to_visible",
                            "click",
                            "double_click",
                            "right_click",
                            "drag",
                            "type",
                            "press_key",
                        ],
                        "description": "必填。主路径：窗口局部坐标动作（click/double_click/right_click/drag）与窗口独立键盘动作（type/press_key）；辅助路径：AX 语义动作（需 element_ref）。",
                    },
                    "x": {"type": "number", "minimum": 0, "description": "click/double_click/right_click 必填；type/press_key 可选（与 y 成对传入时先后台点击定位再输入，遇密码框自动中止）。窗口局部逻辑横坐标（0 <= x < logical_width）。"},
                    "y": {"type": "number", "minimum": 0, "description": "click/double_click/right_click 必填；type/press_key 可选（与 x 成对传入）。窗口局部逻辑纵坐标（0 <= y < logical_height）。"},
                    "click_delivery": {
                        "type": "string",
                        "enum": ["standard", "non_activating"],
                        "default": "standard",
                        "description": "可选（仅 action='click'）。默认 'standard'（clickCount=1，兼容 Chromium/Electron DOM click 与常规控件）；'non_activating' 使用 clickCount=0 按下（无 Command 修饰键、不抢焦点），用于后台 acceptsFirstMouse=false 原生/SwiftUI/Metal/AVLayer 自定义视图（注意：不会在 Chromium/WebKit 中合成 DOM click）。",
                    },
                    "from_x": {"type": "number", "minimum": 0, "description": "当 action='drag' 时必填。拖拽起点窗口局部逻辑横坐标。"},
                    "from_y": {"type": "number", "minimum": 0, "description": "当 action='drag' 时必填。拖拽起点窗口局部逻辑纵坐标。"},
                    "to_x": {"type": "number", "minimum": 0, "description": "当 action='drag' 时必填。拖拽终点窗口局部逻辑横坐标。"},
                    "to_y": {"type": "number", "minimum": 0, "description": "当 action='drag' 时必填。拖拽终点窗口局部逻辑纵坐标。"},
                    "duration_ms": {"type": "integer", "minimum": 80, "maximum": 3000, "default": 320, "description": "可选（action='drag'）。拖拽总耗时毫秒数（80..3000，默认 320）。"},
                    "steps": {"type": "integer", "minimum": 2, "maximum": 30, "default": 8, "description": "可选（action='drag'）。拖拽插值步数（2..30，默认 8）。"},
                    "text": {"type": "string", "description": "当 action='type' 时必填。要定向输入到绑定窗口的文本（支持 ASCII、中文等 Unicode、换行与制表符，最长 2000 字符；严禁用于密码框）。"},
                    "key": {"type": "string", "description": "当 action='press_key' 时必填。按键名，如 'enter'、'tab'、'escape'、'backspace'、'delete'、'space'、'up'/'down'/'left'/'right'、'a'..'z'、'0'..'9'、'f1'..'f12'。"},
                    "modifiers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["primary", "cmd", "meta", "ctrl", "alt", "shift"]},
                        "description": "可选（action='press_key'）。组合修饰键列表，例如 ['primary']（macOS 自动映射 Command）或 ['shift']；自动成对释放。",
                    },
                    "target_checked": {"type": "boolean", "description": "当 action='set_checkbox' 时必填。目标勾选状态（true/false）。"},
                    "expected_checked": {"type": "boolean", "description": "可选（action='set_checkbox'）。观测到的旧状态；不符即拒。"},
                    "value": {"description": "当 action='set_value' 时必填。要写入非密码输入框的字符串或有限数值。"},
                    "expected_value": {"type": "string", "description": "可选（action='set_value'）。观测到的旧字符串值；不符即拒。"},
                    "timeout_ms": {"type": "integer", "minimum": 200, "maximum": 5000, "default": 2500, "description": "可选。单次派发与读回超时毫秒数（200..5000，默认 2500）。"},
                    "observe_after_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 5000,
                        "default": 500,
                        "description": "可选。交互成功派发后「被动看一眼」自动观察前的非阻塞等待毫秒数：默认 500（0.5 秒），可调如 1000（1 秒，上限 5000），设 0 关闭自动观察。自动观察仅采样一次后继画面并直注视觉通道，不自动断言业务成功，不替代独立的 local_computer_window_observe。",
                    },
                    "observe_include_screenshot": {
                        "type": "boolean",
                        "default": True,
                        "description": "可选（observe_after_ms > 0 时生效）。自动观察是否采集并回注该绑定窗口截图（默认 true）。",
                    },
                    "observe_include_ui_tree": {
                        "type": "boolean",
                        "default": True,
                        "description": "可选（observe_after_ms > 0 时生效）。自动观察是否同步采集该窗口有界 AX 控件树与新鲜 element_ref（默认 true）。",
                    },
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["binding_id", "expected_session_frame_generation", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_screenshot",
            "description": (
                "在用户已开启桌面控制授权的前提下，截取指定显示器（默认主屏）的当前桌面画面，并返回精确的逻辑坐标尺寸"
                "（display_id、logical_width、logical_height、origin_x、origin_y、scale_factor、image_width、image_height）。"
                "下一轮可直接看到截图；操作期间目标桌面显示可见状态条。必须显式传 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "display_id": {"type": "string", "description": "可选。目标显示器 ID（来自 local_computer_screen_info）；省略时截取主显示器。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_mouse_move",
            "description": (
                "【显式共享硬件模式】将系统真实鼠标光标移动到目标显示器逻辑坐标 (x, y)（原点 (0,0) 为目标显示器左上角，单位 DIP）。"
                "仅当窗口独立模式无法完成且确有必要时使用，必须显式传 control_mode='shared_hardware' 与 device_id，绝不静默接管真人鼠标。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许共享/移动真人鼠标。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务无法通过独立窗口模式完成。"},
                    "x": {"type": "number", "description": "目标显示器内逻辑 X 坐标（0 <= x < logical_width）。"},
                    "y": {"type": "number", "description": "目标显示器内逻辑 Y 坐标（0 <= y < logical_height）。"},
                    "display_id": {"type": "string", "description": "可选。目标显示器 ID；省略时使用主显示器。"},
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次 local_computer_screenshot/screen_info 的 frame_generation；若画面已过期则拒绝执行。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；若用户已切换窗口则拒绝执行。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_mouse_click",
            "description": (
                "【显式共享硬件模式】在目标显示器逻辑坐标 (x, y) 使用系统真实鼠标执行点击（支持单击/双击/三击、左/右/中键与修饰键）。"
                "仅当窗口独立模式（local_computer_window_action）不支持时使用，必须显式传 control_mode='shared_hardware' 与 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许共享/使用真人鼠标。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务无法通过独立窗口模式完成。"},
                    "x": {"type": "number", "description": "目标显示器内逻辑 X 坐标。"},
                    "y": {"type": "number", "description": "目标显示器内逻辑 Y 坐标。"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left", "description": "鼠标按键：left（默认）/ right / middle。"},
                    "click_count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1, "description": "连击次数：1=单击（默认），2=双击，3=三击。"},
                    "modifiers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["primary", "cmd", "meta", "ctrl", "alt", "shift"]},
                        "description": "可选。点击期间按住的修饰键；primary 在 macOS 映射为 cmd，在 Windows 映射为 ctrl。",
                    },
                    "display_id": {"type": "string", "description": "可选。目标显示器 ID；省略时使用主显示器。"},
                    "restore_cursor": {"type": "boolean", "default": False, "description": "可选。为 true 且期间无用户介入时，点击后将物理光标移回点击前位置（仅位置礼貌，不代表无焦点影响）。"},
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次截图的 frame_generation；不匹配时拦截过期点击。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；窗口切换时拒绝点击。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_mouse_drag",
            "description": (
                "【显式共享硬件模式】在目标显示器逻辑坐标 (from_x, from_y) 到 (to_x, to_y) 使用系统真实鼠标执行原子分段拖拽（含自动抬键保护）。"
                "必须显式传 control_mode='shared_hardware' 与 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许共享/使用真人鼠标拖拽。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务确需共享真实鼠标拖拽。"},
                    "from_x": {"type": "number", "description": "拖拽起点逻辑 X 坐标。"},
                    "from_y": {"type": "number", "description": "拖拽起点逻辑 Y 坐标。"},
                    "to_x": {"type": "number", "description": "拖拽终点逻辑 X 坐标。"},
                    "to_y": {"type": "number", "description": "拖拽终点逻辑 Y 坐标。"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left", "description": "鼠标按键：left（默认）/ right / middle。"},
                    "duration_ms": {"type": "integer", "minimum": 80, "maximum": 3000, "default": 400, "description": "拖拽持续毫秒数（80..3000，默认 400）。"},
                    "modifiers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["primary", "cmd", "meta", "ctrl", "alt", "shift"]},
                        "description": "可选。拖拽期间按住的修饰键。",
                    },
                    "display_id": {"type": "string", "description": "可选。目标显示器 ID；省略时使用主显示器。"},
                    "restore_cursor": {"type": "boolean", "default": False, "description": "可选。为 true 且拖拽期间无用户介入或物理微动时，结束后将系统物理光标礼貌移回起点前位置（不代表零焦点/hover 影响）。"},
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次截图的 frame_generation；过期则拒绝。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；不符则拒绝。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "from_x", "from_y", "to_x", "to_y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_mouse_scroll",
            "description": (
                "【显式共享硬件模式】在目标显示器逻辑坐标 (x, y) 发送真实鼠标滚轮事件。统一跨平台方向：delta_y > 0 向下滚动，delta_y < 0 向上滚动。"
                "必须显式传 control_mode='shared_hardware' 与 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许共享/使用真人鼠标滚动。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务确需共享真实鼠标滚动。"},
                    "x": {"type": "number", "description": "滚动位置的目标显示器逻辑 X 坐标。"},
                    "y": {"type": "number", "description": "滚动位置的目标显示器逻辑 Y 坐标。"},
                    "delta_x": {"type": "number", "default": 0, "description": "水平滚动量（>0 向右，<0 向左），默认 0。"},
                    "delta_y": {"type": "number", "default": 0, "description": "垂直滚动量（>0 向下，<0 向上），默认 0。delta_x 与 delta_y 至少一个非 0。"},
                    "display_id": {"type": "string", "description": "可选。目标显示器 ID；省略时使用主显示器。"},
                    "restore_cursor": {"type": "boolean", "default": False, "description": "可选。滚动后若无用户介入则移回原光标位置。"},
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次截图的 frame_generation；过期则拒绝。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；不符则拒绝。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_type",
            "description": (
                "【显式共享硬件模式】向当前桌面系统焦点发送真实键盘 Unicode 文本输入（上限 2000 字符）。"
                "日常优先使用 local_computer_window_action(action='set_value')；确需真实键盘输入时必须显式传 control_mode='shared_hardware' 与 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许使用系统真实键盘焦点输入。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务无法通过独立窗口 set_value 完成。"},
                    "text": {"type": "string", "description": "要输入的非空文本（上限 2000 字符）。"},
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次截图的 frame_generation；过期则拒绝。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；窗口切换时防误打字。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "local_computer_press_key",
            "description": (
                "【显式共享硬件模式】向当前桌面系统焦点发送单个功能键或快捷键组合。"
                "必须显式传 control_mode='shared_hardware' 与 device_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "control_mode": {"type": "string", "enum": ["shared_hardware"], "description": "必填特殊参数：必须显式传 'shared_hardware' 才允许发送系统真实键盘按键。"},
                    "shared_reason": {"type": "string", "description": "可选。说明为何该任务确需共享真实键盘按键。"},
                    "key": {"type": "string", "description": "按键名，例如 enter、tab、escape、backspace、delete、space、up、down、left、right、home、end、page_up、page_down、f1..f12、a..z、0..9。"},
                    "modifiers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["primary", "cmd", "meta", "ctrl", "alt", "shift"]},
                        "description": "可选。修饰键列表；primary 在 macOS 映射为 cmd，在 Windows 映射为 ctrl。",
                    },
                    "expected_frame_generation": {"type": "string", "description": "可选。来自最近一次截图的 frame_generation；过期则拒绝。"},
                    "expected_foreground_pid": {"type": "integer", "description": "可选。期望当前前台应用 PID；窗口切换时防误触快捷键。"},
                    "device_id": {"type": "string", "description": "必填。目标桌面执行端 ID（不回落会话默认）。"},
                },
                "required": ["control_mode", "key"],
            },
        },
    },
]


LOCAL_TOOL_CAPABILITY_REQUIREMENTS = {
    "local_document_parse": ["executor.document.parse"],
    "local_git_query": ["executor.git.query.v1"],
    "local_stat_file": ["executor.files.read"],
    # 磁盘透镜：单列能力位（不复用 files.list），非模型工具，只经 /api/cocoder/disk_scan_* 调用。
    "local_disk_scan_start": ["executor.files.disk_scan"],
    "local_disk_scan_snapshot": ["executor.files.disk_scan"],
    "local_disk_scan_stop": ["executor.files.disk_scan"],
    # 透镜里右键删除。沿用同一个能力位（不新增）：有扫描注册表的执行端就有删除实现。
    # 与 local_delete 无关——那是模型工具、要过云端复核；这个只由用户手动触发（UI 另有确认弹窗）。
    "local_disk_scan_delete": ["executor.files.disk_scan"],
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
    "local_terminal_read": ["executor.terminal"],
    "local_terminal_list": ["executor.terminal"],
    # 写输入单列一位：老执行端只有读实现，沿用 executor.terminal 会把写工具也暴露给它们
    # （模型调了才在执行端撞 unknown tool）。执行端升级后自然带上这位。
    "local_terminal_send": ["executor.terminal.input"],
    # agent 自建/关闭终端再单列一位：同上，只有带 open_session 的执行端才该看得见这两个。
    "local_terminal_open": ["executor.terminal.open"],
    "local_terminal_close": ["executor.terminal.open"],
    # 在目标执行端打开系统终端应用（仅 UI /api/cocoder/terminal/open_in_system_app 调用，非模型工具）。
    "local_terminal_open_in_system_app": ["executor.terminal.system_app.v1"],
    # 内建浏览器（browser use）——桌面执行端专属
    "local_browser_navigate": ["executor.browser"],
    "local_browser_read": ["executor.browser"],
    "local_browser_console": ["executor.browser", "executor.browser.console.v2"],
    "local_browser_click": ["executor.browser"],
    "local_browser_hover": ["executor.browser"],
    "local_browser_query": ["executor.browser"],
    "local_browser_handle_dialog": ["executor.browser"],
    "local_browser_type": ["executor.browser"],
    "local_browser_scroll": ["executor.browser"],
    "local_browser_drag": ["executor.browser", "executor.browser.pointer.v1"],
    "local_browser_screenshot": ["executor.browser"],
    "local_browser_press_key": ["executor.browser"],
    "local_browser_tabs": ["executor.browser"],
    "local_browser_shared_tabs": ["executor.browser", "executor.browser.shared_tabs.v2"],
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
    # 桌面控制（Computer Use，macOS / Windows）——仅运行 FlopsDesktop 且暴露桌面桥的桌面执行端可用
    "local_computer_screen_info": ["executor.computer_use"],
    "local_computer_list_windows": ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"],
    "local_computer_bind_window": ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"],
    "local_computer_unbind_window": ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"],
    "local_computer_window_observe": ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"],
    "local_computer_window_action": ["executor.computer_use", "executor.computer_use.window_direct_ui.v1"],
    "local_computer_screenshot": ["executor.computer_use"],
    "local_computer_mouse_move": ["executor.computer_use"],
    "local_computer_mouse_click": ["executor.computer_use"],
    "local_computer_mouse_drag": ["executor.computer_use", "executor.computer_use.v2"],
    "local_computer_mouse_scroll": ["executor.computer_use"],
    "local_computer_type": ["executor.computer_use"],
    "local_computer_press_key": ["executor.computer_use"],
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

# 桌面控制工具集合：同浏览器工具，从能力表派生。必须显式带 device_id（不吃会话默认执行端），
# 且在共享设备上默认禁止（见 executor_sharing.SHARED_BLOCKED_CAPABILITY_PREFIXES）。
COMPUTER_USE_TOOL_NAMES = frozenset(
    name for name, caps in LOCAL_TOOL_CAPABILITY_REQUIREMENTS.items() if "executor.computer_use" in caps
)


# The existing subagent schemas gain a purpose-bound cloud research type.
from agent.tools.subagent.x_research_schema import extend_schemas as _extend_x_research_schemas
_extend_x_research_schemas(LOCAL_EXECUTOR_TOOLS)


LOCAL_EXECUTOR_TOOLS_BY_DOMAIN = {
    # basic 的九个基础工具（跑命令 / 列目录 / 检索 / 读写改文件 / 后台任务列停等）定义在框架
    # flops_agent.tools.on_executor，由 init_tool_registry 先登记；这里只剩产品追加的。
    "/tools/on_executor/basic": [
        "local_document_parse",
        "local_stat_file",
        "local_file_to_attachment_url",
        "local_url_to_workspace_file",
        "local_detect_run_summary",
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
        "local_browser_console",
        "local_browser_click",
        "local_browser_hover",
        "local_browser_query",
        "local_browser_handle_dialog",
        "local_browser_type",
        "local_browser_scroll",
        "local_browser_drag",
        "local_browser_screenshot",
        "local_browser_press_key",
        "local_browser_tabs",
        "local_browser_shared_tabs",
        "local_browser_windows",
        "local_browser_window_conversations",
        "local_browser_share_window",
        "local_browser_unshare_window",
        "local_browser_wait_change",
        "local_browser_wait_cancel",
    ],
    # 桌面控制工具包（虚拟包：工具由桌面执行端 Electron 主进程经回环桥提供，服务端无 handler）。
    "/tools/on_executor/computer_use": [
        "local_computer_screen_info",
        "local_computer_list_windows",
        "local_computer_bind_window",
        "local_computer_unbind_window",
        "local_computer_window_observe",
        "local_computer_window_action",
        "local_computer_screenshot",
        "local_computer_mouse_move",
        "local_computer_mouse_click",
        "local_computer_mouse_drag",
        "local_computer_mouse_scroll",
        "local_computer_type",
        "local_computer_press_key",
    ],
    # 统一 subagent 工具包（与 executor 解耦：有些 agent 类型才需要 executor）
    "/tools/subagent": [
        "subagent_list_models",
        "subagent_start",
        "subagent_continue",
        "subagent_find_sessions",
        "subagent_get_session",
        "subagent_stop",
        "conversation_subscription",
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
            "name": "resource_node_wechat_resolve_image",
            "description": "把微信里的**图片消息**（会话摘要显示 [Photo]/[图片]、正文占位 Image 的那种）取出来并上传到 COS，返回可直接访问的公网 URL。取的是该会话当前可见消息里**最近的一条**图片。节点的做法是「右键图片气泡 → Copy → 从剪贴板拿到微信刚解密落盘的原图字节 → POST /api/file_to_url 上传」，原格式保留（png/jpg/gif/webp），返回 url、format、width、height、bytes、md5。真实代价：① 会抢走微信窗口焦点约 2 秒并把该会话标成已读；② 会短暂占用用户剪贴板（用完自动还回去）；③ 上传要走网络，整体约 5 秒。**监听器（watch）收到图片消息时已经自动做了这件事**，通知正文里会带 `Image URL: …` 一行——只有通知里 image_state 不是 ready/cached（比如 failed、budget，或一次连发多张只带了最新一张）、或用户主动要某会话最近那张图时才需要调它。错误：no_image_message（该会话可见消息里没有图片）、upload_failed（图片拿到了但上传失败，附 status，可重试）、resolve_timeout（Copy 后剪贴板没拿到图片）。",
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
    "resource_node_wechat_resolve_image": [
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
        "resource_node_wechat_resolve_image",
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
        "description": "【已废弃·请改用 subagent_find_sessions(agent_type=flops, scope=all)】列出全部 Flops 对话已收敛进 subagent_find_sessions 的 scope=all（同样的加密标题挂起授权流）。本工具保留仅作迁移期兼容。列出当前用户的全部 Flops 对话作为可访问/可委托候选，返回 id/更新时间/标题/是否加密/title_source/是否本对话自 spawn 子对话；有加密标题不可见时挂起请用户授权批量解密（request_title_decrypt=false 关掉）。要看某对话内容改用 subagent_get_session(agent_type=flops, session_id=对话id)。\n\nFlops 跨对话操作成功返回 authorization（not_required=本次操作无需授权；pre_existing=复用历史批准的凭证；just_granted=本次刚批准）和 authorized_at（批准记录中的时间；无需授权或历史时间未知时为 null）。titles_decision 保留 approve/reject 的决策结果含义，不表示授权发生时间；标题已可用的历史凭证会直接复用。",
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
        "description": "【已废弃·请改用 subagent_get_session(agent_type=flops, session_id=目标对话id)】读取另一个 Flops 对话的内容已收敛进 subagent_get_session 的 flops 分支（同样的免授权直读/无钥挂起授权两档）。本工具保留仅作迁移期兼容，行为与 subagent_get_session 一致。请求读取另一个 Flops 对话的内容：档 A（本对话自 spawn 的加密子对话或本用户明文对话）直接返回内容；档 B（无可达密钥的加密对话）挂起本轮请用户授权后续起拿到内容。\n\nFlops 跨对话操作成功返回 authorization（not_required=本次操作无需授权；pre_existing=复用历史批准的凭证；just_granted=本次刚批准）和 authorized_at（批准记录中的时间；无需授权或历史时间未知时为 null）。",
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

TOOL_CONVERSATION_SUBSCRIPTION: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "conversation_subscription",
        "description": (
            "管理本对话对其它 Flops 对话的完成通知订阅（订阅/退订/查看）。"
            "订阅后，目标对话每跑完一轮就会把一条完成通知推给本对话并唤醒你；"
            "退订后不再收到任何提醒，但**此前已获得的访问凭证仍然保留**——以后照样能用 "
            "subagent_get_session 读它，退订只是不再打扰、不是断绝访问。"
            "可订阅任意属于你的对话（不限于本对话自己 spawn 的子对话）。"
            "订阅加密且你尚无凭证的对话时，会挂起本轮请用户授权，用户同意后自动续跑并完成订阅。"
            "返回里 `subscription` 表示这次到底做了什么（created=新建了订阅 / already_active=本来就订阅着 / "
            "removed=退订成功 / not_subscribed=本来就没订阅），`authorization` 表示这次有没有刚弹过授权"
            "（just_granted=用户刚点了允许 / pre_existing=用的是以前记住的凭证 / not_required=不需要授权）。"
            "authorized_at 是批准记录中的时间；无需授权或历史批准时间未知时为 null。"
            "list、unsubscribe 和 already_active 只处理订阅元信息，不读取目标内容，authorization=not_required。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["subscribe", "unsubscribe", "list"],
                    "description": (
                        "subscribe=订阅目标对话的完成通知；unsubscribe=退订（保留凭证）；"
                        "list=列出本对话订阅了谁、以及谁订阅了本对话（不需要 target_conversation_id）。"
                    ),
                },
                "target_conversation_id": {
                    "type": "string",
                    "description": "目标对话 id。action=subscribe/unsubscribe 时必填；list 时忽略。",
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "订阅理由。目标是加密对话且你无凭证时会展示在用户的授权弹窗里"
                        "（『agent 想订阅 XX 用于 …』）。建议 subscribe 时总是带上。"
                    ),
                },
            },
            "required": ["action"],
        },
    },
}
