# `flops_refs` 资源引用契约（FlowDoc + 未来本地文件 / URL）

聊天 composer 里以 inline pill 形式 @ 引用一份资源（FlowDoc 文档全文 / FlowDoc 选区 / 未来的本地文件 / URL），
前端发送时把这批结构化引用作为请求体**顶层** `flops_refs` 字段一起 POST，后端写进 user 消息的
`metadata.flops_refs`，并在该 user 之后**紧跟一条 `isMeta=True` 的 user** 把"指针/摘录 + 重新阅读提示"投影给 LLM。

历史回看时，user 气泡按 `metadata.flops_refs[*].mention_text` 在文本里 substring 替换为只读 pill；
composer 里则是 Slate 自定义 inline-void 节点。视觉两端完全一致。

> 本文描述「设计事实」。若实现与本文不符，以 `server.py` / `FlopsWeb/src/components/MiniSlateComposer.jsx` /
> `FlopsWeb/src/pages/Chat.jsx` / `FlopsWeb/src/flops-chat-ui/UserMessageContent.jsx` /
> `FlopsWeb/src/flowdoc-editor-core/Editor.jsx` 为准，并请同步更新本文。

---

## 1. 设计目标

1. **结构化、不靠 system prompt 教学**：模型不需要从 system prompt 里学"如何理解 @某文档"，所有引用都通过结构化 isMeta 提示给出。
2. **统一管线，多种资源**：FlowDoc 全文、FlowDoc 选区、未来的本地文件全文 / 行段、URL 走同一份契约；前后端都不需要为新增 kind 大改。
3. **不炸上下文**：「指针 vs 摘录」二元区分——`content_md` 为空就是 pointer，模型按需自取；非空就是 excerpt，已截取片段直接嵌进 isMeta。
4. **一切都可截断 / 持久化**：`flops_refs` 既写 `metadata` 用于回放，也以 `isMeta=True` user 形式参与 LLM 上下文窗口；两处都进白名单避免被通用 metadata 投影逻辑重复渲染。
5. **与 `flops_attachment` 平行**：两者都是 sidecar；`flops_attachment` 走伪 multimodal `content[]` part，`flops_refs` 走顶层独立字段。前端 / 后端逻辑完全分离，互不侵入。

---

## 2. 数据模型

一条 ref 在「请求体」「`metadata`」「isMeta 投影」三处共用同一组字段：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `key` | str | ✅ | 稳定去重键。同一 composer 里同 key 的 ref 不会重复插入；regenerate 时 key 比对决定是否替换 |
| `kind` | str | ✅ | 资源类型。当前枚举见 §8；只决定**重新阅读提示**走哪个工具，不决定 pointer/excerpt 模式 |
| `title` | str | ✅ | 完整可读标题（不截断）。pill 鼠标悬停 / isMeta 文案里出现 |
| `content_md` | str | — | 摘录正文 Markdown。空串或缺失即 pointer 模式 |
| `char_count` | int | — | 摘录字数；缺省取 `len(content_md)` |
| `captured_at` | int | — | 引用捕获时间（unix 秒）；前端不传时后端兜底为 0 |
| `source` | dict | — | 资源定位字段，每个 kind 自定义（见 §8） |
| `mention_text` | str | — | 用户在正文里看到的 inline 文字（如 `@项目立项 (12-34)`）。空则后端项目时用「未提及」描述 |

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
[server] /chat 端点
       - flops_refs_meta = _extract_flops_refs_from_request_body(request)
       - user_message.metadata["flops_refs"] = flops_refs_meta
       - messages.append(user_message)
       - if flops_refs_meta:
             messages.append({ role:'user', isMeta:True,
                               content: _format_flops_refs_is_meta_content(flops_refs_meta) })
   ↓
[LLM]  上下文里看到一条 isMeta user，分两段："指针段" + "摘录段"，详见 §7
   ↓
[server] 后续轮次 / regenerate / truncate / context window 压缩：
       - metadata.flops_refs 在 _format_message_metadata*(两处) 白名单里，不会被作为通用系统行重复渲染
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

`/api/conversations/{conversation_id}/chat_v2`（POST，与旧 `/chat` 别名共用）`server.py::chat_stream`：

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
为了让 `flops_refs` **只**走自己的 isMeta 投影，需在两处白名单里跳过它：

- `_format_message_metadata_for_llm_export`（`server.py` ≈ 9275）
- `_format_message_metadata`（`server.py` ≈ 13212）

```python
if k in ("timestamp", "device_id", "isMeta", "flops_attachments", "flops_refs") or v is None:
    continue
```

### 6.3 Regenerate 路径

`_apply_regenerate_user_message_replace(messages, ..., flops_refs_meta, ...)` 在替换 user 正文时同步：
- `flops_refs_meta` 非空 → `_umeta["flops_refs"] = flops_refs_meta`，并追加 isMeta；
- 为空 → `_umeta.pop("flops_refs", None)`，删原有 isMeta（保持 metadata 与 isMeta 投影一致）。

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
| `flowdoc_full` / `flowdoc_selection` | `read_doc(doc_id="xxx")` |
| `local_file_full` | `local_read_file(path="xxx")` |
| `local_file_lines` | `local_read_file(path="xxx", line_start=12, line_end=34)` |
| `url_full` | `fetch_url(url="xxx")` |
| 未知 kind / source 缺字段 | `''`（不出 hint） |

> 注：当前不存在 `read_doc_lines` 工具。`flowdoc_selection` 摘录段的 `<flops_ref>` 标签自带 `line_start` / `line_end` 属性，
> 模型读到行号后若想要扩展上下文，只能 `read_doc(doc_id=...)` 取全文然后自行定位行段。

### 7.4 摘录段 `<flops_ref>` 标签属性

`_flops_ref_excerpt_attrs(r)` 拼接如下属性：

```
kind="..."   key="..."   title="..."   char_count="..."
mention="..."   (有则带)
doc_id / path / line_start / line_end / executor_id / url 中的非空 source 字段
```

故意采用 XML-like 标签而非 JSON：模型阅读 XML 模式更稳，正文里出现 `}`/`{` 也不会破坏结构。

---

## 8. 引用类型（kind）枚举

| kind | source 必填 | source 可选 | 典型 mention | 重新阅读 hint |
|------|----------|----------|--------------|----------------|
| `flowdoc_full` | `doc_id` | `anchor?` | `@{titleShort}` | `read_doc(doc_id="...")` |
| `flowdoc_selection` | `doc_id` | `line_start`, `line_end`, `anchor?` | `@{titleShort} (12-34)`，缺行号兜底 `@{titleShort}·摘录` | `read_doc(doc_id="...")` |
| `local_file_full` | `path` | `executor_id` | `@{filename}` | `local_read_file(path="...")` |
| `local_file_lines` | `path`, `line_start`, `line_end` | `executor_id` | `@{filename} (12-34)` | `local_read_file(path=..., line_start=, line_end=)` |
| `url_full` | `url` | `content_type` | `@{titleShort}` | `fetch_url(url="...")` |

**当前已实现的前端入口**：`flowdoc_full`（附件菜单 → FlowDoc 文档）、`flowdoc_selection`（Cowriter 选区→「引用到聊天」工具栏按钮）。
其余 kind 后端契约已就位但尚无前端入口，见 §13。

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
flowdoc_selection    → flowdoc_selection:{doc_id}:{lineRange|noLine}:{md.length}:{first 24 chars}
local_file_full      → local_file_full:{executor_id?}:{path}                      （契约草案）
local_file_lines     → local_file_lines:{executor_id?}:{path}:{line_start}-{line_end}  （契约草案）
url_full             → url_full:{url}                                              （契约草案）
```

「同文档不同行段 → key 不同 → 各自一份」是设计：用户选了两段不同的文字应当有两个 pill 与两条 isMeta 摘录。

---

## 12. 与 `flops_attachment` 的对比

|  | `flops_attachment` | `flops_refs` |
|---|--------------------|--------------|
| 传输位置 | user message `content[]` 里一条伪 multimodal part `{ type: 'flops_attachment', ... }` | 请求体顶层独立字段 `flops_refs: [...]` |
| 持久化 | `metadata.flops_attachments` | `metadata.flops_refs` |
| isMeta 投影 | `_format_flops_attachment_is_meta_content` | `_format_flops_refs_is_meta_content` |
| 主要用途 | 聊天附件（用户上传的图片以外的文件，已上传 COS 拿到 URL） | 资源引用（指针 / 摘录） |
| 模型 multimodal 视野 | 不会被当 multimodal part 解析，但占住 content 里一个槽位 | 完全不在 content 里出现 |
| 截断白名单 | ✅（同样在两处） | ✅ |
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
- **编辑用户消息不重新提取 refs**：用户在历史气泡里编辑 user 正文（regenerate）不会重新解析其中的 `@xxx` 文字回填 `flops_refs`，metadata 保持原状。改 mention 文字后历史 pill 渲染会脱落。
- **同 key 只算一条**：用户连续两次选了完全相同的片段会被去重；语义合理（同一片段没必要引两次）。

### 未实现的入口（后端契约已就位）

- `local_file_full` / `local_file_lines`：本地文件 / 行段引用。需要在附件菜单里加一个「本地文件…」入口（与现有「本地上传…」分开：上传是把文件搬上来，引用是指着远端 executor 上的文件）。
- `url_full`：URL 引用。需要 composer 里识别粘贴的 URL 并提议「以引用方式插入」。
- `read_doc_lines` 工具：`flowdoc_selection` 提供了 `line_start` / `line_end`，但模型现在只能 `read_doc` 取全文再自己定位，效率不高。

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
| `server.py::FLOPS_REFS_FIELD` | 顶层字段名常量 `"flops_refs"` |
| `server.py::_extract_flops_refs_from_request_body` | 从请求体取 `flops_refs`，宽容解析 |
| `server.py::_flops_ref_kind_label` | kind → 人话短标签（"FlowDoc 文档" / "本地文件" / ...） |
| `server.py::_flops_ref_refetch_hint` | kind + source → 重新阅读工具调用提示字符串 |
| `server.py::_flops_ref_excerpt_attrs` | 摘录段 `<flops_ref>` 标签属性串拼接 |
| `server.py::_format_flops_refs_is_meta_content` | 整体 isMeta 投影渲染（指针段 + 摘录段） |
| `server.py::_apply_regenerate_user_message_replace` | regenerate 时同步 metadata.flops_refs 与 isMeta |
| `server.py::_format_message_metadata_for_llm_export` / `_format_message_metadata` | 通用 metadata 投影；包含 `"flops_refs"` 白名单跳过 |
| `server.py::_extend_slice_include_following_is_meta_user` | 截断时把跟在 user 后的所有 isMeta user 一并保留 |
| `server.py::chat_stream`（`/api/conversations/{cid}/chat_v2` 端点，旧 `/chat` 同函数） | 调用上述函数的总入口 |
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
