# `flops_refs` 资源引用契约

聊天 composer 里以 inline pill 形式 @ 引用一份资源（FlowDoc、文件、任务、网页、Git 或终端资源），
前端发送时把这批结构化引用作为请求体**顶层** `flops_refs` 字段一起 POST，后端在运行态写进 user 消息的
`metadata.flops_refs`（加密对话落库为 `metadata.flops_refs_ciphertext`，见 §16），并在该 user 之后**紧跟一条 `isMeta=True` 的 user** 把"指针/摘录 + 重新阅读提示"投影给 LLM。

历史回看时，user 气泡按 `metadata.flops_refs[*].mention_text` 在文本里 substring 替换为只读 pill；
composer 里则是 Slate 自定义 inline-void 节点。视觉两端完全一致。

> 本文描述「设计事实」。若实现与本文不符，以后端 `backend/agent/conversation_system/message_normalize.py`、`session_ops.py`、`message_crypto.py`，
> 以及 `FlopsWeb/src/components/MiniSlateComposer.jsx` /
> `FlopsWeb/src/pages/Chat.jsx` / `FlopsWeb/src/flops-chat-ui/UserMessageContent.jsx` /
> `FlopsWeb/src/flowdoc-editor-core/Editor.jsx` 为准，并请同步更新本文。

---

## 1. 设计目标

1. **结构化、不靠 system prompt 教学**：模型不需要从 system prompt 里学"如何理解 @某文档"，所有引用都通过结构化 isMeta 提示给出。
2. **统一管线，多种资源**：FlowDoc 全文、FlowDoc 选区、本地文件全文 / 行段、URL 走同一份契约；前后端都不需要为新增 kind 大改。
3. **不炸上下文**：「指针 vs 摘录」二元区分——`content_md` 为空就是 pointer，模型按需自取；非空就是 excerpt，已截取片段直接嵌进 isMeta。
4. **一切都可截断 / 持久化**：`flops_refs` 既写 `metadata` 用于回放，也以 `isMeta=True` user 形式参与 LLM 上下文窗口；两处都进白名单避免被通用 metadata 投影逻辑重复渲染。
5. **与 `flops_attachment` 平行**：两者都是 sidecar；`flops_attachment` 走伪 multimodal `content[]` part，`flops_refs` 走顶层独立字段。前端 / 后端逻辑完全分离，互不侵入。

---

## 2. 数据模型

一条 ref 在「请求体」「`metadata`」「isMeta 投影」三处共用同一组字段：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `key` | str | ✅ | 稳定去重键。同一 composer 里同 key 的 ref 不会重复插入；编辑重生成时随请求替换整组引用 |
| `kind` | str | ✅ | 资源类型。当前枚举见 §8；只决定**重新阅读提示**走哪个工具，不决定 pointer/excerpt 模式 |
| `title` | str | ✅ | 完整可读标题（不截断）。pill 鼠标悬停 / isMeta 文案里出现 |
| `content_md` | str | — | 摘录正文 Markdown。空串或缺失即 pointer 模式 |
| `char_count` | int | — | 摘录字数；缺省取 `len(content_md)` |
| `captured_at` | int | — | 引用捕获时间（unix 秒）；前端不传时后端兜底为 0 |
| `source` | dict | — | 资源定位字段，每个 kind 自定义（见 §8） |
| `mention_text` | str | — | 用户在正文里看到的 inline 文字（如 `@项目立项 (12-34)`）。空则后端投影时用「未提及」描述 |

后端 `_extract_flops_refs_from_request_body` 做宽容解析：
- 缺 `key` / `kind` / `title` 的条目**直接丢弃**（不抛错）；
- `raw` 不是数组：返回 `[]`；
- `content_md` 不是字符串：视为空（即 pointer）；
- `source` 不是 dict：用 `{}`；
- `char_count` / `captured_at` 异常：兜底；
- 不强校验 `kind` 是否在已知枚举里，未知 kind 在 §7 投影时会拿到「资源」这个通用类型标签。

---

## 3. 端到端数据流

```
[user] 在 composer 里点附件菜单 / Cowriter 选区 → 触发 callback
   ↓
[Web]  Chat.jsx insertRefIntoComposer(refData)
       - 计算 mention（@{titleShort} (12-34) / @{titleShort} / 自定义）
       - refDataByKeyRef.current.set(key, fullRecord)
       - composerRef.current.insertRefPill({ key, mention_text, title, content_md })
   ↓
[Web]  MiniSlateComposer 在光标处插入一个 inline-void ref-pill node
       editor.children: [{ paragraph, children: [..., { type:'ref-pill', refKey, mention, title }, ...] }]
   ↓
[user] 输入余下文字 → 按 Enter 发送
   ↓
[Web]  sendMessage()
       - editorText = composerRef.current.getText()  // 文本里 ref-pill 还原为 mention_text
       - editorRefKeys = composerRef.current.getRefKeys()
       - refsSnapshot = editorRefKeys.map(k => refDataByKeyRef.current.get(k)).filter(Boolean)
       - POST /chat_v2 body: { message: userMessage, flops_refs: refsSnapshot }
   ↓
[Web]  optimistic 把 user 气泡塞进 messages，metadata: { flops_refs: refsSnapshot }
       → UserMessageContent 立刻渲染 inline pill（不必等服务端返回）
   ↓
[server] server.py::chat_stream → request_intent → session_ops.append_user_message
       - request_intent 提取 refs，session_ops 从 req.refs 取 flops_refs_meta
       - user_message.metadata["flops_refs"] = flops_refs_meta
       - messages.append(user_message)
       - if flops_refs_meta:
             messages.append({ role:'user', isMeta:True,
                               content: _format_flops_refs_is_meta_content(flops_refs_meta) })
   ↓
[LLM]  上下文里看到一条 isMeta user，分两段："指针段" + "摘录段"，详见 §7
   ↓
[server] 后续轮次 / regenerate / truncate / context window 压缩：
       - metadata.flops_refs 及密文/解密错误在三条入口共用的 metadata 格式化函数里被排除，不会被作为通用系统行重复渲染
       - isMeta user 在 _extend_slice_include_following_is_meta_user 里跟在原 user 之后保留
```

---

## 4. 前端 — Composer（MiniSlateComposer.jsx）

### 4.1 节点模型

Slate 编辑器值结构：
```js
[
  { type: 'paragraph', children: [
    // 至多一个 skill-pill（仅出现在第一段第 0 位，对应 /slug 技能）
    { type: 'skill-pill', slug: 'paper-digest', children: [{ text: '' }] }?,
    // 任意位置可插入 ref-pill
    { text: '帮我对比一下 ' },
    { type: 'ref-pill', refKey: '...', mention: '@项目立项 (12-34)',
      title: '项目立项 (12-34)', isPointer: false, children: [{ text: '' }] },
    { text: ' 和 ' },
    { type: 'ref-pill', ...另一个 },
    { text: ' 的差异' },
  ]},
]
```

两类 inline-void 都通过 `withInlinesAndVoids(editor)` 注册：`isInline / isVoid / isElementReadOnly / markableVoid` 全 true。
Backspace 删 pill 走 Slate 原生行为，不需要特别处理。

### 4.2 imperative API

`MiniSlateComposer` 通过 `forwardRef` + `useImperativeHandle` 暴露：

| 方法 | 说明 |
|------|------|
| `focus()` | 聚焦编辑器 |
| `isEmpty()` | 没有任何文本和 pill |
| `getText()` | 文本提取：text 节点拼接；ref-pill emit `mention`；skill-pill emit `/{slug}\n`；段落用 `\n` 分隔 |
| `getRefKeys()` | 按文档顺序返回所有 ref-pill 的 refKey（首次出现去重） |
| `getSkillSlug()` | 取首段第一个 skill-pill 的 slug，无则 null |
| `clear()` | 清空所有节点回到 EMPTY_VALUE，光标回到开头 |
| `insertRefPill(refData)` | 在当前光标处插入一个 ref-pill；同 refKey 已存在则 no-op |
| `removeRefByKey(key)` | 反向收集后删除（避免路径位移） |
| `insertSkillPillFromSlash(slug)` | 删掉首段开头匹配 `/[^\s]*` 的文本前缀，再在 [0,0] 插入 skill-pill；已有则替换 slug |
| `clearSkillPill()` | 删掉首段第一个 skill-pill |

### 4.3 onChange 协议

每次 Slate 值变化都会触发 `onChange({ text, skillSlug, refKeys, isMultiline, isEmpty })`。Parent 缓存到 `composerSnapshot`
驱动 UI 谓词（send 按钮 disabled、stacked 多行布局、slash 菜单触发）。

`isMultiline` 由 `measureIsMultiline(editableContainerEl)` 测得（`scrollHeight - padding > lineHeight * 1.48`）。

### 4.4 Mention 截断（`truncateMentionTitle`）

`Chat.jsx` 中：

```js
const MENTION_TITLE_MAX_VISUAL_WIDTH = 16; // CJK = 2, 其它 = 1
truncateMentionTitle(title) → 超出末尾加 '…'
```

`title` 字段在 metadata 里**永远是完整标题**；只有 `mention_text` 走截断。

### 4.5 行号区间格式（`formatMentionLineRange`）

```
单行：  (12)
跨行：  (12-34)
缺失：  ''        // 走 ·摘录 兜底
```

行号语义见 §9。

---

## 5. 前端 — 历史气泡（flops-chat-ui/UserMessageContent.jsx）

### 5.1 渲染管线

```
user message {
  content: '帮我对比 @项目立项 (12-34) 和 @项目立项 (56) 的差异',
  metadata: { flops_refs: [...] }
}
   ↓
inlineRefPillsInText(text, refs)
   - 按 mention_text 长度降序排序，长串优先匹配（避免「@A」吃掉「@AB」前缀）
   - 拼一个 alternation 正则：/(@项目立项 \(12-34\)|@项目立项 \(56\))/g
   - 每个命中替换为 <RefPill refData={...} />
   ↓
渲染 React 节点流：[text, <RefPill/>, text, <RefPill/>, text]
```

容错：`mention_text` 在文本里找不到时**安静跳过**（用户编辑过气泡内容、或后端 mention 与前端不一致）。

### 5.2 RefPill 显示规则

```
label = (refData.mention_text 去 @ 前缀) || refData.title || '(未命名)'
title 属性（hover）= '{完整 title} · {副标}'
副标：pointer → '按需阅读'，excerpt → '{N} 字'
图标：local_file → 📁，url → 🔗，其它（FlowDoc 等） → 📄
```

显示 label 与 composer pill 一致，不带 `@` 前缀。

---

## 6. 后端 — 请求体提取与 metadata 写入

### 6.1 入口

`/api/conversations/{conversation_id}/chat_v2`（POST）的 `server.py::chat_stream` 是路由入口。
`request_intent.py` 调用 `message_normalize.py::_extract_flops_refs_from_request_body`，
`session_ops.py::append_user_message` 构建消息及 isMeta；下例为该数据流的简写：

```python
flops_refs_meta = _extract_flops_refs_from_request_body(request)
# ...
user_message = {
    "role": "user",
    "content": message,
    "metadata": _umeta,
}
if flops_refs_meta:
    _umeta["flops_refs"] = flops_refs_meta

messages.append(user_message)

if flops_refs_meta:
    messages.append({
        "role": "user",
        "isMeta": True,
        "content": _format_flops_refs_is_meta_content(flops_refs_meta),
    })
```

### 6.2 Metadata 白名单（避免双投影）

通用 metadata → system 行 投影逻辑会把 `metadata` 上未识别 key 拼成 `key=value` 形式给模型看。
为了让 Ref **只**走自己的 isMeta 投影，下列三条入口共用
`backend/agent/conversation_system/message_metadata.py::format_message_metadata`：

- 在线模型：`message_normalize.py::format_message_metadata`（重新导出公共函数）；
- 压缩估算/投影：`compress.py::_default_format_metadata`；
- 管理导出：`backend/subsystems/admin_system/api.py::_format_message_metadata_for_llm_export`。

公共函数跳过 `flops_refs`、`flops_attachments`、所有 `*_ciphertext` 字段及
`flops_refs_decryption_error`，保留时间、设备和其它原有操作字段的格式。

### 6.3 Regenerate 路径

`_apply_regenerate_user_message_replace(messages, ..., flops_refs_meta, ...)` 在替换 user 正文时同步：
- 非空 → 调用 `replace_message_flops_refs`，移旧密文、设置新数组，并重建 isMeta；
- 为空 → 调用 `clear_message_flops_refs`，显式设置 `[]`、移旧密文并删除原有 isMeta；加密对话保存加密空数组；
- 解密失败或 Ref 尚未解锁 → 拒绝编辑，在截断历史和替换正文之前报错。

### 6.4 截断与上下文压缩

`_extend_slice_include_following_is_meta_user` 在按 user 索引截断历史时，会把紧跟在该条 user 之后的所有 isMeta user
**一并保留**——这意味着 flops_refs 投影不会与 user 正文割裂。

---

## 7. 后端 — isMeta 投影（`_format_flops_refs_is_meta_content`）

### 7.1 整体结构

```
[系统元信息 · 非用户原话] 本轮用户在聊天中插入了以下资源引用。

【指向资源（用户希望你按需用工具阅读，未直接附带正文）】
1. {label}「{title}」（用户在正文中以 `{mention}` 提及） — 如需阅读用 {hint}
2. ...

【附带片段（用户已截取；如需周边上下文请用对应工具继续读取）】

<flops_ref kind="..." key="..." title="..." char_count="..." mention="..." doc_id="..." line_start="..." line_end="..." begin>
{content_md 原文}
</flops_ref>
（如需最新版/扩展上下文：{hint}）

<flops_ref ...>
...
</flops_ref>
（如需最新版/扩展上下文：...）
```

两段都按需省略：没有 pointer 就不出现指针段；没有 excerpt 就不出现摘录段。

### 7.2 指针段 vs 摘录段

判断依据**不是** kind，而是 `content_md` 是否非空字符串：

```python
pointers = [r for r in refs if not (isinstance(r.get("content_md"), str) and r["content_md"])]
excerpts = [r for r in refs if isinstance(r.get("content_md"), str) and r["content_md"]]
```

这样未来加新 kind 不必同步改"哪些 kind 算 pointer"枚举——前端决定 content_md 是否要灌正文，后端被动投影。

### 7.3 重新阅读提示（`_flops_ref_refetch_hint`）

按 kind 给出一行可执行的工具调用提示，模型可以照抄：

| kind | hint 示例 |
|------|----------|
| `flowdoc_full` / `flowdoc_selection` | `doc_read(doc_id="xxx")` |
| `local_file_full` | `local_read_file(path="xxx")` |
| `local_file_lines` | `local_read_file(path="xxx", line_start=12, line_end=34)` |
| `url_full` | `fetch_url(url="xxx")` |
| 未知 kind / source 缺字段 | `''`（不出 hint） |

> 注：当前不存在 `read_doc_lines` 工具。`flowdoc_selection` 摘录段的 `<flops_ref>` 标签自带 `line_start` / `line_end` 属性，
> 模型读到行号后若想要扩展上下文，只能 `doc_read(doc_id=...)` 取全文然后自行定位行段。

### 7.4 摘录段 `<flops_ref>` 标签属性

`_flops_ref_excerpt_attrs(r)` 拼接如下属性：

```
kind="..."   key="..."   title="..."   char_count="..."
mention="..."   (有则带)
doc_id / host_doc_id / host_title / path / line_start / line_end / device_id / url
以及任务、Git、终端、浏览器对应的非空 source 字段（完整名单见 message_normalize.py）
```

故意采用 XML-like 标签而非 JSON：模型阅读 XML 模式更稳，正文里出现 `}`/`{` 也不会破坏结构。

---

## 8. 引用类型（kind）枚举

以下是当前投影明确识别的 **15 种** kind。「定位字段」描述重新读取所需信息；请求提取器
并不据此强校验 source，也不拒绝未知 kind。历史 `local_path` 等记录仍应无损保留。

| kind | source 定位字段 | 常见补充字段 | 重新阅读方式 |
|---|---|---|---|
| `flowdoc_full` | `doc_id` | `host_doc_id`, `host_title` | `doc_read(doc_id=...)` |
| `flowdoc_selection` | `doc_id` | `line_start`, `line_end`, `host_doc_id`, `host_title` | `doc_read(doc_id=...)`，按摘录定位 |
| `local_file_full` | `path` | `device_id` | `local_read_file(path=..., device_id=...)` |
| `local_file_lines` | `path`, `line_start`, `line_end` | `device_id` | `local_read_file` 指定行段 |
| `local_dir` | `path` | `device_id` | `local_list_files` |
| `flowtask_task` | `project_id`, `task_id` | — | `show_task_tree_in_project`，按任务 ID 定位 |
| `flowtask_subtree` | `project_id`, `task_id` | `task_count` | 同上，引用任务子树 |
| `url_full` | `url` | `content_type` | `fetch_url` |
| `browser_tab_full` | `window_id` | `device_id`, `executor_id`, `url` | `local_browser_read`，身份是窗口而非 URL |
| `browser_tab_selection` | `window_id` | 上述字段及 `scroll_ratio` | `local_browser_read`，结合摘录定位 |
| `git_commit` | `repo_path`, `sha` | `device_id`, `repo_name`, `short_sha` | `local_exec_command` 执行 `git show` |
| `git_commit_file` | `repo_path`, `sha`, `rel_path` | `device_id`, `repo_name`, `short_sha` | `git show ... -- path` |
| `git_working_file` | `repo_path`, `rel_path` | `device_id`, `staged`, `git_status` | `git diff [--cached] -- path` |
| `shell_selection` | 可追溯时 `term_id` | `device_id`, `term_name`, `cwd`, `anchor_sha256`, `anchor_nth_from_end` | `local_terminal_read`；无 term_id 时仅快照 |
| `shell_session` | `term_id` | `device_id`, `term_name`, `cwd` | `local_terminal_list` / `local_terminal_read` |

本地文件路由使用 `device_id`；浏览器 source 仍兼容历史 `executor_id`，并可从 `window_id`
推断设备，不能机械删除这个兼容字段。FlowDoc、本地文件/目录、任务、浏览器、Git 和终端已有
对应产品入口；各端能力并不完全相同，不能再按「只有两种 FlowDoc 入口」理解。

---

## 9. 行号语义（`flowdoc_selection`）

- **行号 = 「全文 MD」的 1-indexed 行号**：用 `slateNodesToMarkdown(editor.children)` 全文转 MD 后做 substring 命中得到精确起始行。
- **命中不到时按 Slate 顶层块索引兜底**：取选区起点的 `path[0]`，对前面的所有顶层块各自 `slateNodesToMarkdown` 累加行数 +1 作为 `lineStart`，`lineEnd = lineStart + selectionMd 行数 - 1`。块级精度，仍可用。
- **完全失败时 `lineStart` / `lineEnd` 为 null**，前端 mention 退化为 `@{titleShort}·摘录`。
- **文档编辑后行号会漂移**——与 Cursor 的行号一样的语义。用户对此心智成熟。
- **mention 里的 `(12-34)` 仅作显示**，模型读取的权威行号是 `<flops_ref>` 标签上的 `line_start` / `line_end` 属性（来自 `source.line_start` / `source.line_end`）。
- 计算位置：`flowdoc-editor-core/Editor.jsx` 的「引用到聊天」按钮 `onMouseDown`，回调入参带 `lineStart` / `lineEnd`。

---

## 10. Pointer vs Excerpt

| | Pointer | Excerpt |
|---|---------|---------|
| `content_md` | 空 / 缺失 | 非空 |
| 投影段 | 指针段（仅元信息） | 摘录段（`<flops_ref>` 标签 + 正文） |
| 上下文成本 | 极低（一行人话 + hint） | 等于 `char_count` |
| 模型行为 | 按需调对应 read 工具 | 直接读片段；如需周边再调工具 |
| 典型用例 | `flowdoc_full`, `local_file_full`, `url_full` | `flowdoc_selection`, `local_file_lines` |

> **核心原则**：「@全文档」≠「把整篇塞给模型」。引用全文表示"用户希望你了解这份文档"，
> 接下来该不该 / 怎么读由模型自己用工具决定。这个区分让 `flops_refs` 不会无脑炸 token。

---

## 11. 去重与稳定 key

- 同 `key` 的 ref 在 composer 里**不会重复插入**（`MiniSlateComposer.insertRefPillAtSelection` 内部 dedupe）；前端 `refDataByKeyRef` 的 `Map.set` 也按 key 覆盖。
- key 设计每种 kind 自定，但要保证「相同选区/相同文件相同行段」key 一致：

```
flowdoc_full         → flowdoc_full:{doc_id}
flowdoc_selection    → flowdoc_selection:{doc_id}{@host_doc_id?}:{lineRange|noLine}:{md.length}:{first 24 chars}
local_file_full      → local_file_full:{device_id?}:{path}
local_file_lines     → local_file_lines:{device_id?}:{path}:{line_start}-{line_end}
url_full             → url_full:{url}                                              （契约草案）
```

「同文档不同行段 → key 不同 → 各自一份」是设计：用户选了两段不同的文字应当有两个 pill 与两条 isMeta 摘录。

---

## 12. 与 `flops_attachment` 的对比

|  | `flops_attachment` | `flops_refs` |
|---|--------------------|--------------|
| 传输位置 | user message `content[]` 里一条伪 multimodal part `{ type: 'flops_attachment', ... }` | 请求体顶层独立字段 `flops_refs: [...]` |
| 持久化 | `metadata.flops_attachments`（附件加密待后续阶段） | 加密对话为 `metadata.flops_refs_ciphertext`；明文对话仍为 `metadata.flops_refs` |
| isMeta 投影 | `_format_flops_attachment_is_meta_content` | `_format_flops_refs_is_meta_content` |
| 主要用途 | 聊天附件（用户上传的图片以外的文件，已上传 COS 拿到 URL） | 资源引用（指针 / 摘录） |
| 模型 multimodal 视野 | 不会被当 multimodal part 解析，但占住 content 里一个槽位 | 完全不在 content 里出现 |
| metadata 双投影排除 | ✅（三条入口共用公共格式化函数） | ✅（含密文及解密错误） |
| 跟在 user 后保留 | ✅（`_extend_slice_include_following_is_meta_user`） | ✅（同函数） |

设计选择"为什么 `flops_refs` 不复用 `flops_attachment` 那条路径"：
1. 引用与附件语义不同：附件是"用户传文件给你"，引用是"用户指着既有资源"，混在 `content[]` 会让消息结构混乱。
2. multimodal part 通道有歧义风险（个别模型供应商可能把不认识的 part 拒绝或转义）；顶层字段更确定。
3. 顶层字段方便未来扩展（例如 batch 重新阅读、引用关系图）。

---

## 13. 当前已知妥协 & 未实现

### 已知妥协

- **行号会漂移**：FlowDoc 文档编辑后，旧消息里的 `(12-34)` 不再对应原片段。与 Cursor 同语义。
- **行号兜底显示退化**：`slateNodesToMarkdown` substring 找不到时，pill 显示成 `@{titleShort}·摘录`，同文档多段会撞文字（key 仍唯一）。
- **Ref 不从普通 @ 文本推断**：历史编辑器从消息 hydrate pill，发送时提交结构化 `flops_refs`；只手写 `@xxx` 不会自动生成 Ref。
- **同 key 只算一条**：用户连续两次选了完全相同的片段会被去重；语义合理（同一片段没必要引两次）。

### 未实现的入口（后端契约已就位）

- `url_full`：URL 引用。需要 composer 里识别粘贴的 URL 并提议「以引用方式插入」。
- `read_doc_lines` 工具：`flowdoc_selection` 提供了 `line_start` / `line_end`，但模型现在只能 `doc_read` 取全文再自己定位，效率不高。

### 桌面端

- 桌面端**唯一发送入口**是 `ChatConversationPanel`（B1 重构后欢迎页 = `panelId=""` 的同一组件实例，不再有 `AppStreamMirror` 镜像，也不在 `index.js` 顶层做发送 / 流式 / 消息状态）。`flops_refs` 与 Web 一致：**`MiniSlateComposer` 内联 ref-pill / skill-pill**，附件菜单 → FlowDoc 全文指针；Cowriter 选区 → `flowdoc_selection` 摘录。父级 `refDataByKeyRef`（`Map`）按编辑器 `getRefKeys()` 顺序在发送时组装 POST 顶层 `flops_refs`。
  - 每个 `ChatConversationPanel` 实例自带 `composerRef` + `refDataByKeyRef`（发送后 `composerRef.clear()` 并换空 `Map`）。欢迎页面板 `panelId=""`，发送首条消息后 server SSE 第一帧塞 `conversation_id`，由 panel 内 `assignedCidRef` 接管并通过 `onConversationCreated` 上拋；`index.js` 把它登记成 `welcomeAdoptedCid`，`ChatTab` 的 panel map 跳过该 cid，欢迎槽位继续渲染（直到 tab 被关闭才换 key 重挂载）。
  - 发送时请求体经本地 Core `POST /core/chat/stream` 代理，**顶层附带 `flops_refs`**（与 Web 一致）。欢迎页发送时同时附带 `bound_agent_id`、不带 `conversation_id`；之后转入正常会话路径。
- **历史 / 对话信息浮层是 overlay**（`.chat-tab-overlay`），覆盖 `chat-tab-layout` 之上。下方 `ChatConversationPanel` 实例不会被卸载，欢迎页在浮层关闭后**草稿与内联 ref 都会保留**（B1 修复了原"开关历史下拉就丢草稿"的回归）。
- 桌面已引入与 Web 同源的 `FlopsDesktop/src/components/MiniSlateComposer.jsx`；历史气泡仍按 `metadata.flops_refs` + `mention_text` 渲染 inline pill。**Web 的 `/` 技能 slash 菜单**尚未搬到桌面（若在编辑器中手打 `/slug` 仍会进正文；需要与 Web 完全一致的快捷菜单可后续接入 `insertSkillPillFromSlash`）。
- 历史 user 气泡：`flops-chat-ui/UserMessageContent.jsx` 与 Web 对齐，inline pill 正常。

---

## 14. 源码索引

| 位置 | 作用 |
|------|------|
| `backend/agent/conversation_system/message_normalize.py::FLOPS_REFS_FIELD` | 顶层字段名常量 `"flops_refs"` |
| `backend/agent/conversation_system/message_normalize.py::_extract_flops_refs_from_request_body` | 从请求体取 `flops_refs`，宽容解析 |
| `backend/agent/conversation_system/message_normalize.py::_flops_ref_kind_label` | kind → 人话短标签（"FlowDoc 文档" / "本地文件" / ...） |
| `backend/agent/conversation_system/message_normalize.py::_flops_ref_refetch_hint` | kind + source → 重新阅读工具调用提示字符串 |
| `backend/agent/conversation_system/message_normalize.py::_flops_ref_excerpt_attrs` | 摘录段 `<flops_ref>` 标签属性串拼接 |
| `backend/agent/conversation_system/message_normalize.py::_format_flops_refs_is_meta_content` | 整体 isMeta 投影渲染（指针段 + 摘录段） |
| `backend/agent/conversation_system/message_normalize.py::_apply_regenerate_user_message_replace` | regenerate 时同步 metadata.flops_refs 与 isMeta |
| `backend/agent/conversation_system/message_metadata.py::format_message_metadata` | 在线模型、压缩和管理导出的公共 metadata 投影 |
| `backend/agent/conversation_system/message_crypto.py` | Ref 字段加解密、显式替换/清空、解密错误与密文保留 |
| `backend/agent/conversation_system/session_ops.py::append_user_message` | 从 req.refs 构建用户消息和伴随 isMeta |
| `backend/agent/conversation_system/message_normalize.py::_extend_slice_include_following_is_meta_user` | 截断时把跟在 user 后的所有 isMeta user 一并保留 |
| `server.py::chat_stream`（`/api/conversations/{cid}/chat_v2` 端点） | 调用上述函数的总入口 |
| `FlopsWeb/src/components/MiniSlateComposer.jsx` | Slate 富文本 composer；inline-void ref-pill / skill-pill 节点 |
| `FlopsWeb/src/pages/Chat.jsx::insertRefIntoComposer` | 插入 ref pill 的统一入口；登记 `refDataByKeyRef` |
| `FlopsWeb/src/pages/Chat.jsx::insertFlowDocReferenceInComposer` | 附件菜单 → FlowDoc 全文引用 |
| `FlopsWeb/src/pages/Chat.jsx::handlePickSelectionAsChatRef` | Cowriter 选区 → flowdoc_selection 摘录引用 |
| `FlopsWeb/src/pages/Chat.jsx::truncateMentionTitle` | mention 标题视觉宽度截断 |
| `FlopsWeb/src/pages/Chat.jsx::formatMentionLineRange` | `(12)` / `(12-34)` 行号后缀 |
| `FlopsWeb/src/pages/Chat.jsx::sendMessage` | 发送时按 editor 的 refKeys 顺序回填完整 RefData → POST 顶层 `flops_refs` |
| `FlopsWeb/src/flowdoc-editor-core/Editor.jsx`（「引用到聊天」按钮处） | 选区 → MD + 行号区间计算 → 触发 `onPickSelectionAsChatRef` 回调 |
| `FlopsWeb/src/flowdoc-editor-core/markdown.js::slateNodesToMarkdown` | Slate → Markdown 转换；行号计算的基础 |
| `FlopsWeb/src/flops-chat-ui/UserMessageContent.jsx::RefPill` | 历史气泡里只读 inline pill |
| `FlopsWeb/src/flops-chat-ui/UserMessageContent.jsx::inlineRefPillsInText` | 按 mention_text substring 在 user 正文里替换为 pill |
| `FlopsWeb/src/components/CowriterDocPane.jsx` | 把 `onPickSelectionAsChatRef` 透传给 `RichEditor` |
| `FlopsDesktop/src/components/MiniSlateComposer.jsx` | 与 Web 同源的 Slate composer；内联 ref-pill / skill-pill |
| `FlopsDesktop/src/components/DesktopChatComposerPill.jsx` | 桌面唯一发送 form + pill：attach、加号菜单、`MiniSlateComposer`、send/stop（B1 后只有 `ChatConversationPanel` 消费） |
| `FlopsDesktop/src/components/ComposerRefChipRow.jsx` | 遗留：此前 textarea + 上方 chip 行使用；Slate 内联 pill 后面板不再渲染 |
| `FlopsDesktop/src/utils/useComposerRefs.js` | 遗留：textarea + chip 行时代的 refs 状态机；`ChatConversationPanel` 已改为 `refDataByKeyRef` + `insertRefIntoComposer` |
| `FlopsDesktop/src/components/ChatTab.jsx` | 渲染欢迎槽位 `<ChatConversationPanel panelId={welcomeAdoptedCid \|\| ""} isWelcomeChrome />` + 普通 conversation 列表；历史/对话信息以 `.chat-tab-overlay` 叠在 layout 之上，下方 panel 不卸载（欢迎页草稿不丢） |
| `FlopsDesktop/src/components/ChatConversationPanel.jsx` | 桌面唯一发送/流式入口：`insertRefIntoComposer` / `getText`+`getRefKeys` 发送；`panelId=""` 时跳过 boot；`assignedCidRef` + `onConversationCreated`；unmount 时 abort stream |
| `FlopsDesktop/src/index.js`（`welcomeAdoptedCid` / `welcomeSlotInstance` / `handleWelcomeConversationCreated`） | 接住欢迎面板 mint 出来的新 cid，登记到 conversationList（让 `ChatTab` 在 panel map 里跳过、由欢迎槽位继续渲染）；用户关闭该 cid 时 bump `welcomeSlotInstance` 让欢迎槽位换 key 重挂载（清干净 React state）。已无顶层 `handleSendMessage` / `handleRegenerate` / streaming 状态 |
| `FlopsDesktop/src/utils/chatRefs.js` | 桌面 mention 截断与行号后缀（与 Web 字段语义对齐） |
| `FlopsDesktop/python_core/client/remote.py::iter_chat_events` | 向 `chat_v2` 写入 `flops_refs`；regenerate 且带 `message` 时写入 `message` |
| `FlopsDesktop/python_core/shared/service/runtime_service.py::prepare_chat_stream` | 从 Core payload 取 `flops_refs` 并传入 `iter_chat_events`；允许仅 ref、无正文发送 |

---

## 15. 使用建议（写给 agent prompt / 技能作者）

- 不要在 system prompt 里教模型"什么是 @xxx"——`flops_refs` 的 isMeta 投影会自带说明，重复反而会冲突。
- 阅读 `<flops_ref>` 标签时优先看 `kind` + source 字段（`doc_id` / `path` / `line_start` / `line_end`），不要从 `mention` 字符串解析 doc_id。
- 摘录段的 `content_md` 已经是用户截取的范围，**不要**仅凭这一段就给重大改写决策；需要前后文请按 hint 调相应工具。
- 指针段（pointer）是用户**期望你了解**这份资源的明确信号；在动手做改动前**至少**调一次对应 read 工具拿到当前正文（不能凭历史 read 结果或记忆）。
- 如果用户消息正文与 `<flops_ref>` 内容自相矛盾，**以正文为准**，把片段当作"用户当时引用的版本"参考。

---

## 16. 加密存储

### 16.1 边界与格式

Ref 是用户消息内容的一部分，不能因位于 metadata 而被当作纯路由字段。加密对话使用所属
对话的 `K_conv` 对 **整个 `flops_refs` JSON 数组**做 AES-256-GCM 加密，沿用现有信封
`base64(nonce || ciphertext || tag)`，每次新加密生成独立 nonce。

存储位置为 `metadata.flops_refs_ciphertext`，同一存储记录删除明文 `metadata.flops_refs`。
`key`、`kind`、`title`、`content_md`、`source`、`mention_text`、`char_count`、`captured_at`
及未来扩展字段全部进入密文。尤其不能留下 key：现有选区 key 含正文前缀，文件 key 含路径
与设备信息；source 也可能包含标题、URL 和对象关联。

```json
{
  "role": "user",
  "content_ciphertext": "...",
  "metadata": {
    "timestamp": "...",
    "device_id": "...",
    "flops_refs_ciphertext": "..."
  }
}
```

不整体加密 metadata；时间、设备和其它现有操作字段保持原契约。SQLite 的 `metadata_json`
直接保存嵌套密文，不新增顶层 Ref 列。密文长度和字段是否存在仍然可见。

本规则沿用「加密对话 / 明文对话」边界：明文对话没有 K_conv，仍按明文保存；所谓
「写入新格式」指**启用写入后**加密对话经过加密保存入口的写入，不等于将全部历史消息自动升级。
阶段 2 的 `FLOPS_REFS_ENCRYPTION_WRITES_ENABLED=False`，新消息仍保留旧明文 Ref，
正文等原有加密字段不变。这是读端先部署的过渡状态，不代表已经消除旧明文泄漏。
附件元数据及 COS 文件字节的加密属于后续阶段，不能从本章推导出附件已经加密。

### 16.2 加解密责任与版本配合

| 路径 | 责任 |
|---|---|
| 服务端 save | 产品层 `message_crypto.encrypt_message_for_storage` 使用本次授权的 K_conv 加密 |
| 服务端授权读取 | `decrypt_message_for_use` 恢复 `metadata.flops_refs`，供上下文、编辑和 fork 使用 |
| 普通 GET | 无 K_conv 时返回密文，不因兼容旧客户端而自动解密 |
| Web | `flops-chat-ui/crypto/conv.js` 本机解密后交给 UI；阶段 2 已实现，需发布 Web |
| Desktop / CLI | Python Core `client/srp_client.py` 解密，renderer 接收明文视图（需升级 Core） |
| Mobile | `src/lib/srp.ts` 本机解密；GET、分页、队列及 SSE 已接入，需发布客户端并完成设备验收 |

解密后的 UI 契约仍为 `metadata.flops_refs`，历史 pill 按原始 `mention_text` 匹配，编辑器
hydrate、分页、待发/穿插、重发及分支回放使用同一明文形状。fork 使用父 K_conv 解密后，
再以子 K_conv 加密；不能原样复制父 Ref 密文。框架的通用字段原语不承载 Flops 字段名。

阶段 1 实现服务端，阶段 2 先补读端；均不包含数据迁移。**服务端实现完成不代表可以独立
切换线上格式**：正式发布先让读端支持新旧格式，建立旧客户端写操作门禁，再启用新写入，
最后迁移。旧客户端无法完整重建新密文 Ref 的 pill，不应静默编辑、清空或重发。

阶段 2 的具体读取链路：

- Core（Desktop / CLI 共用）：SRP 登录取得的 `K_user` 在本地 session 中为
  `k_user_base64`；先查进程内 K_conv 缓存，未命中则解 `k_conv_blob`，加密子对话沿现有
  父 metadata 密钥链解析。`get_conversation`、历史分页和 `get_send_queue` 调用
  `decrypt_message_local`，把明文 refs 交给 renderer/CLI；无需向服务端 keystash 索取明文。
- Web：`Chat.jsx` 从现有登录态 `flops_kUser` 取得 K_user；共享
  `decryptIncomingConvIfNeeded` 解析缓存/blob/父密钥，再由 `decryptMessageLocal` 解消息。
  普通 GET、分页和待发队列复用此入口；不增加服务端 GET 解密下发的依赖。
- Mobile：沿用 AsyncStorage 中的 K_user 和现有 K_conv 缓存/blob/父密钥链。
  `decryptMessageLocal` 优先使用 RN 原生 AES-GCM，JS 实现兜底；API、历史转换和队列
  保留 refs 或原密文/错误状态。历史及穿插 pill、编辑/复制/重生成保护、显式空数组提交
  已补齐。实现和验证范围见 [Mobile 读取说明](../../FlopsMobile/docs/flops-refs-encrypted-read.md)。
- 两端共享 UI 仍按 `mention_text` 重建历史 pill 与编辑器节点。成功的客户端读取视图移除
  Ref 密文，编辑提交顶层 `flops_refs`；服务端显式替换/清空后再保存，不把旧密文盖回新值。
  复制按钮仍是文本复制（含原 mention 文本），不新增复制整个 Ref 快照的剪贴板协议。
  两端 `messageTransform.js` 合并旧 system metadata 的时间/设备字段，不再整块覆盖 user
  metadata，避免旧历史布局把 refs 或解密错误状态丢掉。
- 缺钥标 `flops_refs_decryption_error="missing_key"`，解密/格式失败标 `"decrypt_failed"`；
  两者均保留密文、去掉不可信 refs。气泡显示提示、禁止编辑/复制；重生成入口也检查。
  队列兜底续发必须先完成正文和 Ref 解密再 DELETE 认领，失败时保留队列项并提示。

写入开关只控制新 Ref 的格式。canonical 消息覆盖保存先读取 SQLite 旧记录，有 Ref 密文
则即使开关关闭也继续加密新值（包括 `[]`），缺钥拒写；旧记录读取失败且本次带明文 Ref
时拒写，不能猜测旧值为明文。fork 读到新格式时强制用子密钥重加密。开关关闭不会触发迁移。
`session_ops.py` 无需改变；`store._persist_one_message` 的旧记录读取与加密顺序需配合调整。

启用前必须：发布共享 chat-ui 并同步 Web/Desktop 子模块指针、发布并升级 Desktop/CLI Core、
发布 Mobile 并完成设备验证；对仍在使用旧版本的读写端建立升级门禁。
Mobile 的 `api.getSendQueue` 已保留 metadata，`chatLocalMessages`、历史气泡和编辑/复制/
重发保护已贯通。生产 JS 包及 Hermes 编译通过不代表 APK/IPA 或真机验收完成。
需另外核对明文对话升级接口的客户端字段名单（当前仍是四个顶层字段），避免后续升级对话时
绕过 Ref 新格式。仅修改开关不能解决旧客户端兼容问题。本次不启用开关、不发布版本。

### 16.3 回环、替换、清空与失败

以下判断适用于启用 Ref 加密或覆盖已有 Ref 密文；按字段是否存在，而非数组或字符串的真假值：

| 保存输入 | 行为 |
|---|---|
| 密文在 + 明文在 | 普通回环以密文为准，删除待存明文；无需 K_conv |
| 密文在 + 明文不在 | 原样保留密文；无需 K_conv |
| 明文在 + 密文不在 | 必须有 K_conv；缺少时拒绝写入，包括明文 `[]` |
| 两者都不在 | 不创建新字段；覆盖既存记录时保留已有 Ref 密文 |

- **主动替换**：通过 `replace_message_flops_refs` 移除旧密文，设置新数组，再保存；不要
  把新明文与旧密文直接交给普通回环保存，否则旧密文优先，新编辑会丢失。
- **主动清空**：通过 `clear_message_flops_refs` 设置 `[]` 并移除旧密文。存储结果是加密
  空数组；不能用「短密文可能是空值误写」启发式恢复旧引用。缺字段不等于主动删除。
- **解密失败**：保留原 `flops_refs_ciphertext`，移除不可信明文，在读取视图设置独立的
  `metadata.flops_refs_decryption_error="decrypt_failed"`。不把失败转换成 `[]` 或字符串
  sentinel；错误状态不写入存储。原密文可回环保存、可用正确密钥重试，但不能继续编辑或 fork。
- **无损读取**：旧明文格式原样可读；新密文成功解密后恢复数组、移除该视图的密文和错误
  字段。新旧记录可以共存；普通 GET 不触发迁移。
- **无副作用**：加解密和显式 Ref 替换返回新消息/metadata，不原地移除运行态或存储态字段。

严格缺钥规则由 Flops 产品层实施。框架 `encrypt_fields_for_storage` 对其它字段仍有
缺 key 保留明文的历史兼容行为，不能把它误当作 Ref 的安全保证。

### 16.4 投影隔离

用户消息之后的 isMeta 是 Ref 的模型投影，内容仍由正常消息 content 加密规则保护。
`_format_flops_refs_is_meta_content` 只接收明文数组，按已有字段白名单生成内容，不消费
metadata 密文。§6.2 的公共 metadata 格式化函数在在线模型、压缩估算和管理导出三处排除
Ref sidecar、所有 `*_ciphertext` 和 Ref 解密错误，不能把 Base64 当作上下文或估算输入。

此处不改变管理接口返回原始存储记录用于诊断的契约；「LLM 历史导出」必须采用过滤后的投影。

### 16.5 跨对话引用与快照政策（新引用类型接入时必须执行）

当对话 A 引用加密对话 B 或其中一条消息时，读取 B 需要 B 的权限和密钥授权。取得的摘录
是引用当时的快照，写入 A 后由 **K_A** 保护，Ref 中不得夹带 K_B。重新获取 B 仍需权限
校验；B 删除、改名、修改正文或撤销授权不会自动撤回已经复制进 A 的摘录。

**明文 A 禁止引用加密 B**，必须先升级 A。仅加密 A 的 sidecar 不够：mention 和伴随 isMeta
也会泄漏内容。此政策是已确认设计；阶段 1 不新增跨对话 kind，也不声称已完成该入口的权限
判定或目标对话升级流程。定位 ID 不等于访问授权。

### 16.6 存量迁移与发布安全前提（后续阶段）

采用授权后的分批迁移，不长期明密文双写，也不在普通 GET 中隐式回写。先完成读端升级和
新写入边界，再在维护窗口建立一致备份；按对话临时授权 K_conv，缺钥列为待迁移。

- 主存储是 SQLite，不能只备份 Redis。SQLite 使用一致备份机制，不能遗漏活跃 WAL；Redis
  按实际 RDB/AOF 配置备份，核对完成状态和时间。备份包含旧明文，必须加密、限制访问并验证恢复。
- 全量盘点包含 `is_canonical=0` 历史分支、缓存、队列及旧布局副本；保留未知 kind 和原数组，
  不调用业务 normalize 重建数据。先用 K_conv 解开所属对话的已有认证密文，验证密钥归属。
- 写入隔离覆盖聊天、编辑、fork 和后台任务。以事务/条件更新只修改 `metadata_json`，不改
  消息 ID、父链、位置、时间及已有正文密文；逐条加密/解密校验，提交后失效对应缓存。
- 迁移状态可恢复；SQLite 与 Redis 没有跨库原子性，缓存处理失败不能宣告完成。校验消息数、
  Ref 数、分支数量及跨端读取；不能只靠抽样，也不能用普通全会话 save 重建历史。
- 恢复业务前可从一致备份回滚；恢复业务后优先向前修复或按记录恢复，整库回滚会丢新消息。
  代码回滚版本必须仍理解新密文字段，不能让旧写入路径删掉它。
- 观察期后才清理数据库旧页/WAL、历史 RDB/AOF、备份等明文残留。销毁备份或丢失唯一密钥
  会缩小恢复能力；逻辑字段替换不代表物理残留已经清除。

迁移前检查：目标环境和清单已确认、兼容读端及门禁已就绪、写入已隔离、一致备份已恢复验证、
磁盘空间充足、本批密钥已验证、历史分支/队列已覆盖、中断重试及缓存失败可恢复、回滚版本与
备份保留期已明确。未满足前不执行迁移。

### 16.7 相关存储边界与附件后续设计

Ref 字段加密不代表所有派生副本都已加密。现有上下文摘要 `compactions.summary_text`、
正文日志、附件 metadata、COS 对象和视频预览临时文件需要分别治理，不能据本阶段宣称全部
引用内容已满足存储态零知识。

附件方案采用独立随机 K_attachment 加密二进制，K_conv 包裹附件密钥；名称、MIME、定位
和派生物信息进入加密描述，对象名使用不含原文件名的随机标识。大文件采用有完整性验证的
分块格式，客户端解密显示，模型仅在授权运行态取得明文。缩略图、转码和临时缓存同样受保护；
fork 可重包附件密钥而不重传文件。旧附件先复制成密文并验证，再切换描述，最后处理共享引用、
旧明文对象、历史版本和缓存。共用密钥体系和授权机制，不把文件字节塞进 Ref 数组。
