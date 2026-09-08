# Skill 与 Tool Package：术语对照与 Flops 方向

本文约定两套 **并列且可共存** 的机制名称：

- **Skill（技能）**：**重说明与流程，轻工具**。主资产是长文规范（常见 `…/技能名/SKILL.md` + frontmatter）；工具只是落实流程的手段，通常不强调「为 skill 再挂上百个新 function」。
- **Tool package（工具包）**：**重工具与导航，轻说明与流程**。面对 **非常多** 的 function，用 **打开/关闭、分域路径、索引与运行时简报** 控制 **本轮 API 里出现哪些工具**；包内说明多为 **短提示**，不承担整条业务 SOP。

**Claude Code** 与 **OpenClaw** 在本文口径下 **都属于 Skill 体系**——解决的是同一类问题；差异主要在 **如何把 SKILL.md 送进上下文**（宿主推送 vs 模型自读），不是「一个算 skill、一个不算」。

**Flops（本仓库）** 当前主路径是 **Tool package**；文档后半给出 **与未来规划**：在 Flops 内 **Skill 与 Tool package 并存**，社区大量 skill 可被索引，系统自带海量 tool 以 **若干 tool package** 形式提供。

Flops 实现以本仓库代码为准；Claude Code / OpenClaw 为机制归纳，不绑定具体版本行号。

---

## 1. Skill：重说明与流程，轻工具

| 侧面 | 典型做法 |
|------|----------|
| **核心负载** | 流程、规范、检查清单、领域约定（Markdown 为主） |
| **工具角色** | 够用即可；常见是通用读写执行工具 + 少量专用能力，而非为每个技能扩一批新 API |
| **上下文策略** | **目录/发现**（名称、摘要、路径）进 system 或附件；**全文**在匹配任务后 **按需加载** |
| **代表实现** | **Claude Code**：`Skill` 工具或 `/skill`，宿主 **展开** `getPromptForCommand` 注入对话，可带 skill 级工具白名单等。**OpenClaw**：system 中 `<available_skills>` + 规程，模型用 **read** 拉取 `SKILL.md`——仍是 **同一套 skill 问题**，只是 **搬运正文的方式** 不同。 |

要点：**Skill 这个词在本文中就指「以长说明为权威」的这一类能力单元**；Claude Code 与 OpenClaw **不**与 Tool package 对位，它们彼此对位的是 **Skill 内部的工程差异**。

---

## 2. Tool package：重工具与导航，轻说明与流程

| 侧面 | 典型做法 |
|------|----------|
| **核心负载** | **大量** 具体 function（按域拆分，如 `/tools/general`、`/tools/…`） |
| **说明角色** | **短**：目录、包名、一两段注意事项；**不**承担完整 SOP |
| **上下文策略** | **裁剪 tools schema**：仅 **已打开** 的包内工具进入本轮请求；用 **`open_tool_packages` / `close_tool_packages`** 维护会话集合；system **简报**提示当前打开了哪些包 |
| **硬闸** | 未 open 时可在执行层 **直接拒绝**（如 Flops 对 `local_*`） |

Flops 现状：`agent/tool_system/navigation.py` 读写 Redis 中 `opened_tool_packages`；`server.py` 每步 `build_available_tools_for_chat`；`prompts.py` 中「全部可用工具包」与运行时简报。详见文末索引。

---

## 3. Skill vs Tool package：一张对照表

| 维度 | Skill | Tool package |
|------|--------|----------------|
| **主要加重** | 说明、流程、规范 | 工具数量、域划分、可发现性 |
| **主要减轻** | 不必为每条流程扩大量新 tool 名 | 不必在 system 里堆长篇 SOP |
| **模型先看到什么** | 技能 **索引**（列表/摘要/路径） | 工具 **索引**（包列表、简报、已打开集合） |
| **全文/大段说明何时进上下文** | 按需（注入或 read） | 通常 **不进**长文；仅有包级短文 |
| **典型「关闭」** | 往往 **无**与单次 skill 对称的 API；历史与压缩策略各产品不同 | **有**：close 后下轮 **schema 里不再包含**该包工具 |

二者 **正交**：同一产品里可以同时需要 **「社区/项目里成百上千条 skill」** 与 **「系统里成百上千个 tool 按包开关」**。

---

## 4. Skill 的两种工程实现（同属 Skill，不是 Skill vs Tool package）

| | Claude Code | OpenClaw |
|---|-------------|----------|
| **按需加载正文** | 宿主 **推送**：展开为对话消息（及权限等副作用） | 模型 **自取**：按 system 规程用 **read** 打开 `SKILL.md` |
| **共同点** | 都是 **Skill**：权威在 Markdown，先索引后加载全文 |

选型属于 **Skill 内部** 的实现与信任边界（宿主代劳 vs 模型自读），**不改变**「重说明轻工具」的归类。

---

## 5. Flops 演进方向（规划陈述）

以下为目标态 **设计意图**，便于与当前代码对照；落地节奏以实际提交为准。

1. **Skill 与 Tool package 共存**  
   Agent 同时看到：**大量 skill 的目录/发现信息**（来自社区与项目），以及 **按包组织的系统工具**。

2. **社区与规模**  
   预期存在 **非常多** 条 skill（社区贡献、项目私有等），需要与 Flops 侧 **索引、预算、按需加载** 策略对齐——语义上仍属本文 **Skill** 条。

3. **系统自带工具 → Tool package**  
   Flops 内置的 **诸多具体 tool** 将以 **若干 tool package** 形式提供（分域、`open` 后才进入本轮 tools 列表），延续 **重工具、导航、轻流程说明** 的 **Tool package** 定义。

4. **组合使用**  
   典型会话：**先** 用 tool package 打开当前任务需要的 **工具域**；**再** 按任务选用 **skill** 拉取长流程说明（无论未来实现为推送还是 read）。

5. **两类 Skill（规划）：Flops 原生 vs 社区通用**  
   - **基于 Flops 的 skill（原生 skill）**：与 **Flops 运行时、协议、执行端、tool package** 等 **深度耦合**，预期 **无法** 作为独立制品发布到 **社区 skill 市场** 仍保持同等体验；在 Flops 内则可 **原生、丝滑** 运行（发现、加载、与系统工具协同等由平台承接）。  
   - **Universal skill（通用 skill）**：可在社区 **流转、复用**，形态上往往包含 **较多源代码、环境安装与自举说明**，以便在 **不同宿主/CLI** 上落地；与 Flops 原生 skill **互补**——前者重 **可移植与自描述**，后者重 **站内一体体验**。  
   正文 **Skill** 定义不变；此处仅说明 Flops 侧未来可能 **同时存在** 两条 skill 供给，互不替代。

---

## 6. 本仓库（Tool package）实现索引

| 主题 | 位置 |
|------|------|
| open/close 实现 | `agent/tool_system/navigation.py` |
| 工具注册（含导航工具） | `server.py`（`init_tool_registry` 等） |
| 系统提示与运行时简报 | `prompts.py` |
| 每步可用工具组装与执行闸 | `server.py`（聊天流式主循环内） |
| 截断后 open 状态重放 | `server.py`（`_replay_opened_tool_packages_from_messages`） |

与流式对话一并阅读：[一次 chat 请求的走读](./CHAT-REQUEST-WALKTHROUGH.md)。
