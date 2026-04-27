# FlopsWeb 聊天历史与首屏性能

## 问题分析

- **全量 DOM**：`ChatMessageList` / `ChatMessagesThread` 对合并后的 `messages` 全量 `map`，每条含 `blocks` 时再嵌套 `map`。视口外消息与工具卡也全部挂载，超长会话首屏要创建大量节点，主线程与内存压力大。
- **Markdown 全量同步解析**：`MarkdownContent` 对每段 `text` 使用 `react-markdown` + `remark-gfm`（`MarkdownContent.jsx`），历史上每条助手文本都走完整管道，大文本时 CPU 与 DOM 子树同步膨胀。
- **列表内重复计算**：在 `messages.map` 内用 `messages.slice(0, idx).filter(… user …)` 计算 `afterUserIndex`，为 **O(n²)** 级别开销（消息一多，首屏与每次重渲都会拖慢）。
- **上下文压缩分界**：`ContextCompressDivider`、placement 等逻辑正确但增加行级分支；`rawMessages` 大时若重复深度扫描，需结合分页或 memo 化。
- **无服务端分页**（产品层）：`GET /conversations/:id` 若一次拉全量原始消息，网络与 `rawMessagesToLocal` 的代价随历史线性增加。

## 已实施 / 已采取的方向

| 项 | 说明 | 状态 |
|----|------|------|
| 1. 虚拟列表 | `FlopsWeb/src/components/VirtualMessageList.jsx`：对展平后的「逻辑行」使用 `@tanstack/react-virtual`；`Chat.jsx` 将 `ref={chatMessagesScrollRef}` 绑在 `.chat-messages` 上并传入子组件。`useVirtualizer` 的 `getScrollElement` 指向该节点，`measureElement` 行高、overscan 减轻快速滚动白屏。 | 已做 |
| 2. 前缀和替代 slice/filter | 在 `VirtualMessageList` 内用 `userCountBefore` 一维前缀数组，O(n) 预计算 `afterUserIndex`，替代原 `messages.map` 内每次 `messages.slice(…).filter(… user …)`。 | 与 #1 同步落地 |
| 3. 视口外 Markdown 降级 / 延迟 | `ChatScrollRootContext`（`Chat.jsx` 包住 `.chat-messages`）+ `MarkdownContent` 内 `IntersectionObserver`（root 为聊天滚动容器，未在根内则退回视口）：离屏时只渲染纯文本，入屏前约 360px（`rootMargin`）再跑 `react-markdown`+`remark-gfm`。流式 / `stream` / `stream-cont` / `pinContinueStream` 正文明文 `deferredMarkdown={false}`；压缩摘要弹层内 `deferredMarkdown={false}`。 | 已做 |
| 4. 服务端分页 / 默认只拉最近 N 条 | `GET /api/conversations/:id?messages_limit=N`（省略则全量，兼容旧客户端），响应 `messages_window`：`total`、`returned_start`、`returned_end`、`has_older`；`GET /api/conversations/:id/messages/before?before_index=&limit=` 上滚加载更早片段。FlopsWeb `Chat.jsx` 首屏 `messages_limit=400`、上滚 `before_index=viewStart` 预置；仍从 Redis 读整段会话 JSON，主要减少**下行与浏览器解析**；真正按条分片存 Redis 需后续改造。 | 已做（首版） |
| 5. `MarkdownContent` 稳定 props + memo | 长列表下减少父级重渲时重复跑 markdown。 | 待小步 |

## 技术说明（#1 + #2 + #4）

- 逻辑行将「`beforeIndex` 分界」「每条 user/assistant 气泡」「`afterLastVisible` 分界」「无助手回复提示」「与 merge 互斥的流式气泡」拉平为 `virtualRows`，按序虚拟化；`ChatMessagesThread` 底部仍保留 `messagesEndRef` 供 `Chat.jsx` 贴底/滚动。
- 分页时 `resolveContextCompressDividerPlacement` 接收 `rawViewOffset`（当前 `messages[0]` 的全量下标）与 `rawTotal`，使 `covers_exclusive_end` 与尾部子数组对齐；无 `messages_window` 的旧响应仍按全量 `messages` 行为处理。
- 样式见 `FlopsWeb/src/pages/Chat.css` 中 `.chat-virtual-outer`、`.chat-virtual-row--gapped` 与相邻行 `user`→`assistant` 收紧，贴近原 `chat-messages-inner` 的 `flex` 与 8px 间距。

## 风险与注意

- 变高列表在快速滚动时可能出现 1 帧内估计高度与测量不一致，可微调 `estimateSize` / `overscan`。
- 「继续生成」且流式并到最后一条助手时，该气泡内带 `assistant-continue-stream`；通过 `defaultRangeExtractor` + 固定合并进最后一条 assistant 在 `virtualRows` 中的下标，使该行在视窗外仍被渲染，避免流式区段随虚拟化被卸载。
- 若将来在行内做「子块级」虚拟化（如单条里超长工具结果），需再拆行模型。
