# FlowRef 系统调研 & 第三方接入扩展性分析

> 来源：Codex CLI 调研（session `01a11a18-7dfe-7023-b2ca-d350d4897e52`，2026-10-08）
> 约束：只读调研，未改代码。行号对应当前工作区。

## 核心结论

**当前有 17 种服务端明确识别语义的 FlowRef kind；协议允许未知 kind，但还没有"第三方一次提交完整描述即可接入"的公开能力。**

可行方向：增加**通用资源描述协议**，并通过 `window.flops` 插入当前草稿。

依据：[message_normalize.py:336](../../backend/agent/conversation_system/message_normalize.py#L336)、[:414](../../backend/agent/conversation_system/message_normalize.py#L414)、[browserView.js:4712](../../FlopsDesktop/main/browserView.js#L4712)

---

## 1. 数据模型与边界

FlowRef = 附在用户消息上的**结构化资源引用**：
- 正文保留 `mention_text`；完整记录进 `metadata.flops_refs`；
- 前端把正文中匹配的 mention 还原为 **pill**；
- 服务端另生成一条 `isMeta` 用户消息，把**资源定位、摘录、读取提示**提供给模型。

**类型定义**（`FlopsMobile/src/chat/flopsRefs.ts:23`）——注意 `kind: string`，**不是封闭枚举**：

```ts
export type FlopsRef = {
  key: string;
  kind: string;
  title?: string;
  content_md?: string;
  char_count?: number;
  source?: { doc_id?: string; line_start?: number; line_end?: number; [k: string]: unknown };
  mention_text?: string;
  captured_at?: number;
};
```

**服务端接收约束**（比客户端类型严格）：

| 字段 | 语义 |
|---|---|
| `key` | 非空标识；普通引用缺少时**丢弃** |
| `kind` | 非空字符串；**不检查是否属于已知集合** |
| `title` | 普通引用必须非空，否则丢弃 |
| `content_md` | 缺省 `""` |
| `char_count` | 转整数；失败则按正文长度 |
| `source` | 对象；非对象变成 `{}` |
| `mention_text` | 历史 pill 靠它匹配正文 |

**pointer vs excerpt**：由 **`content_md` 是否为空**决定，**不由 kind 决定**。
- pointer：只提供资源与读取提示；
- excerpt：同时内嵌摘录。

（例外：两种对话引用**强制清空正文**，只存身份指针）

---

## 2. 17 种 kind 清单

| kind | 用途 / source 字段 | 模型重新读取方式 | 图标 |
|---|---|---|---|
| `flowdoc_full` | 整篇文档；`doc_id` | `doc_read` | FileText |
| `flowdoc_selection` | 文档选区；行范围 | `doc_read` | FileText |
| `local_file_full` | 本地整文件；`path/device_id` | `local_read_file` | FileCode |
| `local_file_lines` | 文件行段 | 指定行段 `local_read_file` | FileCode |
| `local_dir` | 本地目录 | `local_list_files` | FolderOpen |
| `flowtask_task` | 单任务；`project_id/task_id` | `show_task_tree_in_project` | ListTodo |
| `flowtask_subtree` | 任务及后代 | 同上 | ListTodo |
| `url_full` | URL；`url` | `fetch_url` | Link |
| `browser_tab_full` | 浏览器标签页；`window_id` | `local_browser_read` | Globe |
| `browser_tab_selection` | 标签页选区 | 浏览器回读定位 | Globe |
| `git_commit` | 提交；`repo_path/sha/device_id` | `git show` | GitBranch |
| `git_commit_file` | 提交中文件改动 | `git show … -- path` | GitBranch |
| `git_working_file` | 工作区/暂存改动 | `git diff [--cached]` | GitBranch |
| `shell_selection` | 终端摘录 | 回读或快照 | Terminal |
| `shell_session` | 终端指针 | `local_terminal_list/read` | Terminal |
| `conversation_full` | 整对话；`conversation_id` | `subagent_get_session` | MessagesSquare |
| `conversation_message` | 用户消息或已结束 Agent 工作 | 按稳定锚读取 | MessageSquare |

**图标规则**来自同一共享函数（`refKindIcon.js:5`）；**未知类型默认 FileText**，部分规则按前缀匹配。

---

## 3. 模型侧如何"了解一个 ref 怎么用"（**关键**）

**服务端为每种 kind 生成固定的"读取提示"**（`message_normalize.py:414+` 的固定分支）：
- 告诉模型：**这是什么东西** + **用什么工具读**（如 `flowdoc_full` → `doc_read`）；
- **未知 kind 不会被这样提示**——只有固定分支覆盖的类型才有专门语义。

**即**：**"如何使用这个 ref"的知识是硬编码在服务端分支里的**，不是 ref 自带的自描述。

---

## 4. 三方接入的扩展性（**用户的核心问题**）

### 现状：**"宽容接受但无自描述"**

| 层面 | 现状 |
|---|---|
| **入站校验** | `kind` 任意非空字符串都接受，`title` 非空即可 |
| **模型提示** | **固定分支**——未知 kind 没有读取指引 |
| **显示** | 未知 kind → 默认 FileText 图标 |
| **点击** | 按 kind 分支（未知 kind 无行为） |

**即**：**"第三方可以不预先定义地提供 ref"——数据结构上可以，但下游（提示/显示/点击）不会有正确行为**。

### 三个候选方向

| 方向 | 说明 | 评价 |
|---|---|---|
| **A. 复用现有 URL hint** | 第三方用 `url_full`，附 `documentation` 说明 | 复用现有语义，但能力有限 |
| **B. 新增 `external_resource` 通用描述** ⭐ | 声明展示、规范 URL、读取方式、说明文档、快照 | **需一次服务端+三端协议升级，推荐作为正式方向** |
| **C. 每个 provider 装适配器** | 覆盖专有登录/复杂 API | 接入成本高，不满足"零预定义" |

---

## 5. 拟议的公开入口（**报告中的设计，当前不存在**）

```ts
window.flops.insertReference({
  version: 1,
  resource: { uri: "https://example.com/issues/42", revision: "optional" },
  display: { title: "修复导出失败", subtitle: "Issue #42", icon: "issue" },
  access: { mode: "public_https", url: "https://example.com/api/.../reference", mediaType: "text/markdown" },
  documentation: { url: "https://example.com/docs/reference-format" },
  snapshot: { text: "用户选择引用的内容", mediaType: "text/plain" }
})
// → { success, reason? }
// success 只表示「已插入草稿」，不表示消息已发送或资源已读取
```

**关键设计**：
- **有限的声明式协议**：统一规定**访问模式**，**不允许网页上传任意 JS / shell / 工具调用串**；
- **MVP 可先支持公开 HTTPS + 纯快照**；
- **用户浏览器会话读取**由 Flops 根据**真实调用窗口**绑定，**不能让网页自行指定任意窗口身份**。

**"统一协议一次给清"能覆盖**：如何显示 / 资源在哪里 / 用哪种受支持方式读取 / 去哪看说明。

**但**：**私有服务的实际访问权限仍要由用户和 Flops 的授权机制建立**——不能靠第三方声明自己有权限。

---

## 6. 落地层次建议

| 层 | 建议 |
|---|---|
| **网页桥接** | `WEB_API_JS` 加方法 + 独立处理器；Flops 记录真实 origin/窗口/请求 ID，绑定用户当前 composer；复用来源检查/并发限制/导航取消；**别用 GET 查询串承载大摘录** |
| **服务端协议** | 为通用 kind 加**严格 schema、版本、长度/数量限制**；**区分"网页声明"与"Flops 验证"** |
| **存储兼容** | 通用描述可先放 `source` 的**版本化对象**里，保留现有字段；旧端显示普通标题，新端显示完整描述 |
| **展示点击** | 共享 chat-ui 加统一外部资源 pill；Mobile 同契约；**点击先显示来源/地址/快照状态，再打开** |
| **模型读取** | 增加**受控的通用读取工具或 resolver**；`documentation.url` 是补充资料**不是执行权限** |
| **加密** | 通用描述+摘录继续进 refs 密文；还要覆盖 mention / isMeta / 草稿 / 日志；**注意 refs 新写入开关当前仍为 False** |
| **授权** | 加独立 `insertReference` 权限；读取私有资源另行授权；**ref 只带不具备独立访问能力的句柄** |

---

## 7. 安全约束（**重要**）

| 风险 | 要求 |
|---|---|
| **防钓鱼展示** | 标题/图标可表达资源，但**真实来源域名由 Flops 生成并固定显示**；subtitle 不能冒充"已验证"；**自定义 HTML/SVG 不进 pill** |
| **防提示注入** | 外部摘录/标题/说明**必须标为不可信内容**；属性转义解决格式，**不解决语义注入** |
| **防越权读取** | 公共 HTTPS 模式需限制 **scheme/重定向/内网回环地址/响应大小/超时**；跨域读取**不能自动带 Flops token 或用户 cookie** |
| **权限分离** | "插入引用" / "读取该资源" / "发送聊天" / "执行写操作" **要分开**；⚠️ **注意现有 `scope="*"` 会覆盖未来 API**——新方法若直接沿用，**既有全部授权站点自动获得新能力** |
| **时效语义** | 区分**快照**与**实时指针**，显示捕获时间/版本；撤销实时访问**不能承诺撤回已进入别的对话的快照** |

---

## 8. 文档差异（需修正）

| 文档 | 情况 |
|---|---|
| `flops-refs-server-patch.md` | 自己已标为历史补丁，**旧路径不能当现状** |
| `flops-ref-gen-server-patch.md` | 描述的是 `g7:2` 形式的 **DOM 采样编号**，与消息 FlowRef **是两套机制** |
| `docs/FLOPS-REFS.md` 的 15 种清单 | **缺 2 种对话 kind，现应为 17 种** |
| 同文档跨对话章节 | 仍写"阶段 1 不新增"，**已落后** |
| `cobrowser-web-api.md` | "只提供 showDocument"**与当前一致**；但来源校验实际用 `req.referrer`，**非注释所述 Origin 头** |

---

## 9. 关键文件索引

| 主题 | 入口 |
|---|---|
| 普通 Ref 入站/kind 语义/模型投影 | `backend/agent/conversation_system/message_normalize.py:336` |
| 对话 Ref 严格协议及 resolver | `.../conversation_refs.py:36` |
| 对话读取授权 | `.../conversation_grants.py:69` |
| Ref 加密写入边界 | `.../message_crypto.py:100` |
| 共享插入生命周期 | `FlopsWeb/src/flops-chat-ui/useComposerReferences.js:5` |
| 历史显示与点击 | `FlopsWeb/src/flops-chat-ui/UserMessageContent.jsx:42` |
| Mobile 数据及序列化 | `FlopsMobile/src/chat/flopsRefs.ts:23` |
| 本次扩展的公开 API 与安全入口 | `FlopsDesktop/main/browserView.js:4695`、`:5295` |
