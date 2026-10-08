# Push Notifications：手机消息提醒策略

本文描述 Flops 当前的手机推送提醒做了什么、不做什么、以及前端用户与后端开发者各自能看到的部分。读者按角色分两段，但都不长。

适用范围：**FlopsMobile (iOS)**。Android / 桌面 / Web 端不走 APNs，本机制不覆盖。

---

## 这玩意儿是干嘛的

agent 在跑你看不到的事情时（你切到别的 app、锁屏、出门了），在**关键节点**拍一下肩膀让你回到对话。

不是任何事件都拍肩膀。我们只挑「用户继续推进对话必须回来一下」的三类。

---

## 三类事件（也就是会推的所有内容）

| kind | 什么时候推 | 标题 | 正文样例 | 点开跳到哪 |
|---|---|---|---|---|
| `need_confirm` | agent 想跑高危本地操作（如 `rm -rf`），安全检察员判定要用户确认 | "Flops 等你确认" / "Flops 高风险确认" | `本地命令待你回应` | 对应对话，自动滚到确认卡片 |
| `turn_done` | 一轮 agent 跑完且**耗时 ≥ 60 秒** | "Flops 已完成本轮" | `耗时 87 秒，可回到对话查看结果` | 对应对话 |
| `turn_failed` | 一轮 agent 出错或被打断（无耗时门槛） | "Flops 本轮中断" | 错误摘要前 80 字 | 对应对话 |

**没有的事件**（有意不推）：
- 单个 tool 跑完（噪音太大，agent 还在继续跑下一步）
- executor 掉线 / 重连
- 普通对话回复完成（< 60 秒的轮次）
- 命令明文出现在通知正文（避免锁屏泄漏）

---

## 什么时候**不会**推（抑制阶梯）

每条推送从触发到真正发出去要依次过 5 道闸门，**任意一道关上就 skip**。这是产品经理最该理解的部分：

```
1. kind ∈ {need_confirm, turn_done, turn_failed}        ← 白名单
2. 用户偏好里这一类没关 (默认全开)                      ← 设置页
3. 手机 app 不在前台 (foreground 时不打扰)              ← presence 上报
4. 同一对话同一类型最近没推过 (去重)                    ← Redis dedup
5. 该用户最近 1 分钟没推超过 6 条 (限速)                ← Redis rate
```

具体参数（写死在 `backend/subsystems/push_system/apns.py`）：

| 参数 | 值 | 解释 |
|---|---|---|
| `need_confirm` 去重窗 | 30 秒 | 同一对话 30 秒内只推一次 |
| `turn_done` 去重窗 | 120 秒 | 同一对话 2 分钟内只推一次 |
| `turn_done` 耗时阈值 | 60 秒 | 短轮次根本不推 |
| `turn_failed` 去重窗 | 60 秒 | |
| 前台 presence TTL | 90 秒 | 手机每 60 秒心跳，过期回退 unknown |
| 后台 presence TTL | 24 小时 | 切到后台立即上报，TTL 仅作兜底 |
| 全局限速 | 6 条 / 用户 / 分钟 | 极端 burst 时丢弃并打 log |

`presence == unknown`（从来没上报过 / 心跳超时）按"可推"处理 —— 我们宁可多推一条也不愿让用户漏掉真正等他的事。

---

## 用户怎么管

iOS 设置页 → "通知" 里有两层独立开关：

1. **iOS 系统权限** —— 关了就完全收不到任何通知（系统级闸门）
2. **Flops 应用内偏好** —— 三个独立开关：
   - 高危操作待确认
   - 本轮完成
   - 本轮中断

服务端的偏好是按**用户**存的（不是按设备），换 iPhone 重新登录后偏好仍然在。三个偏好默认**全开**。

设置页底部还有一个「发送测试通知」按钮，直接打 `/api/push/apns/debug`，用来验证整条通道是否畅通。

---

## 通知点开之后会发生什么（deep link）

每条 APNs payload 除了标准 `aps` 外，还塞了：

```json
{
  "aps": {...},
  "kind": "need_confirm",
  "conversation_id": "abc123",
  "review_id": "xxx",        // 仅 need_confirm
  "tool_name": "local_exec_command",
  "ts": 1714900000000
}
```

iOS 用户点开通知后，DeepLinkRouter 会 `reset` 导航栈到 `Main → Chat(conversationId)`，对话内部会自然加载到最新状态。

两条路径都覆盖：
- **热启动**（app 已在后台）：`onAPNsDeepLink` 事件 → 立即跳转
- **冷启动**（app 已被 kill）：`UNUserNotificationCenter` 在 `didFinishLaunching` 时拿到 response，原生侧 `cacheDeepLink` 缓存；RN bridge 起来后调一次 `getPendingApnsDeepLink()` 拉走

---

## 开发者落点

### 后端

唯一对外入口是 [backend/subsystems/push_system/apns.py](../../backend/subsystems/push_system/apns.py) 里的：

```python
async def push_event(redis_client, user_id, *, kind, title, body,
                    conversation_id=None, extra=None, dedup_ttl=60)
```

它内部依次过完上面那 5 道闸门，再给该用户**所有**已登记 device token 各发一条 APNs，410 Unregistered 自动清理失效 token。

`server.py` 三个调用点（用 `_spawn_apns_push` 包一层吞异常 + fire-and-forget）：

| 触发点 | 位置 | 关键条件 |
|---|---|---|
| `need_confirm` | [server.py: yield `safety_confirmation_required` 之后](../../server.py) | 在 `wait_sensitive_review_decision` 阻塞**之前** |
| `turn_done` | [server.py: 成功 `done` 信号之后](../../server.py) | 仅当 `total_duration >= 60` |
| `turn_failed` | [server.py: 异常 `done` 信号之后](../../server.py) | 无门槛 |

Redis 键空间：

| 键 | 类型 | 用途 |
|---|---|---|
| `flops:apns:tokens:{user}` | hash | device token 登记表（已存在，本次未改） |
| `flops:apns:presence:{user}` | string + TTL | 前台/后台标记 |
| `flops:apns:prefs:{user}` | hash | 三个 kind 的偏好 0/1 |
| `flops:apns:dedup:{user}:{conv}:{kind}` | string + TTL | 同对话同类型去重 |
| `flops:apns:rate:{user}` | counter + TTL | 全局限速窗口 |

新增 HTTP 路由：

- `POST /api/push/apns/presence` —— body `{state: "foreground"|"background"}`
- `GET /api/push/apns/prefs` —— 返回当前偏好
- `PUT /api/push/apns/prefs` —— body `{prefs: {need_confirm: true, ...}}`

### 移动端

| 文件 | 职责 |
|---|---|
| [BeaconReporter.tsx](../../FlopsMobile/src/notifications/BeaconReporter.tsx) | AppState → `/presence`；前台 60s 心跳，后台立即上报 |
| [DeepLinkRouter.tsx](../../FlopsMobile/src/notifications/DeepLinkRouter.tsx) | 冷启动 + 热启动两条 deep link 路径 |
| [NotificationSettingsScreen.tsx](../../FlopsMobile/src/screens/NotificationSettingsScreen.tsx) | 「提醒类型」3 个开关（乐观更新 + 失败回滚） |
| [AppDelegate.swift](../../FlopsMobile/ios/FlopsMobile/AppDelegate.swift) | `userNotificationCenter:didReceive:` 提取 userInfo → `cacheDeepLink` |
| [FlopsPushModule.swift](../../FlopsMobile/ios/FlopsMobile/FlopsPushModule.swift) | `cacheDeepLink` + `getPendingDeepLink` + `onAPNsDeepLink` 事件 |

### 调试

- **真机**：设置页「发送测试通知」→ `/api/push/apns/debug`
- **服务端 log**：grep `[apns] push_event` 能看到每次推送的 user / kind / sent / presence
- **被抑制的推送**也会进 log（`skipped=foreground|pref_off|deduped|rate_limited|no_token`）

---

## 已知边界 / 没做的

- **Android / 桌面 / Web 不覆盖**：APNs only。Android 后续若接 FCM，应当作独立通道接入（不复用 push_apns.py）。
- **没做 executor 掉线提醒**：刻意搁置，等真出现「用户漏掉了执行器问题」的反馈再说。
- **没做静音时段 (quiet hours)**：iOS 系统级"专注"模式已经够用；如果用户反馈深夜被叫醒，再考虑应用层加。
- **正文不带命令明文**：锁屏 banner 上不会出现 `rm -rf /etc`；想看具体内容必须点开进 app。这是隐私决策，不是技术限制。
- **同一用户多 device** 会**全部**收到，不去重（用户可能 iPhone + iPad 都开着，希望都响）。
