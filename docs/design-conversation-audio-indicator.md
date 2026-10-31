# 对话级音频指示器设计

## 已确定的语义

指示器回答的是“哪个对话中的播放实例正在出声”，不是“哪个资源或窗口可能出声”。每个播放器实例以唯一 `playerInstanceId` 上报 `{ playerInstanceId, conversationId, audible }`；Registry 只在 `conversationId` 内做 OR 汇总。相同网页、文档或文件同时出现在两个对话时，两边是两个交互实例，只有实际播放的那一边亮。

状态仅代表本机瞬时播放，不落库、不跨设备同步。切走对话不会改变归属：TTS 在旧对话自然播完，旧对话 tab 的喇叭保持到尾音结束。

## 信号来源与实例归属

| 来源 | 信号 | `conversationId` 与实例 |
| --- | --- | --- |
| CoBrowser 网页 | Electron `audio-state-changed`；判定 `webContents.isCurrentlyAudible() && !webContents.isAudioMuted()`，覆盖 HTML media 与 Web Audio | 网页开始出声时锁存正在展示、发生交互的 conversation；source 为该网页播放器实例。停止只释放此锁存归属，不向共享该窗口的其他对话广播 |
| TTS 实时流 | `globalVoiceAudio` 真正把首个 PCM `AudioBufferSourceNode` 排入输出时 start；最后一个 source `onended`、stop、断线或 AudioContext 关闭时 stop | `speak_start.conversation_id`；每个 burst/run 是一个播放实例。不能用仅表示协议播放态的 `_playing` 代替实际 audible |
| Cocoder 媒体 | 自己渲染的 `<video controls>`；监听 `playing/pause/ended/volumechange/emptied/abort/error` | 播放器从所属 `ChatConversationPanel.panelId` 取得 conversation；每个常驻 `CocoderFileView` 视频元素是独立实例，切文件 tab 会暂停并清理 |
| FlowDoc 视频 | 自己渲染的 `<video>`；使用与 Cocoder 相同的媒体事件 | 播放器从所属 panel context 取得 conversation；同一文档在不同对话中的预览是不同实例。静音或音量为 0 不计 audible |
| 将来新增播放器 | 必须复用统一媒体 hook 或 reporter | 创建实例时绑定 conversation，暂停、结束、出错、卸载都释放 |

不使用主窗口 `webContents.isCurrentlyAudible()` 做归属，因为主 renderer 同时承载多个对话。也不从资源 id、当前焦点或“被哪些对话引用”推断归属。

## Registry 与聚合

主进程 `ConversationAudioRegistry` 保存：

```text
playerInstanceId -> { conversationId, desired, applied, ownerRenderer }
conversationId   -> audiblePlayerCount
```

- 同一对话多个实例同时播放时只广播一次 `false -> true`；最后一个实例停止后才广播 `true -> false`。
- 起、停统一延迟 120 ms。实例在窗口内反转则取消旧 timer，过滤 seek、分段衔接和 Chromium 短促跃迁。
- 实例换 conversation 时先从旧对话原子移除，再进入新对话防抖；不得一份实例同时挂多个对话。
- Registry 只在最终布尔值变化时递增 `revision` 并广播。

## IPC 与渲染状态

- 播放器 → 主进程：`conversation-audio:source-state`，payload `{sourceId, conversationId, audible, kind}`。
- 播放器释放：`conversation-audio:source-release`，payload `sourceId`。
- 首次拉取：`conversation-audio:snapshot`，`invoke` 返回 `{revision, conversations}`。
- 增量广播：`conversation-audio:changed`，payload `{revision, conversationId, audible}`。

preload 只暴露 `flopsCore.conversationAudio.report/release/snapshot/onChanged`。`ChatTab` 先订阅增量再拉快照，并按单调 revision 丢弃旧结果，避免加载竞态。

## 生命周期

- **窗口关闭/renderer 崩溃**：主进程按 `event.sender.id` 记录 owner；`destroyed` 或 `render-process-gone` 一次性 release 该 renderer 的全部实例。
- **CoBrowser 页面关闭**：WebContents destroyed 与显式 window destroy 都 release 对应 source。
- **tab 切换**：Cocoder 文件 tab 离开时暂停视频；对话 tab 切换不篡改仍在播放的旧对话 TTS 归属。
- **播放器卸载或换 URL**：统一 hook 移除事件监听、上报 false 并 release source；`pause/ended/error/emptied/abort` 同样处理。
- **静音**：`muted`、`volume===0`、Electron `isAudioMuted()` 进入 stop 防抖；恢复且仍播放则重新 start。
- **应用退出**：清掉所有 timer、source 和 conversation count。

## UI

唯一落点是应用顶部的 `.conversation-tab`，不在侧边对话列表或项目列表重复显示。标题后放现有 Lucide `Volume2`，固定宽度、不挤占未读/任务状态语义；折叠 tab 也显示小号喇叭。图标带“正在播放声音”的可访问名称。

亮色未选 tab 使用现有强文字色，选中 tab 继承选中前景；暗色未选 tab 使用 `--color-text`，选中 tab 使用 `--chat-user-bubble-fg`，不新造暗色 RGB。

## 性能与风险

全部事件驱动，不监听 `timeupdate`、不轮询、不采样波形；开销只发生在播放布尔状态变化时。Electron 的 audible 判定本身有短暂延迟，再叠加 120 ms 是稳定性与响应速度的明确取舍。CoBrowser 在开始出声瞬间锁存展示对话；若页面在完全没有任何对话展示时自行发声，则不猜归属，也不显示喇叭。

## 验证矩阵

1. 同一对话同时播两个实例：停一个仍亮，停最后一个 120 ms 后灭。
2. 两个对话各有同一资源实例：只播放其中一个，只亮对应顶部 tab。
3. TTS 播放中切走：旧 tab 持续亮，尾音结束后灭。
4. Cocoder 视频开始、暂停、结束、切文件 tab、关播放器：状态均正确。
5. FlowDoc 视频解除静音播放后亮；静音、暂停、关闭预览后灭。
6. CoBrowser 有声网页开始/暂停、关网页 tab/窗口：状态均正确。
7. renderer reload/crash 与应用退出：无遗留 source，重载后的 snapshot 只恢复仍由主进程持有且确实出声的 CoBrowser 实例。
