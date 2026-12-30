"""subagent 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/subagent',
        "name": "Subagent 工具包",
        "description": "子 agent（claude / cursor / codex / agy / flops 云端对话）能力包。agent_type：claude=Claude Code CLI、cursor=Cursor CLI、codex=OpenAI Codex CLI、agy=Antigravity CLI（均在执行端本地跑，需对应 executor capability）、flops=另开一个 Flops 云端对话。agy 只读取目标设备 ~/.gemini/antigravity-cli/flops-agy-use-settings.json 的本地代理配置，按次注入子进程，不读取或修改 AGY settings.json。track：sync/notify/none。",
        "system_prompt": """## Subagent 工具包（已打开）— 统一子 agent 语义与编排规程
- **何时委派与如何沟通**：轻量状态查询或几步可读清的小事直接处理；代码改动、长耗时排障、独立研究或可拆分的子任务再委派。给子 agent 写 `prompt` 默认用自然、直接、按任务组织的语言，就像普通人跟自己的 coding agent 提需求一样，**不要强行套固定标题、编号模板或每轮重述背景与安全套话**；按任务复杂度和风险补充必要信息（目标、范围、禁止触碰边界、交付/验证要求；只读分析写明只读不写）——简单需求可以一句话，复杂任务确有帮助时再适度分点；`subagent_continue` 续接时充分利用已有上下文，只补变化和缺口。
- **一套工具、多种 `agent_type` 与路由边界**：用 `subagent_start` 新开、`subagent_continue` 续接、`subagent_find_sessions` 查找、`subagent_get_session` 读取、`subagent_list_models` 查目录。`claude`（Claude Code CLI）/ `cursor`（Cursor CLI）/ `codex`（OpenAI Codex CLI）/ `agy`（Antigravity CLI）在执行端本地跑，适合代码/项目任务；`flops`=另开一个 Flops 云端对话（服务端跑、无需执行端）；`grok`=Grok X 信息研究专项。用户明确点名某种类型时严格遵循，目标执行者不可用时如实回报、**不得擅自换人**；未点名且在既定授权内时按任务形态与在线设备能力合理路由（代码类优先 `claude`，若执行端仅上报其他本地 CLI 能力则选对应已上报类型）。
- **模型目录**：用 `subagent_list_models(agent_type, device_id?, cwd?, refresh?)` 查询目标执行端/当前用户渠道目录，把 `models[].id` 原样传入 start/continue 的 `model`。目录不保证账号调用权限；遇 `terminal_error`（附 `model_discovery`）不得自动换模型、重试或新开会话；查询失败看 `discovery_error`，不猜模型别名。
- **显式标题**：start 必填非空白 `title`（独立于 `prompt`）；continue 禁传 `title`，可随必填 `prompt` 传非空白 `update_title`。建议中文≤15字/英文≤30字母，简洁有区分度，不拿机器名、路径或整段 brief 当标题（写作建议，非硬限）。
- **`track` 必填（每次显式选、不继承上次）**：`sync`=阻塞等跑完直接拿结果（仅本地 CLI 支持，flops/grok 不支持）；`notify`=异步开启、完成后主动通知唤醒本对话；`none`=异步不追踪、后续需主动 `subagent_get_session`。长任务/后台任务优先 `notify`，开工后等通知，避免无目的高频轮询；确需立即拿到短任务结果才能决策时，允许使用 `sync` 或有界等待。
- **并行与写入协调**：互不重叠的独立子任务（包括同仓不同文件/模块）可并行派发；涉及重叠文件、共享状态或同一写入目标时须划清边界或串行协调，避免多写入者互相覆盖。
- **会话即线程与优先续接**：同一件事的延续（追问、调参、续改）优先用 `subagent_continue`（同一 `agent_type` + 逐字复制 `session_id`）复用上下文；确属新话题或无可用会话才 `subagent_start`。`continue` 报 `session_not_found` 时优先用 `suggested_session_ids` 或先 `subagent_find_sessions` 核实，不要直接新开丢上下文。
- **忙碌、中断与送达未知先核实，不盲重派**：遇 `subagent_session_busy`、工具调用中断、超时、执行端短暂离线或送达 `unknown` 时，**先用 `subagent_find_sessions` / `subagent_get_session` 核实真实会话与运行状态**，不盲目重发或另开第二份任务；仅在确认原任务已停/卡死（`running=false`）且确需顶替时才考虑 `force=true`。Claude Code 工作中追加消息看 `delivery.status`（`queued`/`accepted`）与 `execution_status=completed`；Codex 走原生 steering，`delivery.status=accepted` 不等于完成，忙时不可切 `cwd`/`model`，`force` 不会接管旧 exec，重试同一消息沿用 `message_id`（同 ID 不可改正文/选项）。
- **定位与读取其他会话**：`subagent_find_sessions(agent_type="flops", scope="all")` 查全部 Flops 对话（可用 `request_title_decrypt=false` 仅查 ID 避开解密弹窗）。Flops 普通读取推荐 `subagent_get_session(..., mode="outline")`（省略 `msg_id`/`run_id`），配合 `mode="range"`（`offset`/`limit` 或 `tail`）或 `mode="grep"`（字面子串、不分词，多词分次查）钻取；精确引用只传 `msg_id` 或 `run_id` 其一并省略其他模式/分页参数。CLI 默认 outline，Grok 省略 mode/锚按需传 `limit`。缺钥挂起时等待用户决策与自动续跑，不盲试。
- **`cwd` 与设备定位**：`subagent_start` 传本地 CLI 的 `cwd` 强烈建议用绝对路径（避免相对路径拼错），多机在线且未选默认执行端时传 `device_id` 或先 `select_default_executor_for_current_session`；续接/查看通常可省略 `cwd`/`device_id` 自动定位。
- **子 agent 反问（`pending_question`）**：原样用 `ask_user_question` 呈现给用户，拿到 `answers` 后在同一轮内用 `subagent_continue` 喂回原会话，不替用户猜答也不忽略。
- **回调核验与收尾推进**：收到子 agent 结果后，按任务风险核对实际代码、产物、接口或运行态（回执不等同于已在目标环境生效）；在已有明确授权内整合结果并推进下一步，超出授权再请用户拍板。界面已展示子 agent 输出时本回复简短整合即可，不做机械复述。""",
        # 注：本地代码引用格式说明（<flops_ref .../>，兼容旧 [[ref:...]]）与 /tools/on_executor/basic 共享，统一由
        # agent.llm_system.prompts.format_output_format_rules 归入「## 输出格式约定」按有效已开包条件注入并去重。
    },
]


# Product capability briefing, injected only when /tools/subagent is opened.
from .x_research_schema import BRIEFING as _X_RESEARCH_BRIEFING
for _package in PACKAGES:
    _package["description"] += " 支持 Grok X 信息检索专项研究。"
    _package["system_prompt"] += "\n\n" + _X_RESEARCH_BRIEFING
