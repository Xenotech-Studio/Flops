"""subagent 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/subagent',
        "name": "Subagent 工具包",
        "description": "子 agent（claude / cursor / codex / claude code / cursor agent / codex cli / flops 云端对话 都属于此）能力包。【何时打开本包】只要用户的话涉及这些子 agent，就该打开：① 让它干活——「让 claude/cursor/codex/claude code 去看看/分析/改 X」「用 claude code 跑个任务」「另开个 Flops 对话去做 X」；② 查会话——「是不是有个 claude/cursor/codex 对话(会话)在处理 X」「claude code 那边有没有在做 Y」「上次让 claude 做的那个会话」；③ 看进度/内容——「那个(子)会话进行到哪了/在干嘛」「看看它做了什么」；④ 续接——「继续/接着那个会话改」。注意：用户说的「claude/cursor/codex/claude code 对话」就是指这里的 subagent 会话，不是当前这个 Flops 对话——遇到上述意图先 open 本包再用对应工具，不要等用户明说「用 subagent 工具」。提供：subagent_start 新开 / subagent_continue 续接 / subagent_find_sessions 查找(按 agent类型/关键词/是否运行中/更新时间) / subagent_get_session 看内容(支持大纲/区间/grep)。agent_type：claude=Claude Code CLI、cursor=Cursor CLI、codex=OpenAI Codex CLI（均在执行端本地跑，需对应执行端在线并具备 executor.claude.agent / executor.cursor.agent / executor.codex.agent）、flops=另开一个 Flops 云端对话作为子 agent（服务端跑，无需执行端）。track（subagent_start 必填）：sync 阻塞等结果 / notify 异步完成后通知 / none 异步不追踪。",
        "system_prompt": """## Subagent 工具包（已打开）— 统一子 agent 语义
- **模型目录**：用 `subagent_list_models(agent_type, device_id?, cwd?, refresh?)` 查询目标执行端/当前用户渠道的目录，把 `models[].id` 原样放进 start/continue 的 model。目录不是账号调用权限保证；模型终止错误会附 `terminal_error` 和 `model_discovery`，不得自动换模型、重试任务或新开会话。查询失败看 discovery_error，不猜模型别名。
- **一套工具、多种 agent_type**：用 subagent_start 新开、subagent_continue 续接、subagent_find_sessions 查找。每次都用 agent_type 选类型——`claude`（Claude Code CLI）/ `cursor`（Cursor CLI）/ `codex`（OpenAI Codex CLI）在执行端本地跑、适合代码级/项目级任务；`flops`=另开一个 Flops 云端对话作为子 agent（服务端跑、无需执行端、适合把一段独立委托丢给另一个 Flops agent 去完成）。用户点名（「用 Claude Code / claude」「用 Cursor」「用 Codex」「另开个 Flops 对话去做」）就用对应类型；代码/项目类没点名默认 claude，仅当执行端只上报 executor.cursor.agent / executor.codex.agent 而无 executor.claude.agent 时用对应那个已上报的类型。
- **显式标题**：start 必须提供非空白 `title`，与任务正文 `prompt` 分开；continue 禁止 `title`，可随必填消息提供非空白 `update_title`，省略沿用原名。不提供独立改名工具，不允许只改名不发消息。title 与 update_title 建议中文≤15字、英文≤30字母，简洁干练概括内容，并与其他任务保持区分度；不要把机器名、路径或整段 brief 当标题。这只是写作建议，不是工具长度限制，超长非空标题仍完整保存。
- **track 必填（subagent_start）— 每次显式选、别用默认**：`sync`=阻塞等它跑完、结果直接在工具返回里（只 claude/cursor/codex 支持，flops 不支持）；`notify`=异步开启、立刻返回不阻塞、它完成后会主动把结果送回本对话叫醒你；`none`=异步开启、开了就不追踪、之后你想看得主动用 subagent_get_session 查。判断：马上要拿结果接着用→sync；让它后台跑完再回来找你→notify；纯派发出去、不需要回执→none。flops 型只能 notify/none。
- **把「其他 Flops 对话」当候选/上下文来用**：`list_conversations` 列出你的**全部对话**（不只 subagent 会话），拿 id + 元信息定位（加密对话标题不可见）；`request_conversation_access(target_conversation_id, reason)` 读某对话内容——**自己 spawn 的加密子对话**（其密钥镜像在本对话 meta，可随时读）或**你自己的明文对话**=免授权直接返回内容；**他人/无凭据的加密对话**=需用户在客户端授权（弹窗，用户同意时客户端帮忙解密回传），此时先返回 pending。与 subagent_find_sessions 区分：那只列 subagent 会话，list_conversations 列全部对话。
- **会话即线程**：subagent_start 返回 session_id 即该会话标识；下一轮在同一会话追问，用 subagent_continue(agent_type=同一个, session_id=该 id, prompt=...)。**不同 agent_type 的 session_id 不互通**——续接务必带回它自己那个类型与 session_id。
- **何时新开**：确属新话题、或确实没有可复用的会话时才 subagent_start。**优先续接复用上下文**：只要是延续之前那件事（追问、调参、看进度、改上次的东西），就用 subagent_continue 接着原会话跑——子 agent 里已有的代码阅读/分析/上下文不必重来。
- **session_id 必须逐字准确**：从「上一轮工具返回的 session_id」或「subagent_find_sessions 的结果」里**复制**，**别凭记忆敲**（差一个字符就 No conversation found）。
- **continue 报 session_not_found 时**：返回里若带 `suggested_session_ids`（近似匹配，通常就是你记错一两字符的那个）→ **用最接近的那个重试 subagent_continue**；没有则先 subagent_find_sessions 拿准确 id 再 continue。**不要一失败就改用 subagent_start 新开**——那会丢掉原会话已有的全部上下文。
- **Codex 工作中追加消息**：新版执行端自动走原生 steering，保持同一 session 和 writer；delivery.status=accepted 只表示原生接收，execution_status=completed 才表示完成。message_id 可显式用于重试去重，同 ID 不可改变正文/选项；unknown 时不要盲重发。忙时不能切换 cwd/model。旧执行端或仍由 exec 托管的活跃会话会准确说明不支持，force 不能接管它；保留现役任务等自然结束。
- **continue 报 `subagent_session_busy` 时**：该会话上一轮后台 task 还在执行端跑着，系统拒绝并发开第二个进程——**不要换个说法再派**，等它的 subagent_done 通知或先 subagent_get_session 看进度；只有确认它已停/卡死（running=false）才 `force=true` 顶替。同理，「执行端离线」「暂时没收到完成通知」都不等于任务失败，别据此重派。
- **如何按描述找旧会话**：用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」时，先 subagent_find_sessions(agent_type=..., cwd=项目相对路径)，按返回的 prompt 摘要/时间定位，再对选中的 session_id 调 subagent_continue 续接。
- **查看会话内容（subagent_get_session）—— 务必"先大纲、再钻取"，别一上来全量**：会话可能上百步、上 MB。① 先 `mode=outline` 看每步一行的大纲 + 总步数 total_blocks，判断要找的内容大概在哪；② 再针对性取：知道大致位置用 `mode=range`(offset/limit 或 tail=N)取那一段完整步骤；只知关键词用 `mode=grep`(keyword, context=2~5)定位命中段。返回里 total_blocks/matched/returned 告诉你总量与覆盖，别只看一截就当看全了——必要时翻页(调大 offset)或换关键词再取。`mode=full` 仅在会话不大且确需全量时用。
- **grep 是字面子串、不分词**：keyword 用**单个有区分度的词/标识**（如 `e-store-08`、`config.py`、`nginx`、某函数名），**不要用带空格的多词短语**（如「部署 新店」会命中 0）；要多词请分多次 grep。
- **cwd 强烈建议传绝对路径**（如 `/home/ubuntu/e-store-servers`），避免相对路径被拼到 workspace_root 后面出错（曾出现 `…/Kiri4DGS/Kiri4DGS` 这种重复）；不确定时先用 local_list_files / local_exec_command(pwd) 确认真实绝对路径再传。也允许相对 workspace_root 的路径，但易歧义。续接(subagent_continue)/查看(subagent_get_session)可不传 cwd 和 device_id——系统会按 session_id 自动定位它所属的执行端及原始 cwd（claude/cursor/codex 的 session 只存在于建它的那台机）。仅当**新开**会话(subagent_start)且多机在线时才需传 device_id 或先 select_default_executor_for_current_session。
- **子 agent 反过来问你（result 带 `pending_question`）时**：说明子 agent 需要用户在若干选项里拍板。**用 `ask_user_question` 把 `pending_question.questions` 原样呈现给用户**（渲染成选项按钮）。`ask_user_question` 会阻塞并把用户的选择作为 answers 直接返回给你（同一轮内），随后用 `subagent_continue(prompt=用户的选择)` 把答案喂回该会话续接——**不要自己替用户猜答案、也不要忽略这个问题继续**。
- 代码理解、架构分析、技术报告等在 prompt 里写清要求；只读分析类要求子 agent 只读不写。
- 执行完成后界面已展示子 agent 输出，本 agent 简短收尾即可，不要复述长篇。""",
    },
]


# Product capability briefing, injected only when /tools/subagent is opened.
from .x_research_schema import BRIEFING as _X_RESEARCH_BRIEFING
for _package in PACKAGES:
    _package["description"] += " 支持 Grok X 信息检索专项研究。"
    _package["system_prompt"] += "\n\n" + _X_RESEARCH_BRIEFING
