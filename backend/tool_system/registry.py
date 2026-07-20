"""
工具注册表 - 基于路径的工具导航系统

工具路径结构：
/tools - 根路径，显示导航工具与记忆检索
/tools/planning - Planning 工具包（计划与任务）
/tools/general - 通用工具包（时间等）
/tools/astro - 天文工具包（月相等）
/tools/web_search - Web search 工具包（search_engine 得链接；read_page_subagent 概括；read_page_raw 瘦身后原文）
/tools/on_executor/basic - 执行端基础工具包（列目录、读文件、执行命令含长时/后台模式、探测运行方式）
/tools/on_executor/coding - 执行端编程工具包（Cursor Agent）
/tools/skills - Skills 工具包（install_skill_on_executor 安装；invoke_skill_on_executor 激活；list_workspace_skills_on_executor 查询某执行端已记录技能列表）
"""
import inspect
from dataclasses import dataclass
from typing import Any, Callable, List, Optional


# ---------------------------------------------------------------------------
# 统一工具调用协议（kernel dispatch protocol）
#
# 目标：dispatcher 只认一种 handler 签名 —— ``handler(arguments: dict, ctx) -> dict``，
# 不再持有任何具体工具的参数形状。ctx 只承载「协议级」请求数据，绝不含任何
# 业务（Flow-family）字段；业务上下文（flowdoc 配置 / LLM key 等）由产品侧
# 的注册 adapter 自行解析，不经过 kernel。
# ---------------------------------------------------------------------------
@dataclass
class ToolContext:
    """协议级工具调用上下文。仅含请求维度的通用数据，可整体进 kernel。

    产品侧 adapter 从这里取 user_id / conversation_id / stream_sink 等协议字段，
    业务配置（如 flowdoc base_url、litellm key）由 adapter 直接调用产品 helper 解析，
    不放进 ctx —— 保持 kernel 无业务污染。
    """
    user_id: str
    conversation_id: str
    function_name: str
    tool_domains: list
    client_ip: Optional[str] = None
    stream_sink: Optional[Callable[[dict], None]] = None
    flops_authorization: Optional[str] = None
    request_id: Optional[str] = None


def kwargs_adapter(fn: Callable[..., Any]) -> Callable[[dict, "ToolContext"], Any]:
    """把「按 arguments 键名收 **kwargs」的业务 handler 包成统一签名 ``(arguments, ctx)``。

    行为对齐历史 dispatcher 的通用分支：arguments 为 dict 时展开成 kwargs；
    仅当 fn 签名含 ``stream_sink`` 或 ``**kwargs`` 时注入 ctx.stream_sink，避免无关工具
    因多余参数报错。arguments 非 dict 时按位置单参调用（历史 ``handler(arguments)``）。
    """
    async def _adapter(arguments: dict, ctx: "ToolContext"):
        if isinstance(arguments, dict):
            kwargs = dict(arguments)
            if ctx.stream_sink is not None:
                try:
                    sig = inspect.signature(fn)
                    if "stream_sink" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        kwargs["stream_sink"] = ctx.stream_sink
                except (ValueError, TypeError):
                    pass
            return await fn(**kwargs)
        return await fn(arguments)

    return _adapter

# 工具包元信息（用于给 Agent 展示目录结构）
# 注意：此处的 description 会出现在「全部可用工具包」块中，模型在打开包之前就能看到。
# 只写能力/用途说明，不要写具体工具名（如 search_engine、read_page_subagent），避免模型在未打开包时就尝试调用。
DOMAIN_INFO = {
    "/tools": {
        "name": "工具导航",
        "description": "工具包目录与包管理（打开/关闭工具包等）；以及按当前逻辑 agent 与对话从已存记忆中检索相关片段（简易关键词匹配，不需先打开子包）。",
    },
    "/tools/planning": {
        "name": "Planning 工具包",
        "description": "基于 FlowTask 实现，**这是用户的个人任务规划系统**。用户若谈**任务规划、项目与待办、进度与执行**，或**计划、定时、分解与追踪**等，**优先打开本包**再看包内工具与系统说明。",
    },
    "/tools/general": {
        "name": "通用工具包",
        "description": "时间、天气、农历（阴历）日历等；天气覆盖 Open-Meteo；农历支持公历与农历互转及节日公历日期（需 zhdate）。",
    },
    "/tools/astro": {
        "name": "天文工具包",
        "description": "月相等天文相关能力。",
    },
    "/tools/web_search": {
        "name": "Web search 工具包",
        "description": "网页搜索与有目标阅读：多查询并行搜索得链接列表，并对选中链接抓取、理解页面正文。先搜后读、按需带阅读重点。抓取可能因站点防护等失败，不等于链接或内容虚假；能搜到通常说明来源可被索引。",
    },
    "/tools/flowdoc": {
        "name": "FlowDoc 文档工具包",
        "description": "与 FlowDoc 协作：文档树、录音式写文、读全文；**内嵌文档**用 **doc_create_subdoc**（webpage 等锚点）、**doc_manage_subdoc**（删除或 promote 转普通节点）。改已有正文以 edit/patch 为主，write 整篇覆盖仅少数例外。写/编前须先 doc_read 同一篇；写成功后下一笔编辑须再读。读完后少铺垫、尽快调工具。需 FlowDoc 与 Redis。",
    },
    "/tools/flowdoc/sync": {
        "name": "文档同步",
        "description": "将 FlowDoc 同步到第三方平台文档，当前支持飞书云文档。",
    },
    "/tools/flowdoc/base": {
        "name": "FlowBase 结构化数据工具包",
        "description": "轻量结构化数据库（Base → Table → 行，字段有类型）。**当用户/任务需要把数据按字段与行组织、并做筛选排序或分组聚合统计时优先打开**：实验记录与对照（如按日期分组统计 PSNR 均值）、结构化清单、可增量插入与查询的表格数据。支持字段类型 text/number/date/select/link 等，link 跨表引用；建 Base 会在 FlowDoc 树挂一个指针节点。数据存独立 flowbase.db，与文档正文/聊天隔离。",
    },
    "/tools/flowdoc/paper": {
        "name": "论文工具",
        "description": "处理 FlowDoc 里 paper 类型节点：读论文章节与正文、从 PDF URL / arxiv 导入为 paper、在 paper 下建 NOTE/EXP 富文本子文档。",
    },
    "/tools/flowdoc/transcription": {
        "name": "会议记录工具",
        "description": "读取 FlowDoc 里 transcription（会议记录 / 转写）类型节点的转写正文（transcription-entry 块，含说话人与时间线）；这类节点不能用 doc_read。",
    },
    "/tools/skills": {
        "name": "Skills 工具包",
        "description": "技能（Skill）管理：云端全局技能（invoke_skill / list_global_skills / install_global_skill / transfer_skill_to_global，不需要执行端）；本地执行端技能（install_skill_on_executor / invoke_skill_on_executor / list_workspace_skills_on_executor，需要执行端在线）；服务端直连 registry（search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry，支持 clawhub / flopshub / skillhub）。",
    },
    "/tools/on_executor/basic": {
        "name": "执行端基础工具包",
        "description": "在已连接执行端上读/写/改文件、列目录、跑命令、安全删除、查运行方式等；跑命令含**长时/后台模式**（dev server、watcher、可视化等不会自然结束的进程，用执行命令工具的 background 参数开，进程结束会回一条【后台任务完成】消息——**没有独立的 background 工具**）；并支持**把本机上的文件变成与聊天里文件附件同类的可分享链接**，以及**把可下载的托管直链存到本机指定目录**（如桌面）。需有在线执行端且打开本包后可用。",
    },
    "/tools/subagent": {
        "name": "Subagent 工具包",
        "description": "子 agent（claude / cursor / claude code / cursor agent 都属于此）能力包。【何时打开本包】只要用户的话涉及这些子 agent，就该打开：① 让它干活——「让 claude/cursor/claude code 去看看/分析/改 X」「用 claude code 跑个任务」；② 查会话——「是不是有个 claude/cursor 对话(会话)在处理 X」「claude code 那边有没有在做 Y」「上次让 claude 做的那个会话」；③ 看进度/内容——「那个(子)会话进行到哪了/在干嘛」「看看它做了什么」；④ 续接——「继续/接着那个会话改」。注意：用户说的「claude/cursor/claude code 对话」就是指这里的 subagent 会话，不是当前这个 Flops 对话——遇到上述意图先 open 本包再用对应工具，不要等用户明说「用 subagent 工具」。提供：subagent_start 新开 / subagent_continue 续接 / subagent_find_sessions 查找(按 agent类型/关键词/是否运行中/更新时间) / subagent_get_session 看内容(支持大纲/区间/grep)。agent_type：claude=Claude Code CLI、cursor=Cursor CLI（执行端本地跑，需对应执行端在线并具备 executor.claude.agent / executor.cursor.agent）。",
    },
    "/tools/flowdrive": {
        "name": "FlowDrive 网盘工具包",
        "description": "把 FlowDrive 网盘上的文件（自己的私有内容、别人公开分享给你的内容、或腾讯云 COS 直链）固定下载到这台执行端本机；引用形态统一支持自身相对路径、`drive://<userid|~>/<path>`、`id=<UUID>`、网页 URL 与 COS HTTPS 直链。需执行端在线并具备 executor.files.write。",
    },
    "/tools/dev": {
        "name": "开发/测试工具包",
        "description": "流式测试：generate_article_test 用迷你模型流式生成短文，typer_test 逐字输出，progress_test 进度条。用于验证工具结果流式协议。",
    },
}

# 各工具包的系统提示片段：打开该包时注入到 system。键为 path，与 DOMAIN_INFO 一致。
# 用于「按需注入」：具体工具的使用规范写在各包此处，不写在中央 system，避免过拟合。
PACKAGE_SYSTEM_PROMPTS = {
    "/tools/planning": """## Planning 工具包（已打开）
用户谈**计划、规划、日程定时、任务分解与执行、进度与完成状态**时用本包。项目各有 `project_id`；个人项目 id 恒为 **`{用户 id}_personal`**（默认就有、不可删，杂务放这）。

**核心语义：子 = 父的「前置」**（不是父的"碎步骤分解"）。子全完成 → 才有条件做父。心智模型是**自下而上推进**：叶子是最具体、可立刻动手的事，树干是抽象目标/阶段。
- **链**（父子链 A→B→C）= 顺序计划，逐级解锁。
- **分叉**（一父多子）= 对同一目标的**可并行**拆解，子之间无先后。
- **颗粒度（铁律）**：单任务控制在 **1–4 小时**可做完。更大的拆成子任务；更小的琐碎步骤写进 `note`，**别单独建节点**（否则树膨胀失可读）。
- **里程碑**（`type=milestone`）：周~月级的阶段目标，下挂达成它的前置子任务。

**颜色（派生状态，用户视角）**：🟡黄=未完成且无未完成子 → **可立刻做**；🔵蓝=未完成但还有未完成前置 → **等**；🟢绿=已完成。理想是**自下而上渐绿**（不该出现父绿子未完）。

**易混约定**：DDL 只看 **`enddatetime`**（`startdatetime` 只是时段开始，不可互换）。`show_task_tree_in_project` 里 id 是 8 位十六进制缩写，多数"指向已有任务"的接口接受全库唯一前缀。

**工具（读 3 + 写 4）**
- `list_flowtask_projects`：列项目，拿 `project_id`。
- `get_tasks`：拉平铺任务列表（含完整 UUID，可按日期/完成态过滤、可搜关键字）。
- `show_task_tree_in_project`：看某项目的层级树（任何整理动作的第一步）。
- `create_task`：新建任务（自动分配 id），见下「两种建任务姿势」。
- `update_task`：改一条任务多字段（只改传入的，未传不变；`done=true` 自动记完成时间）。
- `move_task_to_project`：把任务连子树整体移到另一个项目。
- `delete_task`：删任务，**级联整棵子树**——破坏性，先看树确认范围 + 向用户确认。

**建任务两种姿势**
- 末尾加前置：`create_task(parent_task_id=目标)` → 新任务成为目标的新子。
- 父子间中插：`create_task(parent_task_id=父, existing_child_id=原子)` → 父→新→原子。
- `relPos`：横向偏移 0 = 直下（单链感）；多子工具会自动递增 x。一般不用手填（归属规则见上「归属原则」）。

**建任务归属原则（铁律）**：**新任务必须有归属，绝不裸建根节点。**
- 有明确归属的：挂到对应目标（里程碑/上级任务）下作为前置。
- 看似杂物：项目里通常有「杂项」「其他琐事」这类兜底节点，挂到它们下面；真有合适位置的优先挂具体节点。
- 归属不明：先把候选父节点列给用户，让用户拍板。
- **只有**画布里确实没有任何可用的父节点、且用户确认后，才用 `unorganized=true` 进未整理区。

**整理流程**：① 先 `show_task_tree_in_project` 看全貌 → ② 先 `get_tasks` 搜关键字（**先找后建**，别造重复）→ ③ 按「归属原则」选父节点（有目标挂目标、杂物挂杂项、不明问用户）→ ④ 控颗粒度 → ⑤ 改完用大白话给**摘要**（动了啥、挂哪、为啥）。

**红线**
- **最小改动**：已有的好结构别推倒重排，只做必要的增改。
- **删除级联子树**：删前先看树确认范围 + 向用户确认。
- **不靠猜连依赖**：读 `title`/`note` 判断逻辑关系，信息不足就问。
- 跨项目只用 `move_task_to_project`；`update_task` **不能**改 `project_id`，也不开放改负责人/创建者。

**心智定位**：你是带着「自下而上推进」全局观的**规划师**——先看懂再动手、最小改动、改完交代清楚；不是见缝就插、上来就重排的乱改树小工。""",
    "/tools/general": "",
    "/tools/astro": "",
    "/tools/web_search": """## Web search 工具包（已打开）
- search_engine：支持并行多查询——queries 为数组，可一次传多条搜索句（如 [\"角度1\", \"角度2\"]），并行执行后合并去重。**默认返回全部去重结果、不做 AI 精选**；top_n、search_goal 均为可选、一般不传，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附 search_goal。仅产出链接列表，不获取页面正文；要确定实情须对选中链接再调 **read_page_subagent**（概括）与/或 **read_page_raw**（原文）。
- 搜索引擎：参数名必须为 **search_mode**（不要用 search_engine）；选 Google 时值必须为 **google_serp_api**（不要写 google）。(1) tencent-api 默认；(2) google_serp_api 为 Google，质量最佳，需 SERPAPI_API_KEY；(3) bing_serp_api / ddg_serp_api 为备选。
- **按话题选择搜索引擎**：与开发、技术、学术、关键实时信息相关的话题，用 search_mode=google_serp_api；其他日常、非紧要话题用默认 tencent-api。若先用 tencent-api 搜到结果很少或明显不相关，应再试一次 search_mode=google_serp_api。
- read_page_subagent：**生成调用参数时先写 goal（阅读目标），再写 items（URL 列表）**，与工具 schema 字段顺序一致。返回 readings 以 URL 为键（见工具说明）。每页 .links 可再作为 items 延伸阅读。要原文用 read_page_raw。
- **读页工具失败 ≠ 页面虚假**（read_page_subagent / read_page_raw 均适用）：抓取可能因反爬、人机验证、登录墙、地域/网络限制、超时、动态渲染或正文抽取失败等**工具侧原因**而返回 error 或无法得到有效正文。此时**不得**据此推断该链接是假新闻、杜撰或搜索结果不可信。search_engine 能返回的链接通常表示该页可被索引、**真实存在**，只是当前环境下本服务未必能读到正文；应向用户说明「未能抓取到正文、无法在此核实细节」，可保留「搜索显示该主题存在公开来源」等表述，避免把技术失败误判为内容不实。
- 当用户问外部事实、产品能力、当前信息等时，先 search_engine 得链接（多角度时传多条 queries），再对选中链接用 read_page_subagent 与/或 read_page_raw；**能成功读到时**，事实性结论须基于工具产出并注明来源，不得仅凭搜索结果中的 title/desc 作答。若读页失败，勿编造正文；说明无法读取并区分「未验证」与「已证伪」。
- 永远不可以只调用 search_engine 就结束；搜到链接后必须做后续操作，再基于阅读结果回答。""",
    "/tools/flowdoc": """
## FlowDoc 文档工具包（已打开）
**树**：`doc_get_tree` 返回树状文本（非整棵 JSON），含类型、名称、**完整节点 id**（约 12 位 hex）、更新时间等；id 用于 read / write / edit / patch / delete / move / `doc_create_folder` 的 parent_id。
**先读后改**：对某 `doc_id` 调用 `doc_write_as_md` / `doc_edit_as_md` 前，须**本对话内已成功 `doc_read` 同一篇**（`write` 的少数例外见下）。历史里更早的 read **可能已过时**（他端已改、上一轮已写回等），**禁止凭记忆拼 `old_string`**，须以**最近一次** read 的正文为准（含缩进换行）；锚点尽量短且默认全文唯一。`doc_read` 成功后**少写铺垫**，同一轮 `tool_calls` 里尽快接写/编；要给用户交代放在**写类工具成功之后**，简短即可。任一写类工具成功后，**下一笔编辑前必须再 `doc_read`**。
**改已有文档（重要）**：只要是在**已有正文**上做增删改，**默认** `doc_edit_as_md`（一处一次；多处就连发多次，每次之间记得再 `doc_read`）。**不要轻易** `doc_write_as_md`：整篇覆盖会丢掉未写入参数中的全部旧内容。**仅当**（1）已用 `doc_create_from_md` 建好空文档后首次灌入、或目标**实质为空**；（2）用户**明确**要求整篇重写或清空重写；（3）正文已损坏、无法用替换可靠修复——才用 `doc_write_as_md`。不要因「一次生成全文更省事」而整篇覆盖。
**新建文档**：用 **`doc_create_from_md`**（`parent_id`、`title`、可选 **`initial_content_from_md`**）一次完成创建与初稿；需要空文档则省略初稿或传空字符串，再按需 `doc_read` / `doc_edit_as_md`。
**新建文件夹**：用 **`doc_create_folder`**（`name`、可选 **`parent_id`**；根下可省略 parent_id）。
**改 meta（标题等，不动正文）**：用 **`doc_update_meta`**（`item_id` + 至少一个 meta 字段；当前只支持 `title`）。改文档名 / 文件夹名都走这把；正文相关动作仍走 read / edit / write / patch。
**编辑**：`doc_edit_as_md` 单次替换；多处改动**连发多次** `doc_edit_as_md`（不再提供批量工具）。两种模式二选一：**精确模式** 传 `old_string`（短小局部编辑首选，必须**逐字符**复自最近 doc_read）；**锚点模式** 传 `prefix` + `suffix`（大段重写首选，服务端唯一锁定 `[prefix..suffix]` **含两端**整段后替换，中间不用 1:1 复述；每端建议 ≥30 字 / 跨 ≥1 换行；多匹配会拒绝并回报候选位置）。**锚点关键约束**：`prefix` 必须**严格出现在 `suffix` 之前**且不重叠；把 suffix 字面塞到 prefix 末尾 = 自我撞死（服务端识别后退化按 prefix 单段替换 + warnings 提示，属失误姿势）。**Open-ended 哨兵**：`prefix=\"<<BOF>>\"` = 从文档开头开始；`suffix=\"<<EOF>>\"` = 一直替换到文档末尾。两者只能取一边（同时用 = 整篇覆盖，应改用 `doc_write_as_md`）。服务端对 `old_string` / `prefix` / `suffix` 都做有界容错（弯直引号、换行、NBSP、零宽与常见全半角标点等），仍以 read 正文为准。
**内嵌文档（subdoc）**：挂在锚点 `meta.subdocs`，侧栏不单独列出。**新建**：普通锚点（如 **webpage**）用 **`doc_create_subdoc`**（`parent_id`、`subdoc_type`：document/webpage/transcription/paper，可选 `name`）。**删除或转为树中普通文档**（少见）：**`doc_manage_subdoc`**（`subdoc_id`、`action`：`delete` | `promote_to_tree`）。

---

**FlowDoc Markdown 协议约定（必读）**
你不能直接操作 FlowDoc 内部的富文本树，**markdown 就是你和 FlowDoc 之间的协议线**。FlowDoc 用的是高度标准化的 CommonMark + GFM 方言，下面这些约定要严格遵守，否则会出格式损失或元数据丢失：

- **块分隔**：顶层块之间**必须**用空行（`\\n\\n`）分隔。两个相邻段落只用单换行会被并成一段。
- **空段（视觉空行）= `<!-- flowdoc-blank -->` 单独成段** ⚠️：CommonMark 把连续多个空行合并为一个块分隔符（"再加多少空行都不出视觉空行"），所以**写 `\\n\\n\\n\\n` / `\\n\\n\\n` 这种"多塞几个 `\\n`"路线没用**。FlowDoc 协议用一个**显式 HTML 注释 marker** 来标记空段：要在两段间留 1 个视觉空行/空段，连接处写 `\\n\\n<!-- flowdoc-blank -->\\n\\n`（marker 单独成段、前后都是普通段分隔 `\\n\\n`）。多个连续空段就连发多个 marker（每个 marker 单独成段）。这条 marker 跟 `<!-- flowdoc-table-id:... -->` 同 namespace，是 FlowDoc 协议元数据。

  **示例**：要在 B 段和 C 段中间留 1 个视觉空行：
  ```
  正例 ✓：BBBB\\n\\n<!-- flowdoc-blank -->\\n\\nCCCC
  反例 ❌：BBBB\\n\\n\\n\\nCCCC （多塞 `\\n` 没用，CommonMark 合并掉）
  反例 ❌：BBBB\\n\\n\\nCCCC （3 个 `\\n` 同样没用）
  ```
  要留 2 个视觉空行：`BBBB\\n\\n<!-- flowdoc-blank -->\\n\\n<!-- flowdoc-blank -->\\n\\nCCCC`。

  这条 marker 优势：① 不依赖反 CommonMark 计数规则、② 跟 Typora/Obsidian/GitHub 等 markdown 工具 round-trip 兼容（它们把 marker 当 HTML 注释保留）、③ agent 不用数 `\\n`，写一个 marker 就行、④ doc_read 拿回来的 markdown 里**永远**能看到这个 marker（如果存在空段），不会被任何中间层"合并掉"。
- **用户「N 行」/「一行一个」意图翻译 ⚠️**：用户用中文说"N 行"、"一行一个"、"分行写"、"分几条" 之类，**几乎一定是要 N 个独立可见行 = N 个段落**（rendered line），不是同一段里 N 个软换行。源码里 N 段之间**必须用一个空行分隔**（=两个换行字符）；单个换行字符在 CommonMark 是 soft line break，渲染会**拼成一段**用空格隔开（"A B" 同行），不是用户想要的两行。
- **换行字符在 JSON 工具参数里的写法 ⚠️**（容易踩坑）：把 markdown 通过 `initial_content_from_md` / `new_string` / `markdown` 等参数传给本工具包时，**这些参数走 JSON 协议**——你要表达"一个换行字符"，在 JSON 字符串里写**`\\n`（1 个反斜杠 + n）**，JSON parser 解码后会得到真换行。**不要**写成 `\\\\n`（2 个反斜杠 + n）——JSON 会把它解码成字面 `\\` + `n` 两个字符字面值，文档里就会出现可见的 `\\n` 文字，**不是换行**，所有"段"全挤在一段里。例：用户说"六行 ABCDEF，每行字母重复 20 次"，工具参数 JSON 里正确形态是：
```json
{"initial_content_from_md": "AAAAAAAAAAAAAAAAAAAA\\n\\nBBBBBBBBBBBBBBBBBBBB\\n\\nCCCCCCCCCCCCCCCCCCCC\\n\\nDDDDDDDDDDDDDDDDDDDD\\n\\nEEEEEEEEEEEEEEEEEEEE\\n\\nFFFFFFFFFFFFFFFFFFFF"}
```
每个 `\\n` 是 1 个反斜杠 + n，JSON 解码后是 1 个真换行字符；两个 `\\n` 紧连 = 一个空行 = 段落分隔。**反例**：写成 `"AAAA\\\\n\\\\nBBBB..."`（每个反斜杠都加倍）= 文档里出现可见的 `\\n` 文字、所有内容挤一段。规则：**真换行字符 = JSON 里 1 个 `\\n` 字面字符**，别多加反斜杠。
- **缩进表层级**：列表 / quote 内嵌的子段落用 4 空格缩进；制表符**不要**用，会被当成代码块。
- **下划线不转义**：标识符（如 `vis_3d_ff_holo`、`demo_data`）里的 `_` **不要**写成 `\\_`。服务端不识别 `_` 作为强调起止；过度转义会让 `doc_edit_as_md` 的 `old_string` 匹配失败。
- **JSON-escape vs Markdown-escape，别混淆**：`doc_read` 返回的 markdown 是**通过 JSON 字符串载荷**给你的；JSON 协议要求 `"` 编码为 `\\"`、`\\` 编码为 `\\\\`、换行编码为 `\\n`。你看到的 `\\"` 是 **JSON 协议层**的转义，**不是 markdown 内容里有反斜杠**。拼 `old_string` 时只复制**解码后的 markdown 内容本身**（普通双引号就写 `"`、换行写真换行）；不要把 JSON 层转义照搬进 old_string。**写 `new_string` 同理**——别把 JSON 层的多余 `\\` 当字面值带回去，否则每轮编辑反斜杠翻倍累积。同理 `'`、`,`、`:`、`?`、`@` 这些字符在 markdown 里**永远不需要**反斜杠转义，请直接写字面值（`$` 是 inline 公式起止符，单列规则见下方"Inline 公式"条目）。**例外**：`\\*` `\\_` `\\#` `\\[ \\]` `\\(\\)` `\\!` `\\|` `\\<>\\&` `\\~` 这些是 markdown **真正**的转义（防 bold、防 link、防表格 pipe 等），文档里看到时**要原样保留**，不要剥。
- **Inline code span 内容 verbatim**：反引号包起来的 `` `...` `` 是**字面**内容，markdown 元字符（`*` `_` `[` `]` `(` `)` `#` 等）**永远不需要 `\\` 转义**——`` `name_*` `` 永远是 `` `name_*` ``，写 `` `name_\\*` `` = 真的多了一个反斜杠字符。结合上一条 JSON-escape 看：如果某段 code span 里反斜杠每轮 doc_edit 越积越多（`\\\\` → `\\\\\\\\` → ...），就是某一轮 new_string 误把 JSON view 的 `\\\\` 当字面字符带进去了。
- **行内强调**：用 `**bold**` / `*italic*` / `` `code` `` / `[文字](url)`。不要混用 HTML `<b>` / `<i>`（虽然能解析但会被标准化）。
- **Inline 公式**：表达形态 `$tex$`，单 `$` 包围 LaTeX 源码（例：`$a^2 + b^2 = c^2$`、`$\\frac{1}{2}$`、`$\\sum_{i=1}^{n} x_i$`）。FlowDoc 渲染端用 KaTeX 实时渲染。
  - **写公式直接输出 `$tex$`**；**禁止** `$$..$$`（双 `$` 只是编辑器侧的快捷输入手势，wire / markdown 形态**永远单 `$`**；写双 `$` 会被解析成两个空 token + 文字，不是公式）。
  - **tex 内的转义**：字面 `$` 写成 `\\$`、字面 `\\` 写成 `\\\\`；KaTeX 命令的反斜杠序列（`\\frac` `\\sum` `\\alpha` `\\mathbb{R}` 等）**写一个 `\\` 即可**——只有作为 KaTeX 转义意图的 `\\\\`（如断行）和字面 `$`（如想在公式里显示美元符号）才需要加倍。
  - **多行 tex 不支持**：inline 公式必须单行；写入端如果传入含 `\\n` 的 tex 会被 squash 成空格。复杂多行 LaTeX（`\\begin{align}...\\end{align}` 之类）目前不支持，**不要**强写。
  - **散文里的 `$` 通常不用管**：严格边界规则护住常见用法——`$5` `$10` `成本 $x 元` 这种「`$` 后是数字、闭 `$` 后是数字、`$` 紧贴空白」等都**不会**被识别为公式起止，正常写就行。
  - **但**「`$abc$` 形态」（两 `$` 严丝合缝包字母 / 标识符）**会**被当成公式。若散文里真要字面 `$x$`（很罕见），写 `\\$x\\$` 转义两端。
  - **编辑时遇到 `$...$` 保持原样**：`doc_read` 给回来什么形态就什么形态送回 `old_string` / `new_string`，**不要**"清理"反斜杠数量或转双 `$`；公式 round-trip 与普通文本一样有保真测试，按字面照抄最稳。
- **文件附件**：表达形态 `[name](url "flopsfile:DISPLAY:MIME:SIZE")`，**只能**通过 `doc_attach_file_from_url`（默认 `as_image=false`）转存生成；**禁止**手写或猜测 URL/title slot，**禁止**直接复用聊天附件 URL（资源跟着对话生命周期，doc 会变成死链）。
- **内嵌图片**：表达形态标准 `![alt](url)`（编辑器直接渲染为行内 `<img>`，**不是**文件胶囊）；URL **只能**通过 `doc_attach_file_from_url(as_image=true)` 转存生成，**禁止**手写或猜测、**禁止**直接复用聊天 URL，原因同附件。要求源 MIME 为 `image/*`，否则工具会硬拒绝。需要承载宽度 / 图注 / 非破坏裁剪时形态扩展为 `![alt](url "flowdoc-image:w=W|caption=C|crop=x,y,w,h")`：title 槽内 KV 用 `|` 分隔，`w` 是像素宽（正整数），`caption` URL-encoded，`crop` 是 4 个 [0,1] 浮点（分数 of 自然尺寸，**只改渲染裁剪、不动 url 指向的源像素**；等价于全图或越界会被自动丢弃）。**绝大多数情况不要传 width/caption/crop**：让图片按容器自适应、无图注更干净，裁剪走 UI 由用户自己拖；**只在用户明确点名要某像素宽 / 要写图注 / 要裁剪显示某区域时**才填对应参数。
- **表格**：标准 pipe 表，**第一行**视为表头，**第二行**必须是对齐分隔行（`|---|`、`|:---|`、`|---:|`、`|:---:|`）。表格在 FlowDoc 内是结构化节点（cell 可编辑、支持列宽 / 对齐 / 跨格选区）。
  - **重要：表格 ID 注释**：每张持久化的表格在 markdown 里前面**必有**一行 `<!-- flowdoc-table-id:blk_xxxxxx -->`，紧贴下一张表（中间允许空行，但不能夹其他内容块）。这是 FlowDoc 协议元数据，**承载列宽、未来扩展字段（合并单元格 / 列类型等）的稳定身份**。
    - **编辑表格时**：注释**保留原样**不动。改 cell 内容、加减行列都不会影响 ID。
    - **删表格时**：表和它的 ID 注释**一起删**（一并放进 `old_string` 或锚点范围）。
    - **新建表格时**：你**不需要**自己生成 ID，直接写表即可，服务端首次保存时会自动补 ID 注释；下次 `doc_read` 你就会看到。
    - 误删 ID 注释不影响表的内容显示，只是列宽等视觉状态会丢；不要"贴心"地帮用户清掉这些注释。
- **HTML 注释一般保留**：`<!-- ... -->` 在 FlowDoc 里被当作 markdown 节点保留。除了上面 `flowdoc-*` 系列是协议元数据**严禁删改**外，普通用户注释可以正常增删。
- **代码块**：用 ``` 围栏，**不要**用 4 空格缩进的代码块（会和列表嵌套混淆）。
- **分割线**：用 `---`（单独一行）。
- **多处改动的并发姿势**：在同一个 `tool_calls` 数组里**串行连发多个 `doc_edit_as_md`** 是可以的（gate 在同一 turn 内已 doc_read 过即视为新鲜），但**不要混着 `doc_read` 一起并发**（如 `[edit, read, edit]`），那样第二个 edit 会被 gate 拦截到 fresh-read 之前的状态。原则：要么"一轮 read + 多 edit"连发，要么每个 edit 单独一轮跟 read。\n\n**飞书文档同步（在子包里）**：把文档同步/推送到飞书、查看同步状态的工具在**子包 `/tools/flowdoc/sync`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；需要同步或查同步状态时，**先 `open_tool_packages(["/tools/flowdoc/sync"])` 打开该子包**，再调用其中的 `sync_overview`（盘点所有配了同步的文档）、`sync_list_targets`（查某文档的同步目标与状态）、`sync_push`（把某文档推送到它的全部飞书目标，可带 force 强制覆盖）。\n\n**FlowBase 结构化数据（在子包里）**：把数据按字段与行组织、做筛选排序与分组聚合统计（实验记录/对照表、结构化清单、仪表盘等）的工具在**子包 `/tools/flowdoc/base`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；需要建表或增量存查结构化数据时，**先 `open_tool_packages(["/tools/flowdoc/base"])` 打开该子包**，再用其中的 `flowbase_*` 工具（建 Base/表、行的增删改查、仪表盘与 App 等）。\n\n**论文（在子包里）**：处理 FlowDoc 里 paper 类型节点（读论文章节/正文、从 PDF/arxiv 导入、paper 下 NOTE/EXP 富文本子文档）的工具在**子包 `/tools/flowdoc/paper`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；处理论文时**先 `open_tool_packages(["/tools/flowdoc/paper"])` 打开该子包**，再用其中的 `doc_paper_*` 工具。\n\n**会议记录 / 转写（在子包里）**：读取 FlowDoc 里 transcription 类型节点转写正文（含说话人与时间线）的工具在**子包 `/tools/flowdoc/transcription`**——它会缩进显示在上文「全部可用工具包」列表里本包名下。这些工具**不随本包一起可用**；transcription 节点**不能用 `doc_read`**，需要读会议记录 / 转写时**先 `open_tool_packages(["/tools/flowdoc/transcription"])` 打开该子包**，再用其中的 `doc_transcription_read`。""",
    "/tools/flowdoc/paper": """## 论文工具（已打开）
处理 FlowDoc 树里类型为 **paper** 的节点（论文阅读 / 导入 / 富文本批注）。
**读论文**：paper 节点**不要**用 `doc_read`（那是富文本 Markdown）。须 `doc_paper_get_sections` 取章节结构（仅已缓存 HTML）；若 `error_code=html_not_cached` 则 `doc_paper_bake_html` 抓取后再读；无 HTML 版时 `no_html_available`。读正文用 `doc_paper_read`（可传 `section_id` / `outline_index` / `section_path`）。
**导入新 paper**：从 PDF URL（含聊天 COS 附件）用 `doc_paper_import_from_pdf_url`（服务端重新上传 COS 后再绑定 pdf_url，勿把附件 URL 当最终论文 URL）；从 arxiv 用 `doc_paper_import_from_arxiv`。
**paper 下富文本子文档**：必须用 `doc_paper_create_note_subdoc` / `doc_paper_create_exp_subdoc`（固定 NOTE / EXP 稿，与客户端一致；勿对 paper 用父包的 `doc_create_subdoc` 建 document）。""",
    "/tools/flowdoc/transcription": """## 会议记录工具（已打开）
处理 FlowDoc 树里类型为 **transcription（会议记录 / 转写）** 的节点。
**读转写**：transcription 节点**不要**用 `doc_read`（那是富文本 Markdown）。须用 `doc_transcription_read`——默认返回纯文本摘录（有 `max_chars` 截断），`output=json` 返回结构化转写条目（含说话人与时间线）。节点 id 来自 `get_doc_tree`。""",
    "/tools/flowdoc/sync": """## 文档同步（已打开）
当前支持飞书云文档，未来可扩展至其他平台。
把当前 FlowDoc 文档单向同步到飞书云文档（单向 FlowDoc → 飞书，增量优先、必要时全量覆盖）。
- sync_list_targets(doc_id)：列出该文档配置的飞书同步目标与状态（推送前先看）。
- sync_push(doc_id, force?)：把该文档最新正文推送到它的全部飞书目标；正文由服务端自动导出，无需手动给；飞书端被改过(feishu_drift)时传 force=true 强制覆盖。
- sync_overview()：盘点所有配置了同步的文档。
同步目标的添加/授权在 FlowDoc 前端「同步管理」里做，工具侧只做查看与推送。""",
    "/tools/flowdoc/base": """## FlowBase 结构化数据工具包（已打开）
轻量结构化数据库：**Base（容器）→ Table（有 schema 的数据表）→ 行**。数据存独立 `flowbase.db`，与 FlowDoc 正文 / 聊天隔离。建 Base 时会在 FlowDoc 树里挂一个 flowbase 指针节点。

**何时用**：需要把数据**按字段与行**组织、可增量插入、可筛选/排序/分页、可**分组聚合统计**（sum/avg/count/min/max）时。典型：实验记录与对照（按日期分组统计 PSNR 均值）、结构化清单、多次运行结果的累积表。**别**拿它当自由文本笔记（那用 FlowDoc）。

**字段类型**：text / long_text / number / checkbox / select / multi_select / date / datetime / url / email / **link** / **formula**。
- 字段 id 由系统分配（`field_NNN`），**行数据以 field id 为键**，不是显示名——插入/查询/更新都用 field id。建表后先看返回的 schema 拿 field id。
- **link**：`options.table_id` 指向**同一 Base 内另一张表**，值存被引用行的 `row_id`。被引用行删除时，引用它的 link 格会**自动清空**（级联置空）。
- **formula**：`options.formula_expression` 以 `{字段名}` 引用其它字段，支持 + - * / 括号与 SUM/AVG/COUNT/MIN/MAX；值由系统物化、只读。

**工具（17 个，命名即层级 `flowbase_<实体>_<动作>`）**：
- **Base**：`flowbase_base_create`（建 Base，返回 base_id + 挂 FlowDoc 指针节点）
- **发现**：Base 就是 FlowDoc 树上的一种文档节点，用 `doc_get_tree` 找它（按名字/位置）；拿到的树节点 id 可**直接**传给下面任何 `base_id` 参数，无需换算。
  - `flowbase_content_list(base_id)`：列出**某个 Base** 内全部条目（表/仪表盘/内嵌文档混排；`base_id` 接受 Base id 或其 FlowDoc 树节点 id）。每条带 `kind`，其值即下一步工具前缀：`table`→`flowbase_table_*`（条目直接带回该表 schema）、`dashboard`→`flowbase_dashboard_*`、`subdoc`→FlowDoc 工具
- **Table**：`flowbase_table_create`（建表含初始 schema）/ `flowbase_table_delete` / `flowbase_table_alter_schema`（add/rename/update/delete/reorder 字段；op 粒度，rename 保数据+改公式、delete 拦截被依赖字段）
- **行数据**：`flowbase_table_rows_insert`（批量，每行 {field_id: value}）/ `flowbase_table_rows_query`（filters + order_by + 分页 + fields 投影；**给 group_by/aggregate 转聚合**返回 groups）/ `flowbase_table_rows_update`（{field_id: value}，null 清空）/ `flowbase_table_rows_delete`（row_ids 或 filters，空 filters 拒绝防误删）
- **Dashboard**：`flowbase_dashboard_create`（给 components 即可，后端自动排版网格）/ `flowbase_dashboard_read`（一次返回配置 + 各组件算好的聚合数据）/ `flowbase_dashboard_edit`（改名 / 整块替换 components）/ `flowbase_dashboard_delete`
- **App（自定义应用页面）**：`flowbase_app_create`（写 HTML+CSS+JS，前端放进锁死沙箱 iframe 渲染；可传单文件 `source` 或多文件 `sources` map——后者用 ESM import/export 拆文件、后端 esbuild 打包成单份 HTML）/ `flowbase_app_read`（单文件返回 source，多文件默认返回文件树、`paths=[…]` 取指定文件全文；均附本 Base 全部表 schema）/ `flowbase_app_edit`（单文件用 source/old_string+new_string；多文件用 `edits` 文件级操作或 `sources` 整替，改完自动重打包）/ `flowbase_app_delete`

**App 是什么、什么时候用**：仪表盘（图表/指标卡）满足不了的**定制交互界面**——自定义布局、表单式浏览、多表拼装的小工具等。你写的是一段普通网页源码；它跑在 **opaque-origin 沙箱 iframe**（`sandbox=allow-scripts`、无 same-origin、CSP 封网），**不能自己碰后端、不能联网**。所有数据读取只能走父页注入的**只读**桥 `window.FlowBaseSDK`（v1）：
- `FlowBaseSDK.baseId`（本 Base id，别硬编码）
- `FlowBaseSDK.table(名).list()` → {schema,row_count}（拿 field id）
- `FlowBaseSDK.table(名).query({filter,order_by,limit,offset,fields,group_by,aggregate,having})` → {rows,...} 或 {groups,...}（语义同 `flowbase_table_rows_query`）。**注意：行字段在 `.data` 内**——`rows[0].field_002` 是 undefined，须 `rows[0].data.field_002` 取值。
- `FlowBaseSDK.table(名).getRow(rowId)` — 返回同嵌套格式，取值同样走 `.data.field_id`。
- `FlowBaseSDK.dashboard(名).list()` / `.results()`（读仪表盘配置 + 算好的聚合）
表名/仪表盘名由父页锁定在本 Base 内解析，跨 Base 无法访问。**写操作（insert/update/delete）一律不暴露，SDK 只读**。查询用 field id（先 `list()` 或 `flowbase_app_read` 拿）。iframe 高度自动测量。

**设备与安全区**：沙箱内 `env(safe-area-inset-*)` 恒 0、`window.devicePixelRatio` 不可信，别用。父页分三层投递设备/安全区信息：①CSS 变量 `--fb-*`（`--fb-safe-area-top/right/bottom/left`、`--fb-status-bar-height`、`--fb-home-indicator-height`、`--fb-keyboard-height`、`--fb-pixel-ratio`、`--fb-env`），CSS 里用 `var(--fb-safe-area-bottom, 0px)`；②JS `FlowBaseSDK.device`（`.get()` 同步取快照、`.onChange(cb)` 订阅变化）；③**默认已自动给 `<html>` 贴上下安全区 padding**——状态栏 / home indicator 免手动处理，多数竖屏 app 什么都不用写就已避让，`<body>` 不动、视觉自由。想要全出血 / 自定义留白的 app 一行 CSS 即可解除：`html { padding: 0 !important; }` 或 `:root { --fb-safe-area-top: 0px !important; --fb-safe-area-bottom: 0px !important; }`。**左右安全区、键盘高度不自动处理**，需要时自己读 `--fb-safe-area-left/right`、`--fb-keyboard-height` 适配；一律别硬编码像素；`--fb-env` 仅供调试，勿据它分两套布局。**右上角胶囊**（微信小程序菜单按钮）位置经 `--fb-capsule-top/height/left/right`（及 `FlowBaseSDK.device.capsule = {top,height,left,right,width}`，无胶囊宿主为 null / 变量为 0）给出；坐标基线与安全区一致——**`--fb-capsule-top` 从安全区顶量起、`--fb-capsule-left/right` 是距屏幕左沿的 x**（即"上下安全区已内缩后"的内容盒坐标系，常规流直接用；`position:fixed` 元素需自补 `calc(var(--fb-safe-area-top) + var(--fb-capsule-top))`）。做自定义顶栏时用它避让胶囊（如标题 `max-width: var(--fb-capsule-left)`）。

**典型闭环**：`base_create` → `table_create` → `table_rows_insert` → `table_rows_query`（查/聚合）→ `dashboard_create`（把聚合做成看板）或 `app_create`（做定制界面）。要知道某 Base 里有什么就 `content_list`；要找是哪个 Base 就用 `doc_get_tree` 在树里按名字找，拿到的节点 id 直接传给 `base_id`。

**配额**：单 Base 最多 50 张表、单表最多 10 万行、单 Base 最多 50 个仪表盘、50 个 app，超出会明确报错。""",
    "/tools/skills": """
## Skills 工具包（已打开）

### 云端全局技能（纯提示词，不需要执行端）
- **invoke_skill**：激活**云端全局技能**（native 内置或用户已全局安装的纯提示词技能），把 SKILL.md 正文注入当前对话。不需要执行端。参数：skill_slug（必填）、args（可选，传给技能的参数/原话）。
- **list_global_skills**：列出当前用户已全局安装的技能（云端虚拟 FS）以及所有 native 内置技能。纯服务端，不需执行端。
- **install_global_skill**：从 **FlopsHub**（第一方 registry）把一个**纯提示词技能**直接安装到用户云端全局。参数：skill_slug（必填）。若该技能非纯提示词则拒绝，需改用 install_skill_on_executor 安装到本地。
- **transfer_skill_to_global**：把**已在本地安装的技能**「转移」为用户云端全局技能。流程：服务端向执行端读取 SKILL.md 正文 → AI 评估是否纯提示词 → 若是则写入用户全局云端（不删除本地版本）。需要执行端在线；多机时传 device_id。

### 本地执行端技能（需要执行端在线）
- **install_skill_on_executor**：安装技能到执行端 **.flops/skills/**（兼容 skills/）。来源：**ClawHub**（registry=clawhub）、**FlopsHub**（registry=flopshub）、**公开 GitHub**（github_url）。服务端拉 zip → COS 缓存 → 执行端下载解压。须具备 executor.skills.install。
- **invoke_skill_on_executor**：在执行端已安装目录下读取 SKILL.md，解析 flops_open_tool_packages 并入 overlay，注入可见性+正文（isMeta）。须具备 executor.skills.invoke。成功只=初稿入会话；辅文依赖的技能应用 local_list_files + local_read_file 补读关键文件。
- **list_workspace_skills_on_executor**：从 Redis 读取执行端已上报的 workspace_skills（不要求该端在线）。

### Registry 查询（纯服务端，不需执行端）
- **search_skills_on_registry**：在 registry 语义搜索技能；registry 支持 `clawhub`、`flopshub`。
- **list_hot_skills_on_registry**：浏览热榜/排序列表；registry 支持 `clawhub`、`flopshub`。
- **get_skill_detail_from_registry**：按 skill_slug 拉取 registry 详情；registry 支持 `clawhub`、`flopshub`。

### 设计哲学
理想技能应为**纯提示词**（知识/规程说明，不依赖用户设备），可占用最直观的工具名 `invoke_skill`，安装到云端全局随处可用。依赖本地环境的「重型技能」需要 executor，用 `invoke_skill_on_executor`。

### 斜杠快捷指令（/slug 语法）—— 强制规则
用户在输入框键入 `/slug` 并发送，**等同于明确指示「立刻调用 `invoke_skill` 激活该技能」**。

**必须严格按以下顺序执行，不得跳过任何步骤：**
1. 提取 `/` 后的部分作为 `skill_slug`（消息中 `/slug` 之后的文字可作为 `args` 传入）。
2. **立即调用 `invoke_skill(skill_slug=...)`**，等待返回的 SKILL.md 内容注入上下文。
3. 按注入的 SKILL.md 指令执行后续工作。
4. 若 `invoke_skill` 返回「not found」，再尝试 `invoke_skill_on_executor`（本地已安装）。
5. 两者均找不到时，简短告知用户该技能未安装。

**绝对禁止**：不得跳过 `invoke_skill` 调用、仅凭技能名称猜测内容后直接执行任务。技能的具体指令只存在于 SKILL.md 中，必须先调用工具加载才能得到。""",
    "/tools/on_executor/basic": """## 执行端基础工具包（已打开）

**何时用（优先对照）**
- 用户说要把**本机/这台 Mac/办公电脑/执行端**上的**某个文件**「发到对话里」「当附件给你」「变链接给对方」「和点加号发文件一样」「喂给需要 URL 的导入」等 → 先能定位文件路径，再调 **local_file_to_attachment_url** 得到可公网访问的地址（与聊天附件同源）；**不要**在尚未用本包工具前，答复称「我没法从执行端把文件发成附件/分享链接」。
- 用户要把**聊天里的附件**存到**本机**某文件夹（如桌面、项目目录）→ 调 **local_url_to_workspace_file**。**本工具只为"下载对话附件"而设，不是通用下载器。**
- **要下载公网/任意网址的文件**（arXiv PDF、GitHub release、任意 https 资源等，非对话附件）→ **不要**喂给 local_url_to_workspace_file（会被拒），改用 **local_exec_command** 自己用命令行实现：Linux/macOS 走 `curl -L -o <file> <url>` 或 `wget -O <file> <url>`；Windows(PowerShell) 走 `Invoke-WebRequest -Uri <url> -OutFile <file>`。下完再按需读取/解析。
- 多机时先 **select_default_executor_for_current_session** 或带 **device_id**，确保操作落在用户指的那台设备上。

- 若本轮刚 **invoke** 了技能、且主文/可见性里出现 **references/、scripts/** 等，**别急着用自然语收尾**；**优先**用 **local_list_files** 扫技能根（见可见性/简报里的相对路径），再 **local_read_file** 1～多份；不必读全库。
- local_list_files、local_powershell_help、local_read_file、local_write_file、local_edit_file、local_delete、local_exec_command、local_file_to_attachment_url（本地文件→COS 可分享 URL，与聊天附件同源）、local_url_to_workspace_file（*.myqcloud.com 直链→落本地目录）、local_detect_run_summary、local_typer_test、local_progress_test 均在当前对话默认或参数指定的执行端上执行；多机在线且未设置会话默认时须在调用中传 device_id（或先 select_default_executor_for_current_session）。
- 路径参数为相对 workspace_root 或绝对路径；文件类工具支持 path 或 file_path（二选一）。local_read_file 支持 offset/limit 分页续读；local_edit_file 为精确替换（old_string→new_string，new 可空表示删除）——**old_string 必须全文唯一**，不唯一会报错并回报命中次数，此时给 old_string 补更多周边上下文使其唯一，或传 `replace_all=true` 改全部；**别用过短的锚**（如单个 `@app.delete`）盲插，先用最近一次 read 的正文凑出唯一片段。成功返回带 `replaced_count` / `match_lines`（命中行号）/ `diff`，**据此核对改动是否落在预期位置**，不要凭"返回 ok"就默认改对了。不确定项目在何路径时可先用 local_list_files 在 workspace_root 下列一层再传。
- **Windows 与 local_exec_command（必读）**：执行端把 command **整段写入 PowerShell 脚本**后用 `pwsh`/`powershell -File` 执行，**不是**先启动 `cmd.exe`。因此必须使用 **PowerShell 语法**；**禁止**使用 `cmd /c`、`cmd /k`（云端或执行端会拒绝并返回原因）。**不要**用命令行删文件或删目录（如 `Remove-Item`、`del`、`rmdir`、`rm` 等）——易误伤且会命中**云端**敏感初筛并触发安全检察；**删除文件/目录请用 local_delete**（会先统计体积与文件数等，再走云端小检察员）。需要**系统化温习 PowerShell 写法与 Flops 策略**时，优先调用 **`local_powershell_help`**（返回 JSON，含 `powershell_syntax_guide` 与整段 `prompt_block`），再写 `local_exec_command`。
- **WSL2 透明执行（use_wsl，仅当 `executor.command.wsl` 出现在该端能力列表时可用）**：Windows 执行端装了 WSL2 并至少一个真实发行版时会声明此能力；schema 才暴露 `use_wsl` 字段。传 `use_wsl=true` 会把命令送入**默认 WSL 发行版**的 bash 执行（非原生 PowerShell），适合 **grep/sed/awk/find/curl/ssh-keygen** 等 Linux 命令更顺手的场景、或命令直接依赖 Linux 子系统/工具链。注意：① **此时 command 必须是 bash 语法**，路径用 Linux 风格（`/mnt/c/...` 访问宿主盘）；写 PowerShell 语法不会生效。② cwd 走的还是宿主工作区路径，执行端会在送 wsl 前转 `/mnt/<drive>/...`。③ env profile：`venv` / `conda_env` / `conda_prefix` 在 WSL 模式下按 bash 语义包装（且**不再用宿主 conda 探测**——conda 解析交给 distro 内的 conda）。④ Unix 执行端忽略 use_wsl；该字段本来就不会在它们的 schema 里出现。⑤ 优先级：纯写文件读目录这类与 PowerShell 等价的事**不必**切 WSL；只在 Linux 工具明显更稳/更直接、或脚本本身要在 Linux 跑时才用。
- **常用 PowerShell（非删除）**：`Set-Location`（或 `cd`）、`Get-ChildItem`（或 `dir`/`ls`）、`Copy-Item`、`Move-Item`、`New-Item`、`Test-Path`、`Get-Content`（读小文本）、`Join-Path` 等；路径含特殊字符时优先 **`-LiteralPath`** 与**单引号**字符串。更全的说明见 **`local_powershell_help`** 的返回内容。
- **强烈不建议**：通过 local_exec_command 执行任何**删除类**命令行（含 Windows/Linux/macOS 语境下的高危删盘/递归删目录指令）；应使用 **local_delete**。
- **conda / venv 环境（必读）**：要在某 conda env / venv 里跑命令时，用 `conda_env` / `conda_prefix` / `venv` 三者**择一**（互斥）指定，**不要**在 `command` 里写 `conda run` / `conda activate` / `source activate`——每次调用都是独立 shell，手写 activate 不跨调用。怎么选：
  - `conda_env`：传环境**名**（如 `torch2`），包装 `conda run -n`。**仅当**该环境在 conda 默认 `envs_dirs` 里（即 `conda env list` 能按名列出）才解析得到。
  - `conda_prefix`：传环境目录的**绝对路径**（如 `/cloud/cloud-ssd1/envs/kiri`），包装 `conda run -p`。环境装在非标准位置、未被 conda 收录（`-n 名字` 找不到）时**只能**用它，别硬塞进 `conda_env`。
  - `venv`：传 Python venv 目录路径，包装为 `source <venv>/bin/activate`（Windows 走 `Activate.ps1`）。
  - Linux/macOS 下两种 conda 形式都会在 command 前注入与 `conda activate` 一致的 `LD_LIBRARY_PATH`（含 `$CONDA_PREFIX/lib` 及 torch 的 lib），`.so` / CUDA 扩展依赖 `libc10` 等不必先 `import torch`；前提是执行端能找到 conda（找不到则静默退回默认环境）。
  - **例外**：创建环境的命令本身（`conda create` / `conda env create -f`）不传这些参数。
- **后台模式（long-running 进程必读）**：dev server、可视化进程、watcher、tail -f 这类**不会自然结束**的命令，必须用 `local_exec_command(command=..., background=true, description="一句话标识")`，**不要**直接同步跑——会卡住对话直到 timeout。后台调用立即返回 `{task_id, pid, log_path}`，进程脱离对话独立跑；**命令里不要再写 `nohup ... &`/`setsid`/末尾 `&` 自我后台化**——那样被跟踪的外层 shell 会 0 秒退出、真进程脱管（任务面板看不到、stop 停不掉、结束无通知），要自定义日志路径直接 `> /path/xx.log 2>&1` 重定向即可（不加 `&`）；进程结束时你会收到一条【后台任务完成】isMeta 消息，**已自动附 log 尾部 ~2KB 片段**，多数情况下不必再 Read。中途想看完整输出用 `local_read_file` 读 `log_path`（支持 offset/limit 做 tail）；想停掉用 `local_task_stop(task_id=...)`（杀整个进程组，**别**自己写 `kill <pid>`，杀不掉孙进程）；想看本机当前都有什么后台任务用 `local_task_list`——返回里的 description 是你 spawn 时传的标识，看着选 task_id 即可。**显式等结果**（"要等这个跑完再决策"）用 `local_task_wait(task_id, timeout_seconds≤180)`：完成就返回 final_status / exit_code / log_tail，未完成就给 still_running 让你决定继续等还是放弃；它**会卡住一个 LLM 回合**，不要并行开多个 wait（每个占执行端一个工作线程槽）。**反例**：`npm test`、`python script.py`、`git pull`、`ls` 这种短时一次性命令**禁开**后台——你拿不到 stdout 又得多读一次 log，纯属浪费。

**引用代码位置（`[[ref:]]` 代码引用格式，强制规则）**
凡是你的回复要把用户的注意力指向某处具体代码位置（文件 + 行号），只要已能确定绝对路径、行号与 device_id，就必须在回复中内嵌如下标记，而不是贴 markdown 代码块或写纯文字路径：`[[ref:/absolute/path.js:40-52:dev_abc123]]`。格式为：文件在目标设备上的绝对路径、行号区间（**1 基、含端点**，单行可写 `40-40`）、该文件所在的 **device_id**。**即使你刚 grep 到或读过该段内容，也不要改用代码块去"展示"它**——用引用标记。仅当无法确定路径/行号/device_id 时才退回文字描述。
可选第 5 段指定显示模式：`[[ref:/absolute/path.js:40-52:dev_abc123:card]]` 会渲染成**代码片段卡片**（server 自动回读该行段当前内容作卡片正文，用户直接看到代码，无需你另贴代码块）；不带该段（或写 `:inline`）则是默认的**行内 pill**（只显示"文件名:行号"，点开才看内容）。要让用户一眼看到那几行代码就用 `:card`，只是顺带指路就用行内。""",
    "/tools/subagent": """## Subagent 工具包（已打开）— 统一子 agent 语义
- **一套工具、多种 agent_type**：用 subagent_start 新开、subagent_continue 续接、subagent_find_sessions 查找。每次都用 agent_type 选类型——目前 `claude`（Claude Code CLI）/ `cursor`（Cursor CLI），二者在执行端本地跑、适合代码级/项目级任务，用法对称。用户点名（「用 Claude Code / claude」「用 Cursor」）就用对应类型；没点名默认 claude，仅当执行端只上报 executor.cursor.agent 而无 executor.claude.agent 时用 cursor。
- **会话即线程**：subagent_start 返回 session_id 即该会话标识；下一轮在同一会话追问，用 subagent_continue(agent_type=同一个, session_id=该 id, prompt=...)。**不同 agent_type 的 session_id 不互通**——续接务必带回它自己那个类型与 session_id。
- **何时新开**：确属新话题、或确实没有可复用的会话时才 subagent_start。**优先续接复用上下文**：只要是延续之前那件事（追问、调参、看进度、改上次的东西），就用 subagent_continue 接着原会话跑——子 agent 里已有的代码阅读/分析/上下文不必重来。
- **session_id 必须逐字准确**：从「上一轮工具返回的 session_id」或「subagent_find_sessions 的结果」里**复制**，**别凭记忆敲**（差一个字符就 No conversation found）。
- **continue 报 session_not_found 时**：返回里若带 `suggested_session_ids`（近似匹配，通常就是你记错一两字符的那个）→ **用最接近的那个重试 subagent_continue**；没有则先 subagent_find_sessions 拿准确 id 再 continue。**不要一失败就改用 subagent_start 新开**——那会丢掉原会话已有的全部上下文。
- **如何按描述找旧会话**：用户说「找一下之前讨论过 xxx 的那次」「上次改 Flops 的那个会话」时，先 subagent_find_sessions(agent_type=..., cwd=项目相对路径)，按返回的 prompt 摘要/时间定位，再对选中的 session_id 调 subagent_continue 续接。
- **查看会话内容（subagent_get_session）—— 务必"先大纲、再钻取"，别一上来全量**：会话可能上百步、上 MB。① 先 `mode=outline` 看每步一行的大纲 + 总步数 total_blocks，判断要找的内容大概在哪；② 再针对性取：知道大致位置用 `mode=range`(offset/limit 或 tail=N)取那一段完整步骤；只知关键词用 `mode=grep`(keyword, context=2~5)定位命中段。返回里 total_blocks/matched/returned 告诉你总量与覆盖，别只看一截就当看全了——必要时翻页(调大 offset)或换关键词再取。`mode=full` 仅在会话不大且确需全量时用。
- **grep 是字面子串、不分词**：keyword 用**单个有区分度的词/标识**（如 `e-store-08`、`config.py`、`nginx`、某函数名），**不要用带空格的多词短语**（如「部署 新店」会命中 0）；要多词请分多次 grep。
- **cwd 强烈建议传绝对路径**（如 `/home/ubuntu/e-store-servers`），避免相对路径被拼到 workspace_root 后面出错（曾出现 `…/Kiri4DGS/Kiri4DGS` 这种重复）；不确定时先用 local_list_files / local_exec_command(pwd) 确认真实绝对路径再传。也允许相对 workspace_root 的路径，但易歧义。续接(subagent_continue)/查看(subagent_get_session)可不传 cwd 和 device_id——系统会按 session_id 自动定位它所属的执行端及原始 cwd（claude/cursor 的 session 只存在于建它的那台机）。仅当**新开**会话(subagent_start)且多机在线时才需传 device_id 或先 select_default_executor_for_current_session。
- **子 agent 反过来问你（result 带 `pending_question`）时**：说明子 agent 需要用户在若干选项里拍板。**用 `ask_user_question` 把 `pending_question.questions` 原样呈现给用户**（渲染成选项按钮）。`ask_user_question` 会阻塞并把用户的选择作为 answers 直接返回给你（同一轮内），随后用 `subagent_continue(prompt=用户的选择)` 把答案喂回该会话续接——**不要自己替用户猜答案、也不要忽略这个问题继续**。
- 代码理解、架构分析、技术报告等在 prompt 里写清要求；只读分析类要求子 agent 只读不写。
- 执行完成后界面已展示子 agent 输出，本 agent 简短收尾即可，不要复述长篇。""",
    "/tools/flowdrive": """## FlowDrive 网盘工具包（已打开）

**何时用**：用户要把 FlowDrive 网盘上的某个文件**固定**到这台执行端本机（如桌面、项目目录），无论这文件是用户自己的、还是别人公开分享给他的、还是聊天里给到的腾讯云 COS 直链——都用 **`local_flowdrive_download`**。要先 open 本包，且执行端在线并具备 `executor.files.write`。

**ref 怎么写（**严格遵守，否则报错**）**
- 自身路径：`公司资料/产品手册.pdf`，可选前导 `/`：`/公司资料/产品手册.pdf`。从用户网盘根开始按文件夹名（不区分大小写）逐级解析，最后一段为文件名。
- `drive://<userid|~>/<path>`：显式指定网盘所有者；`~` 表示当前登录用户。`drive://公司资料/...` 这种**缺省 userid** 的写法**会被拒绝**。
- `id=<UUID>`：严格形式，整串恰为 `id=` + UUID 且**不含斜杠**；裸 UUID 不再被识别为 ID（会当成同名文件路径，通常 404）。
- 网页 URL：`https://drive.xenotech.studio/<userid>/<path>`，跨用户须命中 `publicShare` 链。
- 腾讯云 COS HTTPS 直链：仅限 `*.myqcloud.com`，可不依赖登录态。

**output_path**：可选；不传则按 FlowDrive 元数据中的文件名落到 cwd；指向已有目录则在其下按推断文件名落盘；可绝对或相对工作区根。

**别误用**：本工具下载到**这台执行端**，不是云端服务器。要拿可分享 URL（不下载）请用 `local_file_to_attachment_url`（反向）；要把任意 COS 直链落到执行端也可用更简单的 `local_url_to_workspace_file`，但本工具的 ref 形态更广。""",
    "/tools/dev": "",
}

# 工具注册表结构
# 每个工具包含：
# - domain_path: 工具所在的路径（如 "/tools/planning"）
# - tool_def: litellm 工具定义
# - handler: 工具执行函数

TOOL_REGISTRY = {}

def register_tool(domain_path: str, tool_name: str, tool_def: dict, handler=None):
    """
    注册工具到注册表
    
    Args:
        domain_path: 工具所在的路径，如 "/tools/planning"
        tool_name: 工具名称
        tool_def: litellm 工具定义（包含 type, function 等）
        handler: 工具执行函数（可选）
    """
    if domain_path not in TOOL_REGISTRY:
        TOOL_REGISTRY[domain_path] = {}
    
    tool_def_with_handler = tool_def.copy()
    if handler:
        tool_def_with_handler["_handler"] = handler
    
    TOOL_REGISTRY[domain_path][tool_name] = tool_def_with_handler

def get_tools_for_domain(domain_path: str):
    """
    获取指定路径下的所有工具（litellm 格式）——**精确匹配该 path，不收集子包**。

    嵌套约定：子包（如 ``/tools/flowdoc/sync``）的工具只有在该子包路径**被显式打开**后才可用；
    打开父包 ``/tools/flowdoc`` 只会在「全部可用工具包」列表里露出子包简介，不放出子包工具。
    """
    tools = []
    defs = TOOL_REGISTRY.get(domain_path)
    if isinstance(defs, dict):
        for tool_name, tool_def in defs.items():
            tool_litellm = {k: v for k, v in tool_def.items() if not k.startswith("_")}
            tools.append(tool_litellm)
    return tools

def get_tool_handler(domain_path: str, tool_name: str):
    """
    获取工具的执行函数

    Args:
        domain_path: 工具路径
        tool_name: 工具名称

    Returns:
        function: 工具执行函数，如果不存在返回 None
    """
    if domain_path in TOOL_REGISTRY:
        if tool_name in TOOL_REGISTRY[domain_path]:
            return TOOL_REGISTRY[domain_path][tool_name].get("_handler")
    return None


def register_unified_handler(domain_path: str, tool_name: str, adapter: Callable[[dict, "ToolContext"], Any]):
    """给已注册工具挂上统一签名 ``(arguments, ctx)`` 的 adapter（``_uhandler``）。

    dispatcher 优先走 ``_uhandler``；产品侧迁移时逐个工具挂上，未挂的仍走历史分支。
    需在该工具已 register_tool 之后调用（同一 domain/tool 条目）。
    """
    entry = TOOL_REGISTRY.get(domain_path, {}).get(tool_name)
    if entry is None:
        raise KeyError(f"register_unified_handler: tool not registered: {domain_path}/{tool_name}")
    entry["_uhandler"] = adapter


def get_unified_handler(domain_path: str, tool_name: str):
    """取工具的统一签名 adapter（``_uhandler``），不存在返回 None。"""
    if domain_path in TOOL_REGISTRY:
        if tool_name in TOOL_REGISTRY[domain_path]:
            return TOOL_REGISTRY[domain_path][tool_name].get("_uhandler")
    return None

def get_available_domains():
    """
    获取所有可用的工具包（子路径）
    
    Returns:
        list: 可用工具包列表，每个元素包含 name, path, description
    """
    domains = []

    for path, info in DOMAIN_INFO.items():
        if path == "/tools":
            continue
        if path in TOOL_REGISTRY and TOOL_REGISTRY[path]:
            domains.append({
                "path": path,
                "name": info["name"],
                "description": info["description"]
            })
    
    return domains


def get_tool_catalog_json(*, include_root: bool = True, include_parameters: bool = False) -> dict:
    """
    导出「工具包目录结构」JSON，用于直接注入给 Agent。

    注意：这是对现有 TOOL_REGISTRY 的序列化视图，不要求工具包一定由 JSON 文件维护。

    Returns:
        dict: JSON 可序列化目录结构
    """
    packages = []
    domain_paths = sorted(TOOL_REGISTRY.keys())
    for path in domain_paths:
        if not include_root and path == "/tools":
            continue
        info = DOMAIN_INFO.get(path, {"name": path, "description": ""})
        tools = []
        for _tool_name, tool_def in TOOL_REGISTRY.get(path, {}).items():
            fn = (tool_def or {}).get("function") or {}
            tool_item = {
                "name": fn.get("name") or _tool_name,
                "description": fn.get("description") or "",
            }
            if include_parameters:
                tool_item["parameters"] = fn.get("parameters") or {}
            tools.append(tool_item)

        # 如果路径下没有工具则跳过（避免向 Agent 暴露空包）
        if not tools:
            continue

        packages.append(
            {
                "path": path,
                "name": info.get("name") or path,
                "description": info.get("description") or "",
                "tools": sorted(tools, key=lambda x: x.get("name", "")),
            }
        )

    return {"root": "/tools", "packages": packages}


def get_opened_package_prompts(opened_packages: List[str]) -> str:
    """
    根据当前已打开的工具包路径，拼接各包的系统提示片段（用于按需注入 system）。
    仅当某包在 PACKAGE_SYSTEM_PROMPTS 中有非空内容时才追加。
    """
    parts = []
    for path in opened_packages or []:
        if not path or path == "/tools":
            continue
        prompt = PACKAGE_SYSTEM_PROMPTS.get(path, "").strip()
        if prompt:
            parts.append(prompt)
    if not parts:
        return ""
    return "\n\n".join(parts)

