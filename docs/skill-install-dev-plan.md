# Flops 技能安装 — 开发计划

本文档固化前文讨论结论，并标明**当前已实现**与**后续阶段**。实现目标：执行端为 **Python**，不依赖 Node/`clawhub` npm；**registry 以 HTTP 对接**；**Agent 侧工具调用语义为同步**（等装完再续对话），**服务端事件循环不阻塞**（异步 I/O + 可演进为线程池/队列）。

---

## 1. 背景与约束

- **技能形态**：以目录 + `SKILL.md`（及可选脚本/资源）为主，与 OpenClaw / Claude Code 常见约定兼容。
- **执行端**：仅保证 Python 与现有 WebSocket `run_tool` 协议；不在执行端引入 JS CLI。
- **Registry**：计划支持多源；**首阶段仅 ClawHub**（`https://clawhub.ai`，API 路径以官方 CLI 为准：`/api/v1/skills/{slug}`、`/api/v1/download?slug=&version=`）。
- **网络**：部分用户访问海外 registry 困难；采用 **服务端代拉取 + COS 公网 URL 二次分发**；Redis 持久记录 `registry + slug + resolved_version → COS URL`，命中则跳过上游与重复上传。

---

## 2. 阶段划分

### 阶段 A（当前里程碑）：`install_skill_on_executor`

- **Agent 工具**：`install_skill_on_executor`（需打开 **「Skills 工具包」** `/tools/skills`）。**特化**为「安装技能」：拉包 → 解压 → 落在 **skills/** 目录树；**不是**泛化的「从任意 URL 安装包」。根工具包提供 `select_default_executor_for_current_session` 以设置**当前对话的默认执行端**（简报与多机路由以此为准）。
- **能力**：执行端上报 `executor.skills.install`。
- **流程**：
  1. 服务端用 **httpx** 访问 ClawHub：解析 skill、校验 moderation（恶意拦截则拒绝）、解析 **resolved_version**。
  2. 查 Redis：`flops_skill_cos:v1:{registry}:{slug}:{version}` → 若存在有效 **COS HTTPS URL** 则跳过上游 zip 下载与 COS 上传。
  3. 未命中：下载 zip（有大小上限），调用 **`bytes_to_cos_url`**（与 `file_to_url` 同桶/凭证）上传到 `skills-cache/...`，`SET` 写入 Redis（无 TTL，长期缓存）。
  4. 通过 WebSocket 向指定执行端下发**内部**工具 `_flops_install_skill_extract`（不对 LLM 暴露），参数含 **COS HTTPS URL**、**skills/ 下**解压相对路径、`overwrite` 等。
  5. 执行端 **urllib** 下载该 URL，**安全解压**（防 zip slip）；目标路径**必须**在 `workspace_root/skills/` 下（服务端参数已约束，执行端再次校验）。
- **配置**：腾讯云 `TENCENT_SECRET_ID` / `TENCENT_SECRET_KEY`（与现有 COS 上传共用）。可选 `CLAWHUB_TOKEN`（私有技能等需鉴权时）。

### 阶段 B：多 registry 与增强

- **singleflight**：同键并发只拉一次上游。
- **全局限流**：registry 出站并发上限 + 队列；COS PUT/GET 单独配额（酌情）。
- 抽象 `RegistryFetcher`（ClawHub / SkillHub / …）；可选 COS **预签名 URL**、tenant 维度缓存。

### 阶段 C：上下文与「执行技能」

- **执行**：继续用 `local_read_file` / `local_exec_command` 等；**注入策略**对齐 Claude 路线：元数据常驻、触发后再读全文或注入块（产品化在编排层完成）。

---

## 3. 同步 / 异步语义

| 边界 | 要求 |
|------|------|
| Agent / tool | **同步**：一次 tool 返回安装结果后再继续对话。 |
| 服务端主循环 | **不阻塞**：下载与磁盘 I/O 使用异步 HTTP/任务；后续可改为队列 + worker。 |
| 并发用户 | 阶段 B 起 **singleflight + 信号量**；当前依赖 Redis 永久缓存键与 COS 对象键的稳定命名。 |

---

## 4. 安全与合规

- 安装任意 zip 属**高信任**操作；已做：slug 校验、ClawHub `isMalwareBlocked` 拒绝、zip 路径逃逸检查；COS 对象为可猜测路径时依赖桶策略与仅服务端可写。
- 长期：ToS（再分发）、私有包 tenant 维度缓存、可选病毒扫描、用户确认策略。

---

## 5. 经典测试样例：让 Flops 安装 ClawHub `weather` 技能

**用途**：端到端验证「服务端 ClawHub → COS 缓存 → 执行端下载解压」整条链路时的**固定样例**；技能本身无 API Key、体量小、ClawHub 页稳定，适合反复回归。

**前置**：

- 服务端：用户 Redis、腾讯云 COS 凭证（与 `file_to_url` 相同）、可访问 ClawHub 与 COS。
- 对话侧：已打开 **Skills 工具包** `/tools/skills`；多机在线时已用 `select_default_executor_for_current_session` 选定默认端，或在调用中传 `executor_id`。
- 执行端：在线并上报 **`executor.skills.install`**；`workspace_root` 下允许写入 `skills/`；下载 COS URL 需出网。

**Agent 调用（工具名与参数）**：

- 工具：`install_skill_on_executor`
- 参数示例：`registry` = `clawhub`，`skill_slug` = `weather`（对应 ClawHub 页：<https://clawhub.ai/skills/weather>）。
- 可选：`version` 不传则安装 latest；`skills_relative_path` 不传则默认 `skills/weather`（与 slug 一致）。

**预期结果**：

- 工具返回成功；执行端 `workspace_root/skills/weather/`（或你指定的 `skills/...`）下出现解压后的技能文件（含 `SKILL.md`）。
- 服务端 Redis 出现键 `flops_skill_cos:v1:clawhub:weather:<resolved_version>`，值为含 COS `url` 的 JSON；重复安装同版本应命中缓存、不再打 ClawHub zip（仍可能拉元数据解析版本）。

**说明**：`weather` 技能文档依赖执行端有 **`curl`** 若后续要「按 SKILL 真查天气」；**仅测安装链路**时不必验证 curl。

---

## 6. 参考链接（外部）

- ClawHub CLI 文档（API 路径）：`https://github.com/openclaw/clawhub/blob/main/docs/cli.md`
- OpenClaw 文档 — ClawHub：`https://docs.openclaw.ai/tools/clawhub`
