# FlowDoc 文档工具包

LLM 可用的文档工具，用于在 FlowDoc 中规划放置位置、以「录音」方式写文档、删除文档、移动文档。

## 工具列表

1. **get_doc_tree**  
   获取当前用户在 FlowDoc 中的文档树，返回**树状文本**（类似 `tree` 命令），每行含类型、名称、**完整节点 id**（约 12 位 hex，可直接用于 `read_doc` / `delete_doc` / `move_doc` / `parent_id`）等。可选 `root_id` 只返回该节点为根的子树。

2. **start_doc_recording**  
   开始「文档录制」：像按录音键，在 FlowDoc 里创建一篇文档（传 `parent_id`、`title`）。之后 LLM 输出的每一段话都会被「录」进这篇文档（录的是 Markdown）。返回 `doc_id`。调用后应直接输出文档内容，不要先对用户说「开始录了」等。

3. **stop_doc_recording**  
   停止录制：传 `start_doc_recording` 返回的 `doc_id`，刚才录下的内容会写入 FlowDoc 并创建快照；调用后对话恢复为普通聊天。

4. **delete_doc**  
   删除文档或文件夹。传 `item_ids`（字符串数组），可单篇删除或批量删除。删除文件夹会递归删除其下所有子项。根文件夹不可删除。ID 可从 `get_doc_tree` 获取。

5. **move_doc**  
   将文档或文件夹移动到新父节点下。传 `item_id` 和 `parent_id`。目标父节点必须是文件夹。

6. **read_doc**  
   读取文档的完整内容，返回 Markdown。传 `doc_id`。**在调用 `edit_doc_as_md` / `patch_doc_as_md` 之前必须先 `read_doc`**，`old_string` 必须与读到的正文一致（含缩进与换行）。后端通过 Playwright 爬取 `/tools_for_backend/export_doc`。需安装 `playwright` 且执行 `playwright install chromium`。

7. **write_doc_as_md**  
   **整篇覆盖**写入（破坏性）。传 `doc_id` 和 `markdown`。小范围修改应优先用 edit/patch。爬取页面仍为 `/tools_for_backend/import_to_doc`。

8. **edit_doc_as_md**  
   导出 → 在内存中替换 → 再整篇写回。传 `doc_id`、`old_string`、`new_string`；可选 **`replace_all`**（默认 `false`）。**`replace_all=false` 时，匹配到的片段在全文须唯一。** 为减轻「肉眼一致却匹配失败」，服务端对 `old_string` 做**有界**归一后再匹配：弯/直引号、尾部换行差异、NBSP↔空格、剥离常见零宽字符、少量全角/半角标点（如 `！`/`!`）；优先更长、更贴近你传入文本的候选，避免误命中。仍以从最新 `read_doc` 复制的片段为准。`new_string` 可为空表示删除；与 `old_string` 完全相同则拒绝。

9. **patch_doc_as_md**  
   传 `edits`：`[{ "old_string", "new_string", "replace_all"?: boolean }, ...]`，按顺序应用；每项语义同 `edit_doc_as_md`（默认要求当步正文中 `old_string` 唯一）。任一步失败则**整次不写回**。若某步的 `old_string`（去掉尾部换行后）完全落在此前某步 `new_string` 新插入的文本中，会失败（需调整顺序或加大 `old_string` 上下文）。

- **Prompt**：包内用「录音机」隐喻：start = 按录音键，你接下来「说」的就是文档（Markdown）；stop = 按停止键保存。强调「直接开始说文档内容，不要先对用户说已创建/将写入」。
- **闭合校验**：仅在 LLM 调用「宣告结束对话」工具（agent_finish）时检查：若存在未闭合的文档块（调了 start 未调 stop），则**拒绝结束**，返回失败结果（请先调用 stop_doc_recording 保存后再结束），对话继续循环；不会在「本轮工具执行完」或「纯文本结束」时自动闭合。

## 后端配置

- **FLOWDOC_API_BASE_URL**（必填）：FlowDoc 后端地址，如 `https://doc.xenotech.studio`。
- **认证**：Flops 与 FlowDoc 使用同一套用户系统（互通）。后端会**自动使用当前 Flops 登录凭证**调用 FlowDoc：
  - 流式对话：每次请求时把请求头 `Authorization` 写入会话的 `flowdoc_auth_header`，工具执行时用该凭证调 FlowDoc。
  - 快照代理：直接转发当前请求的 `Authorization`。
  - WS 代理：用 query 里的 `access_token` 拼成 `Bearer <token>` 连 FlowDoc。
- 可选覆盖：若需单独指定 FlowDoc 认证（少见），可设环境变量 `FLOWDOC_AUTH_HEADER` 或由前端写入会话 `flowdoc_auth_header`。
- **read_doc 门禁（Redis）**：`read_doc` 成功后对本会话 + `doc_id` 写入键 `flowdoc_read_gate:...`（TTL 7 天）。`write_doc_as_md` / `edit_doc_as_md` / `patch_doc_as_md` 执行前若键不存在则直接返回错误；写类工具**成功后删除该键**，下次编辑须再 `read_doc`。未配置 Redis 时降级为不拦截。
- **流式聊天补救**：在 `/api/conversations/.../chat` 主循环中，若写类工具被门禁拦下且能拿到 FlowDoc `base_url` 与认证，服务端会把**该轮 assistant 里对应 tool 槽位改写为 `read_doc` 并代执行**，Redis 中保存的消息序列里**不会出现**被拦下的那条 write/edit/patch；`/api/tools/test` 等仅 `execute_tool` 的路径仍只返回错误，不篡改历史。

## 前端（FlopsDesktop）

- 聊天历史结构：`[start_doc_recording 工具记录, 中间 LLM 文本, stop_doc_recording 工具记录]`。
- 前端将上述序列合并为一条 **文档块**（`type: "document_block"`），用 Markdown 只读预览展示；未收到结束工具时标为「生成中」。
- **落盘**：收到 `stop_doc_recording` 时，FlopsDesktop 将累积的 Markdown 转为 Y.Doc 快照（`markdownToYDocSnapshot`），经 runtime 代理 POST 到 FlowDoc `POST /api/flowdoc/doc/{doc_id}/snapshot`。

## FlowDoc 经 Flops 中转（无跨域）

当在 Flops 前端（如 FlopsDesktop）内嵌 FlowDoc 编辑器时，文档同步、快照、WebSocket 可全部经 Flops 后端代理，浏览器只连 Flops，无需直连 FlowDoc，避免跨域。

- **Flops 后端**提供（转发到 FlowDoc 时均带鉴权）：
  - `POST /api/flowdoc/doc/{doc_id}/snapshot`：需 Flops 登录；转发时带 FlowDoc 认证（会话 `flowdoc_auth_header` 或 `FLOWDOC_AUTH_HEADER`）。
  - `WebSocket /api/flowdoc/ws/{doc_id}`：query 需传 `access_token`（Flops 登录 token）；Flops 据此取 FlowDoc 认证并带 `Authorization` 连接 FlowDoc。
- **前端**：嵌编辑器时把 `serverUrl` 设为 Flops 的 API base + `/api/flowdoc`；SyncProvider 支持可选 `accessToken`，传则 WS URL 会带 `?access_token=…`，供代理鉴权并带 FlowDoc 认证转发。
- **FlowDoc 服务端**：`/api/ws/{doc_id}` 要求握手里带 `Authorization: Bearer <token>`（与 HTTP API 一致），否则 4401 关闭。
- **依赖**：WebSocket 代理需 Python 包 `websockets`（`pip install websockets`）。

## 文档树批量删除代理

服务端依赖：独立 `flowdoc-server` 仓提交 `bef53c18c860de5ce712191be47b888b18efa5f1`
或包含它的后继提交，含后代权限预检。它不是 Flops 的 git submodule，须独立归档和同步。

`POST /api/flowdoc/tx/items/batch-delete?conversation_id=<optional>` 接收
`{"item_ids":["node-id"]}`。Flops 只向 FlowDoc 的 `POST /api/tree/items/batch-delete`
转发一次请求；参数校验、权限、父子去重、递归删除和资源清理由 FlowDoc 权威实现负责。
当前请求的登录身份决定用户范围；`conversation_id` 保留为可选兼容参数，不授予额外权限，
也不转发给 FlowDoc。不能用同一 conversation_id 访问其他用户的文档树。

成功 JSON 为 `{"success":true,"deleted_ids":[...],"deleted_root_ids":[...]}`。
`deleted_ids` 包括全部实际删除的后代；`deleted_root_ids` 去重并归并父子选择。
FlowDoc 在写入前验证所有待删根及后代，非法/空选择、不存在、系统根或无权限使整批失败。
代理原样保留上游非 2xx 状态及 `error`/`detail`，不循环单删，也不自动重试。

预检失败保证零删除；**基础设施故障不等于已回滚**。Redis EXEC 应答丢失/执行错误，
或 Redis 与 FlowBase SQLite 部分完成，会返回 503 和不确定/待恢复错误及 `operation_id`。
两库不是跨存储原子事务，客户端须刷新核对后再操作。传输失败在 Flops 返回 502，
同样不能据此推断上游没有执行。Yjs 正文与快照仍按既有单删语义保留。

Flops 代理回归：`backend/tests/test_flowdoc_batch_delete_proxy.py`；FlowDoc 独立仓的
`test_tree_batch_delete.py`、`test_tree_flowbase_delete.py`、`test_tree_write.py`
覆盖隔离数据下的权限、全量结果、去重、单删兼容、并发和恢复边界。

## 打开工具包

在对话中让 LLM 打开 `/tools/flowdoc` 即可使用上述工具。

## 前端 tools_for_backend 页面（FlowDoc）

FlowDoc 提供两个供后端爬虫调用的页面，复用前端的 Y.Doc↔Markdown 转换逻辑，避免在 Python 端维护两套转换：

- **`/tools_for_backend/export_doc`**：`?doc_id=xxx&access_token=yyy`。页面加载后拉取快照、转换并写入 `#tools-export-result[data-markdown]`。
- **`/tools_for_backend/import_to_doc`**：`?doc_id=xxx&access_token=yyy`。后端需在页面加载后通过 `page.evaluate` 设置 `window.__IMPORT_MARKDOWN__` 并触发 `import-markdown-ready` 事件。
