# FlowDoc 文档工具包

LLM 可用的文档工具，用于在 FlowDoc 中规划放置位置、以「录音」方式写文档、删除文档、移动文档。

## 工具列表

1. **get_doc_tree**  
   获取当前用户在 FlowDoc 中的文档树（扁平）。可选 `root_id` 只返回该节点为根的子树。用于规划新文档放在哪个文件夹下。

2. **start_doc_recording**  
   开始「文档录制」：像按录音键，在 FlowDoc 里创建一篇文档（传 `parent_id`、`title`）。之后 LLM 输出的每一段话都会被「录」进这篇文档（录的是 Markdown）。返回 `doc_id`。调用后应直接输出文档内容，不要先对用户说「开始录了」等。

3. **stop_doc_recording**  
   停止录制：传 `start_doc_recording` 返回的 `doc_id`，刚才录下的内容会写入 FlowDoc 并创建快照；调用后对话恢复为普通聊天。

4. **delete_doc**  
   删除文档或文件夹。传 `item_ids`（字符串数组），可单篇删除或批量删除。删除文件夹会递归删除其下所有子项。根文件夹不可删除。ID 可从 `get_doc_tree` 获取。

5. **move_doc**  
   将文档或文件夹移动到新父节点下。传 `item_id` 和 `parent_id`。目标父节点必须是文件夹。

6. **read_doc**  
   读取文档的完整内容，返回 Markdown 格式。传 `doc_id`。后端通过 Playwright 爬取 FlowDoc 前端的 `/tools_for_backend/export_doc` 页面，复用前端的 Y.Doc→Markdown 转换逻辑。需安装 `playwright` 且执行 `playwright install chromium`。

7. **import_to_doc**  
   将 Markdown 内容写入指定文档，完全替换原有内容。传 `doc_id` 和 `markdown`。后端通过 Playwright 爬取 FlowDoc 前端的 `/tools_for_backend/import_to_doc` 页面完成写入。

- **Prompt**：包内用「录音机」隐喻：start = 按录音键，你接下来「说」的就是文档（Markdown）；stop = 按停止键保存。强调「直接开始说文档内容，不要先对用户说已创建/将写入」。
- **闭合校验**：仅在 LLM 调用「宣告结束对话」工具（agent_finish）时检查：若存在未闭合的文档块（调了 start 未调 stop），则**拒绝结束**，返回失败结果（请先调用 stop_doc_recording 保存后再结束），对话继续循环；不会在「本轮工具执行完」或「纯文本结束」时自动闭合。

## 后端配置

- **FLOWDOC_API_BASE_URL**（必填）：FlowDoc 后端地址，如 `https://doc.xenotech.studio`。
- **认证**：Flops 与 FlowDoc 使用同一套用户系统（互通）。后端会**自动使用当前 Flops 登录凭证**调用 FlowDoc：
  - 流式对话：每次请求时把请求头 `Authorization` 写入会话的 `flowdoc_auth_header`，工具执行时用该凭证调 FlowDoc。
  - 快照代理：直接转发当前请求的 `Authorization`。
  - WS 代理：用 query 里的 `access_token` 拼成 `Bearer <token>` 连 FlowDoc。
- 可选覆盖：若需单独指定 FlowDoc 认证（少见），可设环境变量 `FLOWDOC_AUTH_HEADER` 或由前端写入会话 `flowdoc_auth_header`。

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

## 打开工具包

在对话中让 LLM 打开 `/tools/flowdoc` 即可使用上述工具。

## 前端 tools_for_backend 页面（FlowDoc）

FlowDoc 提供两个供后端爬虫调用的页面，复用前端的 Y.Doc↔Markdown 转换逻辑，避免在 Python 端维护两套转换：

- **`/tools_for_backend/export_doc`**：`?doc_id=xxx&access_token=yyy`。页面加载后拉取快照、转换并写入 `#tools-export-result[data-markdown]`。
- **`/tools_for_backend/import_to_doc`**：`?doc_id=xxx&access_token=yyy`。后端需在页面加载后通过 `page.evaluate` 设置 `window.__IMPORT_MARKDOWN__` 并触发 `import-markdown-ready` 事件。
