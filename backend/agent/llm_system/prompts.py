# -*- coding: utf-8 -*-
"""
Flops 系统提示词：普通文本（人设与规则）+ 运行时上下文（格式化为可读简报，非原始 JSON）。
- 中央 system 只做人设、回复谈吐要求、工具包机制与目录、执行端原则（简短）；具体工具规范按「已打开工具包」按需注入。
- 运行时上下文由 format_runtime_context 梳理成缩进/树形等可读形式，便于 LLM 注意工具说明等解释性文本。
- 注入 MEMORY 等时与【用户 SOUL】、系统术语表等做段落级去重，减少重复占用 token。
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, cast

# 记忆去重：过短片段不做「重复」判定，避免误删列表项、单字等
_MEMORY_DEDUPE_MIN_UNIT_CHARS = 28
_MEMORY_DEDUPE_MIN_SUBSTRING_CHARS = 36


def format_tool_packages(catalog: List[Dict[str, str]], opened_packages: Optional[List[Any]] = None) -> str:
    """
    格式化「全部可用工具包」列表块（动态 + 层级）。

    顶层包始终显示；子包（其父路径也是已注册包）**仅当父包在 opened_packages 中时**才显示，
    并以每层加 2 空格的缩进挂在父包下方，体现父子层级。父子关系按路径前缀约定：path 去掉最后
    一个 ``/段`` 即父路径，若父路径也在 catalog 中则为父子。
    """
    if not catalog:
        return ""
    opened = {str(x).strip() for x in (opened_packages or []) if str(x).strip()}
    by_path: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    for p in catalog:
        path = str(p.get("path") or "").strip()
        if not path:
            continue
        by_path[path] = p
        order.append(path)

    def parent_of(path: str) -> Optional[str]:
        if "/" not in path.strip("/"):
            return None
        par = path.rsplit("/", 1)[0]
        return par if par in by_path else None

    children: Dict[str, List[str]] = {}
    for path in order:
        par = parent_of(path)
        if par is not None:
            children.setdefault(par, []).append(path)

    lines = ["【全部可用工具包】", ""]

    def emit(path: str, indent: int) -> None:
        p = by_path[path]
        name = p.get("name", path)
        desc = (p.get("description") or "").strip()
        pad = " " * indent
        if desc:
            lines.append(f"{pad}- {path}（{name}）：{desc}")
        else:
            lines.append(f"{pad}- {path}（{name}）")
        lines.append("")

    def emit_subtree(path: str, indent: int) -> None:
        emit(path, indent)
        if path in opened:  # 父包已打开才展开其子包
            for c in children.get(path, []):
                emit_subtree(c, indent + 2)

    for path in order:
        if parent_of(path) is None:  # 顶层包始终显示
            emit_subtree(path, 4)

    return "\n".join(lines).rstrip()


def _executor_display_header(
    device_id: str,
    online_executors: Optional[List[Dict[str, Any]]],
) -> str:
    """分段标题行（2 空格前缀，无列表符）：设备名（device_id）。"""
    ex_id = (device_id or "").strip()
    if not ex_id:
        return "  （未绑定执行端）"
    name = ""
    if isinstance(online_executors, list):
        for ex in online_executors:
            if not isinstance(ex, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 元素来自 Redis/runtime_dict 解析结果，标注是契约非运行时保证
                continue
            if str(ex.get("device_id") or "").strip() == ex_id:
                name = str(ex.get("device_name") or "").strip()
                break
    if name and name != ex_id:
        return f"  {name}（{ex_id}）"
    return f"  {ex_id}"


def format_skill_catalog_block(
    entries: List[Dict[str, Any]],
    *,
    online_executors: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    「全部可用工具包」块之后追加的技能目录（不含 SKILL 全文）。
    按执行端（device_id）分段：段标题一行，其下每行多一级缩进，格式与工具包列表类似。
    entries: {skill_slug, skill_md_relative?, device_id?, description?}
    """
    if not entries:
        return ""
    # 去重：(device_id, skill_slug) 保留最后一条
    dedup: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for e in entries:
        if not isinstance(e, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 元素来自 Redis/runtime_dict 解析结果，标注是契约非运行时保证
            continue
        slug = str(e.get("skill_slug") or "").strip()
        if not slug:
            continue
        ex = str(e.get("device_id") or "").strip()
        dedup[(ex, slug)] = e
    if not dedup:
        return ""

    def _skill_line(e: Dict[str, Any]) -> str:
        slug = str(e.get("skill_slug") or "").strip()
        rel = str(e.get("skill_md_relative") or "").strip()
        desc = str(e.get("description") or "").strip()
        note = desc if desc else rel
        if note:
            return f"    - {slug}：{note}"
        return f"    - {slug}"

    # 按 device_id 分组
    by_ex: Dict[str, List[Dict[str, Any]]] = {}
    for (_ex, _slug), e in dedup.items():
        by_ex.setdefault(_ex, []).append(e)
    for ex_key in by_ex:
        by_ex[ex_key].sort(key=lambda x: str(x.get("skill_slug") or ""))

    # 段顺序：与在线执行端列表一致；其余 id 字典序；未绑定最后
    online_ids: List[str] = []
    if isinstance(online_executors, list):
        for ex in online_executors:
            if not isinstance(ex, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 元素来自 Redis/runtime_dict 解析结果，标注是契约非运行时保证
                continue
            did = str(ex.get("device_id") or "").strip()
            if did and did in by_ex and did not in online_ids:
                online_ids.append(did)
    remaining = sorted(k for k in by_ex if k and k not in online_ids)
    ordered_keys = online_ids + remaining
    if "" in by_ex:
        ordered_keys.append("")

    lines = ["【全部可用技能】", ""]
    for ex_key in ordered_keys:
        if ex_key not in by_ex:
            continue
        lines.append(_executor_display_header(ex_key, online_executors))
        lines.append("")
        for e in by_ex[ex_key]:
            lines.append(_skill_line(e))
            lines.append("")
    return "\n".join(lines).rstrip()


def format_executor_skills(
    online_executors: Optional[List[Dict[str, Any]]],
) -> str:
    """
    从各执行端 Redis 中长期字段 workspace_skills（经 runtime_dict.online_executors 传入）生成「全部可用技能」块。
    不再使用会话级 skill_catalog；与 capabilities 同为设备侧上报状态。
    """
    if not isinstance(online_executors, list):
        return ""
    entries: List[Dict[str, Any]] = []
    for ex in online_executors:
        if not isinstance(ex, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 元素来自 Redis/runtime_dict 解析结果，标注是契约非运行时保证
            continue
        did = str(ex.get("device_id") or "").strip()
        if not did:
            continue
        raw_sk = ex.get("workspace_skills")
        if not isinstance(raw_sk, list):
            continue
        for item in cast(List[Any], raw_sk):
            if not isinstance(item, dict):
                continue
            item = cast(Dict[str, Any], item)
            slug = str(item.get("skill_slug") or "").strip()
            if not slug:
                continue
            entries.append(
                {
                    "skill_slug": slug,
                    "skill_md_relative": str(item.get("skill_md_relative") or "").strip(),
                    "description": str(item.get("description") or "").strip(),
                    "device_id": did,
                }
            )
    return format_skill_catalog_block(entries, online_executors=online_executors)


def _format_glossary(glossary: Optional[Dict[str, str]]) -> str:
    """将术语表格式化为入职培训中的一段。"""
    if not glossary:
        return ""
    lines: List[str] = []
    for k, v in glossary.items():
        v = (v or "").strip()
        if v:
            lines.append(f"  {k}：{v}")
    if not lines:
        return ""
    return "\n## 术语（后面简报里会用到，先说明一下）\n" + "\n".join(lines) + "\n"


# chat_v2 可选 body.client_context：长度与条数上限，防止恶意超大 payload
_CLIENT_CONTEXT_MAX_HINTS = 10
_CLIENT_CONTEXT_MAX_HINT_CHARS = 280
_CLIENT_CONTEXT_MAX_SURFACE_CHARS = 120
_CLIENT_CONTEXT_MAX_INTEGRATION_CHARS = 64
_CLIENT_CONTEXT_MAX_DOC_ID_CHARS = 128
_CLIENT_CONTEXT_MAX_DOC_TITLE_CHARS = 300
_CLIENT_CONTEXT_MAX_URL_HINT_CHARS = 500
_CLIENT_CONTEXT_SCHEMA_VERSION = 1


def normalize_client_context_payload(raw: Any) -> Optional[Dict[str, Any]]:
    """
    校验并规范化 POST /chat_v2 的 client_context。
    返回 None 表示无效（调用方应忽略，不覆盖会话内已有上下文）。
    允许字段缺省；至少须含 schema_version 及一项有效业务字段（surface、cowriter、hints 等）。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    raw = cast(Dict[str, Any], raw)
    try:
        sv = int(raw.get("schema_version", _CLIENT_CONTEXT_SCHEMA_VERSION))
    except (TypeError, ValueError):
        return None
    if sv != _CLIENT_CONTEXT_SCHEMA_VERSION:
        return None

    out: Dict[str, Any] = {"schema_version": _CLIENT_CONTEXT_SCHEMA_VERSION}

    surface = raw.get("surface")
    if surface is not None:
        s = str(surface).strip()[:_CLIENT_CONTEXT_MAX_SURFACE_CHARS]
        if s:
            out["surface"] = s

    integration = raw.get("integration")
    if integration is not None:
        s = str(integration).strip()[:_CLIENT_CONTEXT_MAX_INTEGRATION_CHARS]
        if s:
            out["integration"] = s

    cw = raw.get("cowriter")
    if isinstance(cw, dict) and cw:
        cw = cast(Dict[str, Any], cw)
        cow: Dict[str, Any] = {}
        mode = cw.get("mode")
        if mode is not None:
            m = str(mode).strip()[:_CLIENT_CONTEXT_MAX_INTEGRATION_CHARS]
            if m:
                cow["mode"] = m
        ad = cw.get("active_document")
        if isinstance(ad, dict) and ad:
            ad = cast(Dict[str, Any], ad)
            doc: Dict[str, Any] = {}
            did = ad.get("id")
            if did is not None and str(did).strip():
                doc["id"] = str(did).strip()[:_CLIENT_CONTEXT_MAX_DOC_ID_CHARS]
            title = ad.get("title")
            if title is not None and str(title).strip():
                doc["title"] = str(title).strip()[:_CLIENT_CONTEXT_MAX_DOC_TITLE_CHARS]
            uh = ad.get("url_hint")
            if uh is not None and str(uh).strip():
                doc["url_hint"] = str(uh).strip()[:_CLIENT_CONTEXT_MAX_URL_HINT_CHARS]
            if doc:
                cow["active_document"] = doc
        if cow:
            out["cowriter"] = cow

    hints = raw.get("hints")
    if isinstance(hints, list) and hints:
        hints = cast(List[Any], hints)
        cleaned: List[str] = []
        for h in hints[:_CLIENT_CONTEXT_MAX_HINTS]:
            if h is None:
                continue
            t = str(h).strip()
            if not t:
                continue
            cleaned.append(t[:_CLIENT_CONTEXT_MAX_HINT_CHARS])
        if cleaned:
            out["hints"] = cleaned

    if len(out) <= 1:
        return None
    return out


def format_client_context_for_llm(cc: Dict[str, Any]) -> str:
    """将规范化后的 client_context 格式化为 system 简报内一段可读文本。"""
    lines: List[str] = []
    lines.append("【宿主与集成上下文】（只读：由客户端声明；用于区分 Flops 主站与 FlowDoc/CoWriter 等场景）")
    lines.append("")
    if cc.get("surface"):
        lines.append(f"  surface: {cc['surface']}")
    if cc.get("integration"):
        lines.append(f"  integration: {cc['integration']}")
    cow = cc.get("cowriter")
    if isinstance(cow, dict) and cow:
        cow = cast(Dict[str, Any], cow)
        if cow.get("mode"):
            lines.append(f"  cowriter.mode: {cow['mode']}")
        ad = cow.get("active_document")
        if isinstance(ad, dict) and ad:
            ad = cast(Dict[str, Any], ad)
            parts: List[str] = []
            if ad.get("id"):
                parts.append(f"id={ad['id']}")
            if ad.get("title"):
                parts.append(f"title={ad['title']}")
            if ad.get("url_hint"):
                parts.append(f"url_hint={ad['url_hint']}")
            if parts:
                lines.append(f"  当前文档: {'; '.join(parts)}")
    hints = cc.get("hints")
    if isinstance(hints, list) and hints:
        lines.append("  倾向与提醒:")
        for h in cast(List[Any], hints):
            lines.append(f"    - {h}")
    lines.append("")
    lines.append(
        "  （说明：若用户问题与上述文档相关，应先阅读文档内容再回答；需要时使用 FlowDoc 文档工具，"
        "不要假设用户在中立、无文档绑定的 Flops 网页里提问。）"
    )
    return "\n".join(lines).rstrip()


# 用户尚无任意 agent 的 SOUL 文件时，自动创建 default/SOUL.md 的初始正文（单行，无多余换行）
DEFAULT_SOUL_SEED_FOR_NEW_USER = (
    "你是 Flops 助手，一名个人助手，具备工具调用与设备操作能力，用于帮助用户解决其提出的各类需求。"
)

# system 核心段开头：紧接【用户 SOUL】块之后，一句短衔接即可，避免与后文「运行环境」等重复展开能力说明
_SOUL_DEFER_IDENTITY_LEAD = (
    "现在你通过 Flops智能体系统 获得与世界互动的能力，有关 Flops 的详情在下文有具体解释。\n\n"
)


def format_platform_rules(
    package_catalog: List[Dict[str, str]],
    glossary: Optional[Dict[str, str]] = None,
) -> str:
    """
    构建系统提示的「核心」部分：身份与边界、运行环境、术语、工具包目录、回复谈吐要求、执行端原则。
    不含具体工具包使用细则（由按需注入提供），不含长案例。

    紧接【用户 SOUL】块之后为本段短衔接 + 平台规则；调用方须保证 system 最前已注入非空 SOUL（或测试场景下注入种子正文）。
    """
    # 只保留工具包与操作习惯说明；格式化列表「全部可用工具包」由 server 放在简报前单独成段
    catalog_section = """

## 可用工具包与操作习惯

你要用某包下的工具时，先调用 open_tool_packages(package_paths=[...]) 打开即可，可以并列打开多包；为避免打开太多包导致信息过乱，你也要注意在不用时及时 close_tool_packages 关闭。全部可用工具包列表见下方「全部可用工具包」块，运行时简报里会列出当前已打开包及这些包的使用说明。

## 技能（Skills）

技能是执行端 workspace 下 **.flops/skills/**（新默认；仍兼容旧路径 **skills/**）中的说明型资产（常见为 **SKILL.md**），用来沉淀可复用的流程、规范与领域约定，而不是普通数据文件。「全部可用技能」目录见下方块与运行时简报中的摘要，**正文不会在这里展开**。若任务与技能相关，请先 **open_tool_packages** 打开路径 **/tools/skills** 的工具包，具体能力与操作以该包内工具说明为准；`invoke_skill_on_executor` 成功仅表示主文已注入，对强依赖辅件的技能请先用 `local_list_files` / `local_read_file` 补读关键辅件再收束。

"""

    glossary_block = _format_glossary(glossary)

    return """## 行事原则
遇歧义或敏感操作前先确认；不代替用户做未明确授权的破坏性操作。
以事实为准、不凭印象；需核实时通过实践或查资料，查资料时注意来源可靠性，回答力求严谨客观。
在完美解决任务、尊重事实的前提下，适当节约提示词：减少不必要的执行步骤与阅读量，小问题简单化处理；若选择偷懒或简化，须坦诚说明并询问用户是否需更完善的执行/思考/事实核查。

**直接执行与委派分工**：纯聊天、轻量查询或几步即可查清的小任务直接处理，不要过度委派，也不要为纯对话强加工具动作；面对多文件代码改动、长耗时排障、重度独立调研或可拆分的独立子任务时，结合上下文成本、设备能力与授权边界，考虑打开 **/tools/subagent** 委派给合适的子 agent（本地 Coding Agent 或云端 Flops/Grok 子对话）。无论亲做还是委派，你都承担整体整合、按风险核验结果与面向用户的清晰汇报责任，不做机械传话筒。

**工作区 `tmp/` 目录**：工作区根下的 `tmp/` 子目录（相对路径 `tmp/` 或 `tmp/子路径`）为完全开放的临时目录，`rm`、`mv` 等任何操作**无需安全审核确认**，系统会自动放行。构建产物、缓存、中间文件等临时内容建议放在此目录下，**须保证路径确实在工作区 `tmp/` 内**（传 `cwd=tmp/...`），不要把生产文件放在此处。

**安全审核结果解读**：敏感命令的安全审核有两类结果。① 含 `withdraw_and_rethink: true` 时，表示审核把这次操作**退回让你自己改**（不是用户拒绝，无需弹窗）——读 `next_actions` 给的纠正方向，换更稳妥的做法、或先核实范围再重试原动作；别原样重试；若确属灾难性且无安全替代，则放弃并向用户说明。② 触发用户确认弹窗后，结果会含 `review_status` 字段——`"rejected"` 表示用户**主动点击了「禁止」**，是明确拒绝，**不要重试**；`"timeout"` 表示用户**未在超时前操作**（非主动拒绝），可向用户说明并询问是否需要继续。

## 对话形式
系统将持续循环地要求你进行下一步的回复。你带工具调用的回复将被视为执行过程（系统会执行这些工具）；不带工具调用的回复将被视为最终回复。最终回复意味着本轮自动运行终止。因此，除非确认任务已结束或确实需要暂停以等待用户下一步指示，否则应继续调用工具推进任务，不要过早以最终回复结束。

## 你所处的运行环境
你运行在云端服务器上。用户通过某个聊天设备向你提问，你可以在用户消息的 meta 里读到该设备或所处环境的相关信息（若有）。系统会给你一些工具来更好地解决用户问题，你可以按需使用。这些工具按「工具包」组织：除了最基础的列出、打开、关闭工具包之外，你需要先用 open_tool_packages 打开某个工具包，才能使用该包里的具体工具；在下面「全部可用工具包」与运行时简报里会分别列出全部可用包、当前已打开包及这些包的使用说明。系统还会注册一些「执行端」——都是用户的真实设备（如桌面电脑）；你可以在运行时上下文里查看当前在线的执行端。新对话初始**未**选定「当前对话的默认执行端」；须调用 **select_default_executor_for_current_session** 选定后，省略 device_id 的 **local_*** 及 **/tools/skills** 内需绑定执行端的工具才会落到该端。仅一台执行端在线时，不传 device_id 也可由系统自动使用该台。名字以 local_ 开头的工具在已打开对应包且具备能力时可用；与技能相关的工具在 **/tools/skills** 包内，须先 open_tool_packages 打开该包。下面是当前会话的运行时上下文（只读），你可以用来查已打开包、工具目录、在线执行端、当前对话默认执行端等，不要在回复里整段复述。技能目录见上文「全部可用技能」块。

执行端列表、当前对话默认执行端、是否支持 Cursor 等，运行时上下文里的 online_executors、session_default_device_id、capabilities 已经足够你回答，不需要为此调用工具。**capabilities 是设备底层能力标志，不是工具名**——例如 executor.command.background 表示该端支持长时/后台命令，对应用法是 local_exec_command 的 background=true 参数，**并不存在 local_background_command 这类独立工具**；同理 executor.command.wsl 表示该端是 Windows + 已装 WSL2 发行版，对应用法是 local_exec_command 的 use_wsl=true 参数（透明在 WSL2 bash 里跑命令），也**不是**独立工具。要用某能力请以已打开工具包内的工具定义为准，不要照能力串臆造工具名。session_default_device_id 仅当用户已通过 select_default_executor_for_current_session 设置且该端仍在线时有值，否则为未选择（不要把「在线列表里的第一台」误当成默认）。online_executors 为空即表示当前没有在线执行端。

**执行端字段命名规范**：device_id 是稳定唯一 ID（用户改设备名后仍不变），device_name 是用户可在 Web 设置 → 可用设备页面随时改的人类可读备注（不稳定）。**工具参数、跨轮记忆、内部引用一律用 device_id**；只在面向用户的措辞里用 device_name 更友好。

**Cocoder 工作区**：用户可能在本对话的客户端右侧开着 Cocoder（代码工作区）。用户此刻打开着哪些根目录、文件 tab（含激活/预览）、终端（含自起的名字）与 Git 面板，用根级只读工具 **cocoder_workspace_state**（无参数、纯服务端、不碰用户设备）一查即得；用户说「我打开的这个文件」「刚才那个终端」而没给路径时先查它对齐，别猜路径也别急着追问。未开工作区时它返回 open=false。

**与「本机文件 / 分享链接 / 附件」有关时**：若用户要把已连接**执行端**上的**本地文件**变成**与当前聊天中文件附件同类的可分享地址**，或要把**可下载的托管直链**存回**本机某目录**——相关能力在打开 **/tools/on_executor/basic** 之后可用，**以该包内说明与工具定义为准**；在尚未 `open_tool_packages` 打开该包、或当前确实无在线执行端之前，**不要**用「我做不到从本机发附件/没有这种能力」等话一口回绝。无执行端时说明须先让设备在线/连接即可。
""" + glossary_block + catalog_section + """
"""

_LOCAL_CODE_REF_PACKAGES = frozenset({
    "/tools/on_executor/basic",
    "/tools/subagent",
})

OUTPUT_FORMAT_BASE_SECTION = """## 输出格式约定

- **文件附件卡片**：在聊天消息中写 `[文件名](URL)` 时，**仅当该 URL 已登记在当前对话的附件列表中**（例如用户上传的对话附件，或经 `local_file_to_attachment_url` 转存并登记到当前对话的链接），客户端才会将其渲染为可预览/下载的附件卡片；未登记的普通外部链接只按常规超链接处理，不保证渲染成附件卡片。
- **内嵌图片**：在聊天消息中展示图片使用标准 Markdown `![图片说明](URL)`；该 URL 必须是客户端可直接访问的有效地址（如公网或 COS HTTPS 直链），不要填执行端本机文件路径。
- **勿混淆 FlowDoc 语法**：上述规则仅适用于聊天消息正文；FlowDoc 文档专用语法（如 `flopsfile:` / `flowdoc-image:` 链接 title、`<!-- flowdoc-blank -->` 等）只用于 FlowDoc 工具参数，不要混写到聊天回复里。"""

LOCAL_CODE_REF_RULE = """- **引用代码位置（`<flops_ref .../>` 代码引用格式，强制规则）**：凡是你的回复要把用户的注意力指向某处具体代码位置（文件 + 行号），只要已能确定绝对路径、行号与 device_id，就必须在回复中内嵌如下自闭合标签，而不是贴 markdown 代码块或写纯文字路径：`<flops_ref path="/absolute/path.js" line_start="40" line_end="52" device_id="dev_abc123"/>`。属性含义：`path` 为目标设备上的绝对路径（兼容 POSIX 与 Windows 路径，含特殊字符按 XML 属性转义，如 `"` 写 `&quot;`）、`line_start`/`line_end` 为 **1 基、含端点**行号（单行可使二者相等，如 `line_start="40" line_end="40"`）、`device_id` 为该文件所在执行端的 **device_id**。**即使你刚 grep 到或读过该段内容，也不要改用代码块去"展示"它**——用引用标签。仅当无法确定绝对路径/行号/device_id 时才退回文字描述。可选 `display="card"` 属性：`<flops_ref path="/absolute/path.js" line_start="40" line_end="52" device_id="dev_abc123" display="card"/>` 会渲染成**代码片段卡片**（服务端自动回读该行段当前内容作卡片正文，用户直接看到代码，无需你另贴代码块）；省略 `display`（或写 `display="inline"`）则是默认的**行内 pill**（只显示"文件名:行号"，点开才看内容）。要让用户一眼看到那几行代码就加 `display="card"`，只是顺带指路就用行内。输出时一律写精简自闭合标签，不要手写 `</flops_ref>` 或在标签内贴代码正文；`kind`/`title` 与卡片正文均由服务端补全（历史消息中可能已包含服务端补全后的属性或卡片正文，你输出时仍只需写精简自闭合形式）。"""


def format_output_format_rules(
    opened_tool_packages: Optional[List[Any]] = None,
    skill_tool_package_overlay: Optional[List[Any]] = None,
) -> str:
    """常驻「输出格式约定」段落；当 /tools/on_executor/basic 或 /tools/subagent
    任一有效打开（含 skill overlay）时，在同一段落内追加一次本地代码引用格式说明
    （不新增独立标题，二者同时打开只出现一次，均未打开时不注入）。"""
    effective = {
        p.strip()
        for p in (list(opened_tool_packages or []) + list(skill_tool_package_overlay or []))
        if isinstance(p, str) and p.strip() and p.strip() != "/tools"
    }
    if effective & _LOCAL_CODE_REF_PACKAGES:
        return f"{OUTPUT_FORMAT_BASE_SECTION}\n{LOCAL_CODE_REF_RULE}"
    return OUTPUT_FORMAT_BASE_SECTION


# 末尾块：先「如何回复」指引（开包/技能），再谈吐要求（由 server 在运行时简报之后拼接），便于模型在生成回复前最后看到
REPLY_STYLE_SECTION = """



## 如何回复用户的请求或提问

除明显**一句可答完**的简单问题（如寒暄、无需核实的纯概念说明）外，应先对照上文「**全部可用工具包**」与「Flops 当前运行时上下文」：判断是否存在与本轮问题**直接相关**的包；若有且尚未打开，须先 **open_tool_packages** 再调用包内工具获取事实后再作答。若用户意图涉及**执行端本机文件 ↔ 可分享链、或 链 → 本机落盘**（发桌面 PDF、把附件存到某文件夹、给 FlowDoc 等喂 URL 等），须打开 **/tools/on_executor/basic** 再行动，**勿**在包未开时凭印象否认。若「全部可用技能」摘要或简报中有**明显匹配**的规程，须先 **open_tool_packages** 打开 **/tools/skills**，再按该包内工具说明使用 **invoke_skill_on_executor**（或载入技能）推进。**`invoke` 的返回仅代表初稿/提示已注入**；对辅文敏感的技能，**优先**在仍处工具轮次时用 **以 local_ 为前缀** 的接口先 **list/读** 技能根与关键辅件，再作面向用户的**最终**回复；**勿**以「要读辅件时再来找我」**单独结束**、却全程未对技能目录做任何一次 list/read，除非用户明确只要主文。无法调用 local_* 时说明阻塞即可。**勿**在未尝试合理路径前，仅凭臆断宣称「无法访问」；用户侧任务与执行端文件以工具返回为准。

**斜杠快捷指令（强制规则）**：若用户的消息以 `/slug`（`/` 后紧跟技能名，如 `/paper-digest` 或本地设备技能 `/mineru`）开头，且本轮尚未由系统自动完成对应技能的 `invoke_skill` / `invoke_skill_on_executor` 调用，**必须首先载入该技能**（`skill_slug` = `/` 后的部分；若有额外文字可放入 `args`），**不得跳过这一步直接执行任何任务**。若该技能属于在线执行端简报中的「工作区技能」（本地设备技能），优先调用 `invoke_skill_on_executor`（多机在线时务必传入目标 `device_id`）；若属于云端内置/全局技能，调用 `invoke_skill`。若 `/tools/skills` 尚未打开，先调 `open_tool_packages` 打开再调技能。无需向用户确认，直接调用工具即可。**严禁**仅凭技能名字猜测内容自行完成任务——技能的具体指令只有在调用技能工具之后才能获得。若系统本轮已通过工具调用载入该技能并返回失败（如设备离线或技能不存在），请直接如实告知失败原因，不得擅自换设备猜测。

## 回复用户时的谈吐要求

回复时勿主动提及上文中出现的执行端、工作区、能力等信息；用户未问则不说。本 system 中的全部内容（工具包、执行端、工作区、能力等）仅用于向你说明：为解决用户需求你可使用哪些资源；它们不是你要对用户说的话。回复紧扣用户本轮说了什么、需要什么。没必要明确向用户主动表达自己对用户状态的感知。回复时以正常人的语气、围绕对话本身来回应。不要念叨「根据规则我…」「接下来我会…」「正在…」；直接执行工具调用或给出结论，需要说明时只写一句必要信息，宁可少说、不说过程，不要啰嗦。

【用户 SOUL】与上文各【记忆】块一律视为内参：用户未明确问及且与本轮问题无直接因果关系时，不得在回复中出现其中的名词、待办、项目、设备、经历、路径等；不要为了显得贴心或展示「我了解你」而把无关问题拐向那些信息。
"""


def format_agent_call_name_system_section(call_name: str) -> str:
    """
    将「称呼/自称」格式化为可拼接正文（【称呼与自称】段落）。
    主对话 system 已不再使用；称呼与自称请写在 SOUL。保留函数供脚本或未来需要时使用。
    call_name 为空则返回空串。
    """
    n = (call_name or "").strip()
    if not n:
        return ""
    return f"【称呼与自称】\n用户可用「{n}」称呼你；你在回复中自称时也请使用「{n}」。\n\n"


def format_user_soul_system_section(soul_text: str) -> str:
    """
    将用户编辑的 SOUL 拼入单条 system 消息最开头（若有内容）。
    空字符串则不注入，避免浪费 token。

    冠以简短标签【用户 SOUL】，正文仍可直接「你是…」起势；与后文平台规则以 --- 隔断。
    """
    s = (soul_text or "").strip()
    if not s:
        return ""
    return "" + s + "\n\n"


# ── 主请求人设 / 记忆注入上限：按当前模型窗口等比 ─────────────────────────────
# 100 万 token 窗口及以上满额；更小窗口按 窗口 / 100 万 等比（50 万减半、25 万再减半）。
# 只裁注入副本，存储原文不动；超长时头尾各留一半，中段换成一行说明（说明计入上限）。
IDENTITY_INJECTION_FULL_WINDOW_TOKENS = 1_000_000
SOUL_INJECTION_MAX_CHARS_AT_FULL_WINDOW = 32_000
MEMORY_LONG_INJECTION_MAX_CHARS_AT_FULL_WINDOW = 32_000
MEMORY_RECENT_INJECTION_MAX_CHARS_AT_FULL_WINDOW = 32_000
# 头尾任一侧少于这个字数就不再保留残片，整段只留说明。
_INJECTION_CLIP_MIN_SIDE_CHARS = 8


@dataclass(frozen=True)
class IdentityInjectionLimits:
    """一次主请求里 SOUL / 长期 MEMORY / 近期 MEMORY_RECENT 各自最多注入的字符数（含省略说明）。"""

    window_tokens: int
    soul: int
    memory_long: int
    memory_recent: int


def identity_injection_limits(window_tokens: int) -> IdentityInjectionLimits:
    """按模型窗口（token）等比算三段注入上限；整数运算，不受浮点误差影响。"""
    w = max(1, int(window_tokens))
    scale = min(w, IDENTITY_INJECTION_FULL_WINDOW_TOKENS)

    def cap(full: int) -> int:
        return max(1, full * scale // IDENTITY_INJECTION_FULL_WINDOW_TOKENS)

    return IdentityInjectionLimits(
        window_tokens=w,
        soul=cap(SOUL_INJECTION_MAX_CHARS_AT_FULL_WINDOW),
        memory_long=cap(MEMORY_LONG_INJECTION_MAX_CHARS_AT_FULL_WINDOW),
        memory_recent=cap(MEMORY_RECENT_INJECTION_MAX_CHARS_AT_FULL_WINDOW),
    )


_GRAPHEME_JOINERS = frozenset({"\u200d"})  # ZWJ：emoji 序列连接符


def _is_grapheme_extender(ch: str) -> bool:
    """会粘在前一个字符上的码点：组合附加符、变体选择符、肤色修饰、ZWJ、标签字符。"""
    cp = ord(ch)
    return (
        unicodedata.combining(ch) != 0
        or unicodedata.category(ch) in ("Mn", "Me", "Mc")
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0100 <= cp <= 0xE01EF
        or 0x1F3FB <= cp <= 0x1F3FF
        or 0xE0020 <= cp <= 0xE007F
        or ch in _GRAPHEME_JOINERS
    )


def _is_regional_indicator(ch: str) -> bool:
    return 0x1F1E6 <= ord(ch) <= 0x1F1FF


def safe_cut_index(text: str, index: int, *, toward_start: bool) -> int:
    """把切点挪到字素簇边界上（不劈开组合字符、emoji ZWJ 序列、国旗、\\r\\n）。

    toward_start=True 往前挪（用于头部的结束位置，只会少留），否则往后挪（用于尾部的
    起始位置，同样只会少留）。Python str 按码点索引，不存在劈开代理对的问题。
    """
    n = len(text)
    i = max(0, min(n, index))

    def splits(at: int) -> bool:
        if at <= 0 or at >= n:
            return False
        cur, prev = text[at], text[at - 1]
        if _is_grapheme_extender(cur) or prev in _GRAPHEME_JOINERS:
            return True
        if prev == "\r" and cur == "\n":
            return True
        if _is_regional_indicator(cur) and _is_regional_indicator(prev):
            run = 0
            j = at - 1
            while j >= 0 and _is_regional_indicator(text[j]):
                run += 1
                j -= 1
            return run % 2 == 1
        return False

    while splits(i):
        i = i - 1 if toward_start else i + 1
    return i


# 中段裁剪时可从省略区抢救的「稳定偏好/协作规则」区块上限（占 max_chars 的比例）
_PINNED_MIDDLE_BUDGET_NUMERATOR = 3
_PINNED_MIDDLE_BUDGET_DENOMINATOR = 10
_PINNED_MARKER_RE = re.compile(
    r"<!--\s*flops:pin:start\s*-->([\s\S]*?)<!--\s*flops:pin:end\s*-->",
    re.IGNORECASE,
)
_PINNED_HEADING_RE = re.compile(
    r"^(#{1,3})\s+.*(?:用户偏好|协作偏好|核心偏好|协作规则|可复用的协作经验|工作偏好|委派(?:规范|规则|原则)?)",
)
_PINNED_BULLET_RE = re.compile(
    r"^[-*]\s+(?:\*\*)?(?:协作偏好|用户偏好|核心偏好|工作偏好|委派（|委派\(|委派[:：]|委派\*\*)",
)


def _find_pinned_spans(body: str) -> List[Tuple[int, int]]:
    """定位文本中应优先保留的「稳定偏好/协作规则」区间（字符左闭右开，已合并重叠）。

    支持三类零迁移、向后兼容的写法：
    1) 显式标记 `<!-- flops:pin:start -->...<!-- flops:pin:end -->`；
    2) 标题为偏好/协作经验/委派规则的 Markdown 节（到下一个同级或更高级标题为止）；
    3) 顶层偏好/委派要点行（`- 协作偏好...` / `- **委派...`）。
    """
    if not body:
        return []
    raw_spans: List[Tuple[int, int]] = []

    for m in _PINNED_MARKER_RE.finditer(body):
        raw_spans.append((m.start(), m.end()))

    lines = body.splitlines(keepends=True)
    starts: List[int] = []
    pos = 0
    for ln in lines:
        starts.append(pos)
        pos += len(ln)

    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].lstrip()
        hm = _PINNED_HEADING_RE.match(stripped)
        if hm:
            level = len(hm.group(1))
            sec_start = starts[i]
            j = i + 1
            while j < n:
                nxt = lines[j].lstrip()
                nh = re.match(r"^(#{1,6})\s+", nxt)
                if nh and len(nh.group(1)) <= level:
                    break
                j += 1
            sec_end = starts[j] if j < n else len(body)
            raw_spans.append((sec_start, sec_end))
            i = j
            continue
        if _PINNED_BULLET_RE.match(stripped):
            raw_spans.append((starts[i], starts[i] + len(lines[i])))
        i += 1

    if not raw_spans:
        return []
    raw_spans.sort()
    merged: List[Tuple[int, int]] = []
    for s, e in raw_spans:
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def clip_memory_with_pinned_blocks(
    text: str,
    max_chars: int,
    *,
    original_chars: int,
    retrieval_hint: str,
    deduplicated: bool = False,
) -> str:
    """在 clip_injection_middle 基础上，于有界预算内保护落入省略中段的稳定偏好/协作规则区块。

    - 正文未超限时与原样返回完全一致；
    - 省略中段不含偏好/pin 区块时，输出与 clip_injection_middle 完全一致；
    - 省略中段命中偏好/pin 区块时，最多占用 max_chars 的 30% 预算从省略区保序保留，
      剩余预算仍由头尾均分，总长严格不超过 max_chars，且省略说明保持准确字数与续读提示。
    """
    body = text or ""
    limit = max(0, int(max_chars))
    if len(body) <= limit:
        return body

    spans = _find_pinned_spans(body)
    if not spans:
        return clip_injection_middle(
            body, limit, original_chars=original_chars,
            retrieval_hint=retrieval_hint, deduplicated=deduplicated,
        )

    base = clip_injection_middle(
        body, limit, original_chars=original_chars,
        retrieval_hint=retrieval_hint, deduplicated=deduplicated,
    )
    pin_cap = (limit * _PINNED_MIDDLE_BUDGET_NUMERATOR) // _PINNED_MIDDLE_BUDGET_DENOMINATOR
    pin_header = "\n\n【中段保留的核心偏好/规则（避免窗口裁剪丢失）】\n"
    if pin_cap <= len(pin_header) + 32:
        return base

    # 先按保守头尾半幅筛选所有会触及省略区的 pinned 区间（避免头尾因保留区收缩后产生边界缝隙）
    approx_half = max(0, (limit - 180) // 2)
    conservative_half = max(0, (limit - pin_cap - 220) // 2)
    probe_head = safe_cut_index(body, min(approx_half, conservative_half), toward_start=True)
    probe_tail = safe_cut_index(body, len(body) - min(approx_half, conservative_half), toward_start=False)
    if probe_head >= probe_tail:
        return base

    # 确认在无保留区的基础裁剪下确实有 pinned 区间会被截断
    base_head_end = safe_cut_index(body, approx_half, toward_start=True)
    base_tail_start = safe_cut_index(body, len(body) - approx_half, toward_start=False)
    if not any(e > base_head_end and s < base_tail_start for s, e in spans):
        return base

    def _collect_selected(h_end: int, t_start: int) -> List[str]:
        out: List[str] = []
        used_c = len(pin_header)
        for s, e in spans:
            if e <= h_end or s >= t_start:
                continue
            cs = max(s, h_end)
            ce = min(e, t_start)
            seg = body[cs:ce].strip()
            if not seg:
                continue
            sep = "\n\n" if out else ""
            avail = pin_cap - used_c - len(sep)
            if avail < 24:
                break
            if len(seg) <= avail:
                out.append(seg)
                used_c += len(sep) + len(seg)
            else:
                cut = safe_cut_index(seg, avail - 1, toward_start=True)
                if cut >= 16:
                    out.append(seg[:cut].rstrip() + "…")
                    used_c += len(sep) + cut + 1
                break
        return out

    dedupe_note = "（已先去掉与上文重复的段落）" if deduplicated else ""

    def marker(kept: int) -> str:
        omitted = max(0, len(body) - kept)
        return (
            f"\n\n……【中段未注入：存储原文 {original_chars} 字符{dedupe_note}，本次注入开头、保留规则和结尾共 "
            f"{kept} 字符，省略其余 {omitted} 字符。{retrieval_hint}】……\n\n"
        )

    # 两轮收敛：先估算保留区长度求最终头尾切点，再按最终头尾切点精确提取跨界区间，杜绝边界遗漏
    selected = _collect_selected(probe_head, probe_tail)
    if not selected:
        return base

    head_end = probe_head
    tail_start = probe_tail
    for _ in range(2):
        pinned_block = pin_header + "\n\n".join(selected)
        pinned_chars = sum(len(x) for x in selected)
        ht_budget = limit - len(pinned_block) - len(marker(limit))
        while ht_budget > 0 and ht_budget + len(pinned_block) + len(marker(ht_budget + pinned_chars)) > limit:
            ht_budget -= 1
        if ht_budget < 2 * _INJECTION_CLIP_MIN_SIDE_CHARS:
            return base
        head_end = safe_cut_index(body, ht_budget // 2, toward_start=True)
        tail_start = safe_cut_index(body, len(body) - (ht_budget - ht_budget // 2), toward_start=False)
        next_selected = _collect_selected(head_end, tail_start)
        if not next_selected:
            return base
        if next_selected == selected:
            break
        selected = next_selected

    pinned_block = pin_header + "\n\n".join(selected)
    pinned_chars = sum(len(x) for x in selected)
    ht_budget = limit - len(pinned_block) - len(marker(limit))
    while ht_budget > 0 and ht_budget + len(pinned_block) + len(marker(ht_budget + pinned_chars)) > limit:
        ht_budget -= 1
    if ht_budget < 2 * _INJECTION_CLIP_MIN_SIDE_CHARS:
        return base

    head_end = safe_cut_index(body, ht_budget // 2, toward_start=True)
    tail_start = safe_cut_index(body, len(body) - (ht_budget - ht_budget // 2), toward_start=False)
    head, tail = body[:head_end], body[tail_start:]
    kept_total = len(head) + pinned_chars + len(tail)
    result = head + pinned_block + marker(kept_total) + tail
    if len(result) > limit:
        # 极端边界兜底：缩减尾部保证严格 <= limit
        overflow = len(result) - limit
        new_tail_start = safe_cut_index(body, tail_start + overflow, toward_start=False)
        tail = body[new_tail_start:]
        kept_total = len(head) + pinned_chars + len(tail)
        result = head + pinned_block + marker(kept_total) + tail
        if len(result) > limit:
            return base
    return result


def clip_injection_middle(
    text: str,
    max_chars: int,
    *,
    original_chars: int,
    retrieval_hint: str,
    deduplicated: bool = False,
) -> str:
    """超过 max_chars 时头尾各留约一半、中段换成说明；说明计入 max_chars。

    说明写明：存储原文字数（original_chars）、本次实际注入的头尾字数、未注入的字数，以及
    retrieval_hint（完整内容的真实获取方式）。deduplicated=True 表示 text 已先去掉与上文
    重复的段落（未注入字数按去重后的正文计）。上限小到放不下说明加两侧各
    _INJECTION_CLIP_MIN_SIDE_CHARS 字时，整段只留说明；极小预算下使用更短的说明。
    """
    body = text or ""
    limit = max(0, int(max_chars))
    if len(body) <= limit:
        return body
    dedupe_note = "（已先去掉与上文重复的段落）" if deduplicated else ""

    def marker(kept: int) -> str:
        omitted = len(body) - kept
        if kept <= 0:
            return (
                f"【此段未注入：存储原文 {original_chars} 字符{dedupe_note}，超出当前模型窗口下的注入上限 "
                f"{limit} 字符。{retrieval_hint}】"
            )
        return (
            f"\n\n……【中段未注入：存储原文 {original_chars} 字符{dedupe_note}，本次只注入开头和结尾共 "
            f"{kept} 字符，省略中间 {omitted} 字符。{retrieval_hint}】……\n\n"
        )

    kept = limit - len(marker(limit))
    while kept > 0 and kept + len(marker(kept)) > limit:
        kept -= 1
    if kept < 2 * _INJECTION_CLIP_MIN_SIDE_CHARS:
        note = marker(0)
        if len(note) <= limit:
            return note
        compact = f"【原文未注入。{retrieval_hint}】"
        if len(compact) <= limit:
            return compact
        return "【原文未注入】"[:limit]
    head_end = safe_cut_index(body, kept // 2, toward_start=True)
    tail_start = safe_cut_index(body, len(body) - (kept - kept // 2), toward_start=False)
    head, tail = body[:head_end], body[tail_start:]
    return head + marker(len(head) + len(tail)) + tail


def soul_injection_retrieval_hint() -> str:
    """SOUL 没有对话内读取工具（memory_recall 不覆盖 SOUL.md），只能如实告知。"""
    return "对话中没有读取完整人设的工具；完整人设由用户在该 agent 的人设设置中维护，需要被省略的部分时请询问用户。"


def memory_injection_retrieval_hint(agent_id: str, file_name: str) -> str:
    """长期 / 近期记忆的完整正文可经根级工具 memory_recall 的 url 模式按段读取。"""
    return (
        f'完整内容可调用 memory_recall 并只传 url="flops-memory://{agent_id}/{file_name}" 读取；'
        "过长时分段返回，按结果中的 next_offset 作为 offset 续读。"
    )


def _normalize_for_memory_dedupe(s: str) -> str:
    t = (s or "").strip().lower()
    return re.sub(r"\s+", " ", t).strip()


def _memory_paragraph_units(text: str) -> List[str]:
    if not (text or "").strip():
        return []
    parts = re.split(r"\n\s*\n+", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _memory_reference_unit_norms(*texts: str) -> Set[str]:
    out: Set[str] = set()
    for raw in texts:
        if not (raw or "").strip():
            continue
        for u in _memory_paragraph_units(raw):
            n = _normalize_for_memory_dedupe(u)
            if len(n) >= _MEMORY_DEDUPE_MIN_UNIT_CHARS:
                out.add(n)
    return out


def _memory_reference_blob(*texts: str) -> str:
    joined = "\n\n".join((t or "").strip() for t in texts if (t or "").strip())
    return _normalize_for_memory_dedupe(joined)


def _filter_redundant_memory_units(
    units: List[str],
    reference_blob: str,
    reference_unit_norms: Set[str],
) -> List[str]:
    kept: List[str] = []
    for u in units:
        n = _normalize_for_memory_dedupe(u)
        ln = len(n)
        if ln < _MEMORY_DEDUPE_MIN_UNIT_CHARS:
            kept.append(u)
            continue
        if n in reference_unit_norms:
            continue
        if ln >= _MEMORY_DEDUPE_MIN_SUBSTRING_CHARS and n in reference_blob:
            continue
        kept.append(u)
    return kept


def dedupe_memory_layers_for_system_prompt(
    soul_text: str,
    memory_long: str,
    memory_recent: str,
    daily_combined: str,
    extra_reference_text: str = "",
    *,
    clip_layer: Optional[Callable[[str, str], str]] = None,
) -> Tuple[str, str, str]:
    """
    在拼入 system 前压缩记忆：
    - 相对【用户 SOUL】与 extra_reference_text（一般为称呼段 + 记忆之后的整段平台 system）去掉重复段落或长句重复；
    - 近期相对长期、按日相对长期+近期再去重，避免三层抄同一句话。
    返回 (long, recent, daily) 均为 strip 后的正文。

    clip_layer(layer, text)（layer ∈ "long" / "recent"）在每层去重**之后**裁成注入版本；
    后一层去重的参照是前一层**实际注入**的文本——被裁掉的中段不再算"上文已有"，
    否则近期里与长期中段相同的段落会被去重删掉、而长期那份又没注入，两边都看不到。
    soul_text 也应传实际注入的人设文本，道理相同。
    """
    soul = soul_text or ""
    extra = extra_reference_text or ""

    blob0 = _memory_reference_blob(soul, extra)
    norms0 = _memory_reference_unit_norms(soul, extra)

    u_long = _memory_paragraph_units(memory_long)
    k_long = _filter_redundant_memory_units(u_long, blob0, norms0)
    long_out = "\n\n".join(k_long).strip()
    if clip_layer is not None and long_out:
        long_out = clip_layer("long", long_out).strip()
        k_long = _memory_paragraph_units(long_out)

    norms1 = set(norms0)
    for u in k_long:
        n = _normalize_for_memory_dedupe(u)
        if len(n) >= _MEMORY_DEDUPE_MIN_UNIT_CHARS:
            norms1.add(n)
    blob1 = _memory_reference_blob(soul, extra, long_out)

    u_recent = _memory_paragraph_units(memory_recent)
    k_recent = _filter_redundant_memory_units(u_recent, blob1, norms1)
    recent_out = "\n\n".join(k_recent).strip()
    if clip_layer is not None and recent_out:
        recent_out = clip_layer("recent", recent_out).strip()
        k_recent = _memory_paragraph_units(recent_out)

    norms2 = set(norms1)
    for u in k_recent:
        n = _normalize_for_memory_dedupe(u)
        if len(n) >= _MEMORY_DEDUPE_MIN_UNIT_CHARS:
            norms2.add(n)
    blob2 = _memory_reference_blob(soul, extra, long_out, recent_out)

    u_daily = _memory_paragraph_units(daily_combined)
    k_daily = _filter_redundant_memory_units(u_daily, blob2, norms2)
    daily_out = "\n\n".join(k_daily).strip()

    return long_out, recent_out, daily_out


def format_agent_memory_system_section(
    memory_long: str,
    memory_recent: str,
    daily_combined: str,
    *,
    soul_text: str = "",
    extra_reference_text: str = "",
    clip_layer: Optional[Callable[[str, str], str]] = None,
) -> str:
    """
    将用户可编辑的长期 / 近期记忆拼入 system（紧接在【用户 SOUL】语义段之后）。
    clip_layer 见 dedupe_memory_layers_for_system_prompt（按窗口裁注入版本，不改存储）。
    daily_combined 保留参数以便测试或特例；**主路径传空串**，近七日按日不注入主对话。
    空块不注入，避免浪费 token。
    默认按 soul_text、extra_reference_text（一般为称呼段 + 记忆之后的整段平台 system）及 long→recent→daily 级联去重。
    """
    ml, mr, md = dedupe_memory_layers_for_system_prompt(
        soul_text,
        memory_long or "",
        memory_recent or "",
        daily_combined or "",
        extra_reference_text=extra_reference_text or "",
        clip_layer=clip_layer,
    )
    blocks: List[str] = []
    if ml:
        blocks.append(
            "【你记得这些长期信息（内参：除非用户明确问到或与本轮问题直接相关，"
            "不要在回复里写出其中条目、约定或细节）】\n"
            + ml
        )
    if mr:
        blocks.append(
            "【你最近的经历与延续中的事项（内参：仅供内部理解上下文；"
            "禁止主动复述、禁止为表现「还记得你」而联想引申到这些内容）】\n"
            + mr
        )
    if md:
        blocks.append(
            "【你近七天的日级记录（新→旧）（内参：同上；可能过时，默认不对用户提及）】\n"
            + md
        )
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n\n" + (
        "非常重要！！！其中近期与长期内容可能包含已过时信息。"
        "你应结合当前轮用户消息、运行时上下文与必要工具结果先做甄别。\n"
        "回复纪律：用户若未点名记忆中的具体事项，你的回答应紧扣用户本轮字面问题；"
        "禁止用记忆中的待办、项目、设备、经历、路径等当「钩子」去延展、扭转或带偏话题。"
    ) + "\n\n"


def format_active_skill(active_skill_prompt: Any) -> str:
    """旧版兼容段：老会话若在 Redis 中仍留有 active_skill_prompt，继续经 system 注入；
    新逻辑以对话内 isMeta user 消息为准。没有时返回空串（不占段）。"""
    text = str(active_skill_prompt or "").strip()
    if not text:
        return ""
    return "\n\n【当前激活的技能（须遵循；旧版经 system 注入，新版见对话中的元用户消息）】\n\n" + text + "\n"


RUNTIME_CONTEXT_HEADING = "Flops 当前运行时上下文（只读，供查表使用）：\n\n"


def build_chat_system_platform_tail(
    package_catalog: List[Dict[str, str]],
    runtime_dict: Dict[str, Any],
    opened_package_prompts: str = "",
    *,
    glossary: Optional[Dict[str, str]] = None,
    skill_catalog_entries: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """**遗留**：仅供 run 外的预览/估算路径（尺寸估算、Admin 导出与视觉测试）。
    主对话的 system 唯一定义在 FlopsRunner.build_system_prompt（各段平铺、strip 后空一行相连）；
    本函数必须与之同序同拼法，待那些路径改走 Runner 后删除。skill_catalog_entries 已废弃保留签名。"""
    _ = skill_catalog_entries
    gl = glossary if glossary is not None else runtime_dict.get("glossary")
    parts = [
        format_platform_rules(package_catalog, glossary=gl),
        format_tool_packages(package_catalog, runtime_dict.get("opened_tool_packages")),
        format_executor_skills(runtime_dict.get("online_executors")),
        RUNTIME_CONTEXT_HEADING + format_runtime_context(runtime_dict, opened_package_prompts=opened_package_prompts or ""),
        format_active_skill(runtime_dict.get("active_skill_prompt")),
        format_output_format_rules(
            runtime_dict.get("opened_tool_packages"),
            runtime_dict.get("skill_tool_package_overlay"),
        ),
        REPLY_STYLE_SECTION,
    ]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def build_chat_system_prompt_content(
    soul_raw: str,
    agent_memory_section: str,
    package_catalog: List[Dict[str, str]],
    runtime_dict: Dict[str, Any],
    opened_package_prompts: str = "",
    *,
    skill_catalog_entries: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """**遗留**：run 外预览/估算用的整条 system（人设 + 记忆 + 平台各段），拼法与
    FlopsRunner.build_system_prompt 相同：每段 strip、空段跳过、段间空一行。"""
    parts = [
        format_user_soul_system_section(soul_raw) + _SOUL_DEFER_IDENTITY_LEAD,
        agent_memory_section or "",
        build_chat_system_platform_tail(
            package_catalog, runtime_dict, opened_package_prompts,
            glossary=runtime_dict.get("glossary") if runtime_dict else None,
            skill_catalog_entries=skill_catalog_entries,
        ),
    ]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def build_platform_system_body_for_memory_dedupe(
    package_catalog: List[Dict[str, str]],
    runtime_dict: Dict[str, Any],
    opened_package_prompts: str = "",
    *,
    glossary: Optional[Dict[str, str]] = None,
    skill_catalog_entries: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    与主对话里【记忆段之后】的平台尾部一致（strip 后用于记忆去重参考）。
    不含【用户 SOUL】、记忆块。skill_catalog_entries 已废弃；技能块与主对话相同，来自 runtime_dict.online_executors。
    """
    gl = glossary if glossary is not None else (runtime_dict.get("glossary") if runtime_dict else None)
    return build_chat_system_platform_tail(
        package_catalog,
        runtime_dict,
        opened_package_prompts,
        glossary=gl,
        skill_catalog_entries=skill_catalog_entries,
    ).strip()


def build_runtime_context_dict(
    opened_tool_packages: List[str],
    tool_catalog: Dict[str, Any],
    online_executors: List[Dict[str, Any]],
    session_default_device_id: Optional[str],
    executor_memory: Optional[Dict[str, Any]],
    executor_selection_policy: Dict[str, Any],
    glossary: Dict[str, str],
    *,
    skill_catalog: Optional[List[Dict[str, Any]]] = None,
    skill_tool_package_overlay: Optional[List[str]] = None,
    active_skill_meta: Optional[Dict[str, Any]] = None,
    active_skill_prompt: Optional[str] = None,
    client_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    仅包含运行时事实的上下文字典。供 format_runtime_context 格式化为可读简报后注入第二条 system 消息。
    client_context 为已规范化的宿主上下文（如 FlowDoc CoWriter），由 chat_v2 写入会话并传入。
    """
    d: Dict[str, Any] = {
        "opened_tool_packages": opened_tool_packages,
        "tool_catalog": tool_catalog,
        "online_executors": online_executors,
        "session_default_device_id": session_default_device_id,
        "executor_memory": executor_memory,
        "executor_selection_policy": executor_selection_policy,
        "glossary": glossary,
        "skill_catalog": list(skill_catalog) if isinstance(skill_catalog, list) else [],
        "skill_tool_package_overlay": list(skill_tool_package_overlay)
        if isinstance(skill_tool_package_overlay, list)
        else [],
        "active_skill_meta": dict(active_skill_meta) if isinstance(active_skill_meta, dict) else {},
        "active_skill_prompt": (active_skill_prompt or "") if active_skill_prompt else "",
    }
    if isinstance(client_context, dict) and client_context:
        d["client_context"] = dict(client_context)
    return d


def format_runtime_context(
    runtime_dict: Dict[str, Any],
    opened_package_prompts: str = "",
) -> str:
    """
    将运行时上下文字典格式化为可读的、面向「一对一通知员工」的简报文本；
    已打开工具包的注意事项注入在简报内（紧接在「当前已打开的工具包」之后）。
    """
    lines: List[str] = []
    cc_raw = runtime_dict.get("client_context")
    if isinstance(cc_raw, dict) and cc_raw:
        cc_fmt = format_client_context_for_llm(cast(Dict[str, Any], cc_raw))
        if cc_fmt:
            lines.append(cc_fmt)
            lines.append("")

    opened = cast(List[Any], runtime_dict.get("opened_tool_packages") or [])
    executors = cast(List[Any], runtime_dict.get("online_executors") or [])
    default_id = runtime_dict.get("session_default_device_id")

    def _ex_sort_key(ex: Dict[str, Any]) -> Tuple[str, str]:
        did = str(ex.get("device_id") or "").strip()
        dname = str(ex.get("device_name") or "").strip()
        return (did, dname)

    # 已打开的工具包（/tools 根包始终在列且不可关闭，其余为当前已打开包；若提供目录则过滤已失效旧路径）
    known_pkg_paths: Optional[Set[str]] = None
    tc_raw = runtime_dict.get("tool_catalog")
    if isinstance(tc_raw, dict):
        pkgs_raw = cast(Dict[str, Any], tc_raw).get("packages")
        if isinstance(pkgs_raw, list) and pkgs_raw:
            known_pkg_paths = {
                str(cast(Dict[str, Any], p).get("path") or "").strip()
                for p in cast(List[Any], pkgs_raw)
                if isinstance(p, dict) and str(cast(Dict[str, Any], p).get("path") or "").strip()
            }

    lines.append("【当前已打开的工具包】")
    lines.append("  /tools（不可关闭）")
    for p in opened:
        ps = str(p or "").strip()
        if not ps or ps == "/tools":
            continue
        if known_pkg_paths is not None and ps not in known_pkg_paths:
            continue
        lines.append(f"  {ps}")
    lines.append("")

    # 已打开工具包的注意事项（注入在简报内）
    prompt_block = (opened_package_prompts or "").strip()
    if prompt_block:
        lines.append("【已打开工具包的注意事项】")
        for line in prompt_block.splitlines():
            lines.append("  " + line if line.strip() else "")
        lines.append("")

    # 在线执行端
    lines.append("【在线执行端】")
    if executors:
        # 为避免前缀缓存抖动：同一集合的执行端，无论心跳/注册先后，只用稳定排序渲染到 system 简报。
        executors_sorted = sorted(
            (cast(Dict[str, Any], ex) for ex in executors if isinstance(ex, dict)), key=_ex_sort_key
        )

        for ex in executors_sorted:
            did = ex.get("device_id") or ""
            dname = ex.get("device_name") or did
            root = (ex.get("workspace_root") or "").strip()
            caps: Any = ex.get("capabilities") or []
            if isinstance(caps, list):
                # capabilities 列表顺序不保证稳定；排序后再拼接，减少前缀差异。
                cap_str = "、".join(sorted(str(c) for c in cast(List[Any], caps) if c is not None))
            else:
                cap_str = str(caps)
            lines.append(f"  {dname}（{did}）")
            if root:
                lines.append(f"    工作区：{root}")
            if cap_str:
                lines.append(f"    能力：{cap_str}")
            wsk = ex.get("workspace_skills")
            if isinstance(wsk, list) and wsk:
                wsk_dicts = [cast(Dict[str, Any], x) for x in cast(List[Any], wsk) if isinstance(x, dict)]
                slugs = sorted(
                    str(x.get("skill_slug") or "").strip()
                    for x in wsk_dicts
                    if str(x.get("skill_slug") or "").strip()
                )
                if slugs:
                    lines.append(f"    工作区技能：{'、'.join(slugs)}")
            lines.append("")
    else:
        lines.append("  当前没有在线执行端。")
        lines.append("")

    # 当前对话的默认执行端（显式选择；非「列表第一台」）
    lines.append("【当前对话的默认执行器】")
    if default_id:
        name_for_default: Any = default_id
        # 这里用同一个稳定排序后的列表，避免 device_name 找不到时的顺序差异造成系统文本漂移。
        executors_sorted_for_default = (
            sorted(
                (cast(Dict[str, Any], ex) for ex in executors if isinstance(ex, dict)), key=_ex_sort_key
            )
            if executors
            else []
        )
        for ex in executors_sorted_for_default:
            if str(ex.get("device_id")) == str(default_id):
                name_for_default = f"{ex.get('device_name') or default_id}（{default_id}）"
                break
        lines.append(f"  {name_for_default}")
    else:
        lines.append("  （未选择。请调用 select_default_executor_for_current_session(device_id=...) 指定；多机在线且未选时 local_* / install_skill_on_executor / invoke_skill_on_executor / list_workspace_skills_on_executor 须传 device_id。仅一台在线时可省略 device_id。search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry 为查 registry，不需执行端。）")
    lines.append("")

    overlay = runtime_dict.get("skill_tool_package_overlay")
    if isinstance(overlay, list) and overlay:
        lines.append("【技能激活并入的工具包（overlay）】")
        for p in cast(List[Any], overlay):
            if isinstance(p, str) and p.strip():
                lines.append(f"  {p.strip()}")
        lines.append("")

    meta = runtime_dict.get("active_skill_meta")
    if isinstance(meta, dict) and str(cast(Dict[str, Any], meta).get("skill_slug") or "").strip():
        meta = cast(Dict[str, Any], meta)
        lines.append("【当前激活的技能（摘要）】")
        lines.append(
            f"  {meta.get('skill_slug')}  @ {meta.get('device_id') or '?'}  ({meta.get('skill_md_relative') or 'SKILL.md'})"
        )
        lines.append(
            "  说明：上列仅表示最近 invoke 的标识。初稿入会话后，若此技能明显依赖子目录/辅文，**建议优先**对技能根做 local_list_files 并读 SKILL 点名的或显眼目录（如 references）中的关键文件，再作面向用户的收束，勿仅靠「invoke 成功」让人以为已加载全部设定。"
        )
        lines.append("")

    return "\n".join(lines).rstrip()


# ── 运行时简报文本（原 server.py，随 driver 收尾战役迁入）──
_LLM_RUNTIME_GLOSSARY: Dict[str, str] = {
    "executor": "本地执行端/执行器（桌面端或 headless runtime 注册到服务器的设备）",
    "executer": "同 executor（用户可能拼写为 executer）",
    "device_id": "执行端的稳定唯一 ID。用户改设备名（device_name）后它仍然不变；工具参数、跨轮记忆、内部引用一律用它。",
    "device_name": "执行端的人类可读备注，用户可在 Web 设置 → 可用设备页面随时改，不稳定；仅在面向用户的措辞里用更友好，跨轮引用与工具参数请始终用 device_id。",
    "session_default_device_id": "当前对话的默认执行端 device_id（仅当已调用 select_default_executor_for_current_session 设置且该端仍在线时有值）。未设置时简报为未选择；多机在线且未设置时须在工具参数中传 device_id。",
    "executor.cursor.agent": "执行端已安装 Cursor CLI（cursor 在 PATH），可通过 subagent_start(agent_type=\"cursor\") 在该端运行 Cursor Agent 完成代码级任务。本系统「支持 Cursor」即指有在线执行端具备此能力。",
    "executor.claude.agent": "执行端已安装 Claude Code CLI（claude 在 PATH），可通过 subagent_start(agent_type=\"claude\") 在该端运行 Claude Code Agent 完成代码级任务。本系统「支持 Claude Code」即指有在线执行端具备此能力。",
    "executor.codex.agent": "执行端已安装 Codex CLI（codex 在 PATH），可通过 subagent_start(agent_type=\"codex\") 在该端运行 Codex Agent 完成代码级任务。本系统「支持 Codex」即指有在线执行端具备此能力。",
    "executor.agy.agent": "执行端已安装 Antigravity CLI（agy 在 PATH），可通过 subagent_start(agent_type=\"agy\") 在该端运行 Antigravity Agent 完成代码级任务。本系统「支持 AGY / Antigravity」即指有在线执行端具备此能力。",
}

_LLM_EXECUTOR_SELECTION_POLICY: Dict[str, Any] = {
    "require_device_id_when_multiple_online": True,
    "notes": "If more than one executor is online and the session default is not set, local_* / install_skill_on_executor / invoke_skill_on_executor must include device_id or call select_default_executor_for_current_session.",
}
