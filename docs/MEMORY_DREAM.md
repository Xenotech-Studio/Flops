# Flops 记忆「Dream」机制 — 落地实现方案

> **状态**：落地规格（备份策略 §6.1 已定：全部保留、不轮替）
> **定位**：`MEMORY_SYSTEM_TECH.md` §7「睡眠」的落地实现，对齐 `ENCRYPTION.md` 零知识约束。
> **复用**：per-turn steward（`agent/memory_system/steward.py`）· 设备协助自主起 run 流水线（`server.py` §3059 `_bg_task_key_blobs` / §4428 `_maybe_spawn_background_run_for_task`）· transport 解密（`routers/agentf.py` `decrypt_with_transport_priv` + `set_active_kagent`）· keystash（`flops_agent.crypto/keystash.py`，phase-2 用）。

---

## 0. 一句话

Dream 是一个**每日定时 / 手动触发**的记忆整理 pass：通过**在线设备协助解密**拿到 K_agent（**不在服务端常驻**），跑一个 `mode=dream` 的 steward 变体，对分层记忆做 **GC / 压缩 / 去重 / 纠错**，**不碰 SOUL**。

设计取舍已定：
- 触发 = **每日凌晨 3AM 定时** + **手动 API**，两者别无其它（无「机会式搭车」）。
- **不做容量水位门控**（`should_dream`）——到点就跑，不看 long 用了多少。
- 手动 API 仅供开发/测试，**不上前端**。

---

## 1. 两种触发

| 触发 | 入口 | 说明 |
|---|---|---|
| **定时** | cron `0 3 * * *` → 内部 endpoint（§3） | 每日 3AM（服务器本地时区），无条件跑 |
| **手动** | `POST /api/agent/{agent_id}/dream`（§4） | 立刻跑一次，仅后端 |

两条最终都汇到同一入口：**拿到 K_agent → `run_dream()`**。区别只在「K_agent 从哪来」。

---

## 2. K_agent 获取的两条路（都不常驻）

```
                    ┌── 手动且调用方带 k_agent_wire（用户在线）→ 现场解，跳过设备往返（最快）
拿 K_agent ────┤
                    └── 定时 / 手动但无 wire → 设备协助：向在线设备要 wire（§5）
```

- **现场路径**（手动 + 在线）：endpoint body 带 `k_agent_wire`（同 chat_v2 形态）→ `decrypt_with_transport_priv`（已存在）→ `set_active_kagent(token)` → `run_dream()` → `clear_active_kagent(token)`。**零设备往返。**
- **设备协助路径**（定时必走）：见 §5。

两者都只把 K_agent 放进**本任务 contextvar**，跑完即清——**不落 standing 槽**，零知识「离线不可读」性质完整保留（详见 §8）。

---

## 3. 定时调度器 —— 选 cron，不选 systemd-timer，不用进程内循环

### 3.1 为什么不是进程内 asyncio 循环
这台机 ~20 个 uvicorn worker + `--reload`：进程内定时器会 ①每个 worker 各跑一份（~20× 放大）②每次 reload 被烧掉。**否决。**

### 3.2 为什么 cron 而非 systemd-timer
需求是「最稳定、最独立、少系统支架」：

| | cron | systemd-timer |
|---|---|---|
| 支架 | 一行 crontab | 要写 `.timer` + `.service`、`enable`、user service 还要 `loginctl enable-linger` |
| 与 init 耦合 | 无 | 依赖 systemd user session |
| 稳定性/普适 | 数十年、无处不在 | 好，但更多活动部件 |

→ **选 cron。** 它与应用完全解耦、无 unit 管理、reload 改代码丝毫不影响它。

### 3.3 结构：外部心跳 + 内部 endpoint + Redis 锁

```
cron:  0 3 * * *  curl -fsS -m 30 -XPOST \
         -H "X-Internal-Dream-Token: $TOK" \
         http://127.0.0.1:9994/internal/dream/tick  >> ~/flops_dream_cron.log 2>&1
            │  命中某一个 worker
            ▼
POST /internal/dream/tick （仅绑 127.0.0.1 + 内部 token）:
   1. SET NX  dream:tick:lock  EX 3000     ← 全局 tick 锁：只有一个 worker 干活，防重入
   2. 枚举「当前有在线执行端的用户」_users_with_online_executors()   ← 见 §9（小新增）
        （以在线设备为轴：设备协助必须有设备在线，天然跳过够不着的）
   3. 对每个这样的用户 → 列其 encrypted agents（user_agents SET）
        对每个 agent:
          - SET NX  dream:lock:{uid}:{aid}  EX <dream 超时>   ← 单 agent 锁：防手动+定时对撞
          - 起后台任务：设备协助拿 K_agent → run_dream()
          - 释放 agent 锁
   4. 释放 tick 锁
```

- **抗 reload**：cron 是外部进程，改代码不影响。
- **多 worker 去重**：tick 锁 + per-agent 锁两层 `SET NX` 天然选主。
- **时区**：用服务器本地时间的 3AM（单部署场景够用；多时区留 phase-2）。
- **无 `should_dream`**：到点对每个够得着的 agent 直接跑，不看容量水位。

---

## 4. 手动触发入口（仅后端）

```
POST /api/agent/{agent_id}/dream          （用户 access_token 鉴权）
   body 可选: { "k_agent_wire": "..." }    ← 调用方若已握有 K_agent 就带上
   ├─ 带 wire → 现场解 → run_dream()（返回 dream_run_id）
   └─ 无 wire → 设备协助路径；无在线设备 → 202/409「请在某台设备打开 App 后重试」
   → 202 { "dream_run_id": "...", "mode": "inline | device_assist" }
```

不上前端；开发期用 `curl` 触发验证。

---

## 5. 设备协助解密链路 —— 复用点与改动清单

### 5.1 复用（已在产，基本不动）
- `_bg_task_key_blobs()`：读 K_user 包裹的 blob、服务端不解。dream 只要 `k_agent_blob` → 新增瘦身版 `_agent_k_agent_blob(user_id, agent_id)`（按 agent 直读，不经会话）。
- `/api/ws/executor` 双向 WS + `_executor_ws_connections[(user,device)]`：下行通道现成。
- `_list_online_local_executors(user_id)`：在线设备名册现成。
- `decrypt_with_transport_priv` + `set_active_kagent`：wire→K_agent→contextvar 现成（`agent/identity_system/api.py`）。
- `_executor_ws_send_cancel_tool`：作为「服务端→指定设备发帧」的模板。

### 5.2 新增（少量）
1. **WS 消息类型**（服务端→设备）：
   `{"type":"compute_kagent_wire","request_id":R,"agent_id":A,"k_agent_blob":B}`
   设备回：`{"type":"kagent_wire","request_id":R,"wire":W}`
   或 `{"type":"kagent_wire_error","request_id":R,"error":...}`
2. **发送 + 等待助手** `_executor_ws_send_compute_wire(user, device, request_id, agent_id, blob)`，配 `request_id→asyncio.Queue` 的 pending map（照 `_executor_pending_tasks` 模式），带超时。
3. **设备能力位** `executor.crypto.kagent_wire`：老客户端不声明就不被选（照 `use_wsl` 的能力门控写法）。挑设备时过滤「在线 + 有此能力」。
4. **设备端 handler**：收 `compute_kagent_wire` → 本地 K_user 解 `k_agent_blob` → `RSA-OAEP(K_agent, transport.pub)` → 回 wire。（设备本就有「解 blob 算 wire」逻辑用于 background 自主起 run，此处复用同一段。）

> 注：dream **不**需要 `_maybe_spawn_background_run_for_task` 起一个 chat run，只借其中「wire→解→`set_active_kagent`」那一步，随后直接 `run_dream()`，比起 run 更轻。

---

## 6. Dream 核心逻辑

**与 per-turn steward 的关系：共用工具层 + 存储，换 prompt + 换 harness，不是全新 agent。**

- **共用**：`MEMORY_STEWARD_TOOLS`（`memory_read_file` / `memory_apply_edit`，已带容量回压）、`_apply_exact_replace`、`_resolve_memory_path`、storage 层、加密守卫 `_refuse_if_encrypted_no_kagent`。
- **不同**：新模块 `agent/memory_system/dream.py`，入口 `run_dream_sync(r, uid, agent_id, dream_run_id, budget)`；一套 `mode=dream` 的 system prompt（**编辑/园丁视角、全局视图**，而非 per-turn 的四步写手）；工具一次性放开 `day(今日) / recent / long` 三层读写（per-turn 是按 phase 裁的）。

执行步骤：
1. **守卫**：加密 agent 且 `get_active_kagent() is None` → 直接拒（复用 steward 判断）。
2. **备份**（§6.1）：惰性——在「即将做第一处实际修改」时，把 record 密文字段拷进快照键。
3. **载入全局视图**：解 long + recent + 近 7 日（+ 可选抽样对话印象）——已有 K_agent。
4. **整理循环（GC）**：
   - **long**：合并同类项、删 commit 短哈希 / 毫秒耗时 / 一次性调试噪声、对照 recent/day 去冗余，**压回 ≤ 80% cap** 给 per-turn 腾 headroom；
   - **跨层去重**：一条事实只留最合适一层，其余留指针；
   - **recent**：对照近 7 日裁过时叙事；
   - **今日 day**：清 `…（系统截断）` 残句（历史天受 `today_iso` 锁 + 7 天过期，v1 不修，见 §10）。
5. **SOUL**：**v1 不给 dream 暴露 SOUL 工具**，硬关。
6. **护栏**：`dream_run_id` 幂等、token 预算上限（超了优雅停、保留已改）、独立审计日志 `logs/llm_logs/{uid}/{...}_dream.log`（仿 memstew）、环境总闸 `FLOPS_MEMORY_DREAM=0`。

### 6.1 备份策略（全部保留，不设上限）

**机制**：拷贝 agent record 的密文字段（`memory_ciphertext` / `memory_recent_ciphertext`，可含 `soul_ciphertext`）到快照键——**拷密文不需 K_agent**，单份体量几百 KB。回滚 = 把某份快照密文写回 record（dream 自带一个几行的 backup/restore helper，快照/恢复模式与其它字段级恢复工具概念一致）。

**惰性拍照**：快照只在「本次 dream 即将做第一处实际修改」那一刻拍。**空跑 / 中止的 dream 不拍**——避免堆一串无改动的重复快照。因此每份快照都对应「某次真正改动前」的状态。

**保留策略：全部保留、带时间戳、不自动轮替。** 每次有改动的 dream 生成一份新快照 `agent:{uid}:{aid}:dreamsnap:{ts}`（`ts` 为 dream 触发时刻），历史快照一律保留、不删。

理由与取舍：
- **回滚窗口 = 无限**：任意一次历史 dream 前的状态都可精确恢复，彻底消除「坏 dream 被后续 dream 顶掉、好状态永久丢」的隐患（这正是 1 份 / 2 份方案的核心风险）。
- **代价 = 线性增长的存储**：每份几百 KB 密文、每日一份 → 一年约几十~一百 MB 量级/agent，当前完全可接受；且全为加密态。
- **不自动轮替 / 不设上限**：现在不做任何裁剪；**待数据确实装不下时再考虑缩减策略**（如「保留最近 N 份 + 每月 1 份冷归档」），届时纯运维动作、不影响 dream 逻辑。

快照键：`agent:{uid}:{aid}:dreamsnap:{ts}`（密文，同样加密态；`ts` 单调递增、天然按时间排序，回滚时列出可选恢复点）。

---

## 7. 失败处理与降级

| 情况 | 处理 |
|---|---|
| 定时、无设备在线 | 该 agent skip（`_users_with_online_executors` 已天然过滤）；无重试表，等次日 3AM |
| 手动、无设备且无 inline wire | 返回 202/409「当前无在线设备解锁记忆，请在某台设备打开 App 后重试」 |
| 设备回 error / wire 解不出（GCM 失败） | 中止，**不动记忆**（此时尚未拍快照、未改），记日志 |
| reload 打断 dream 中途 | 已先惰性备份 + 每次 `memory_apply_edit` 是原子写 → 部分完成安全；per-agent 锁过期后次日重跑（dream 重读当前态，近似幂等）。长 dream 的 keystash 续命留 phase-2 |
| 手动 + 定时对撞 | per-agent `dream:lock` `SET NX` 挡住第二个 |
| 长期无人在线 | dream 不跑 → 记忆继续累积，但**写满回压已保证不损坏**（超限拒绝而非静默砍尾），long 顶在 cap、per-turn 写被拒，等能跑时压回。可接受降级 |
| token 预算超 | 优雅停、保留已改、标 partial、次日续 |

---

## 8. 安全说明

- K_agent 只在 dream 运行期进 contextvar，**不落盘、不落 standing 槽**，跑完即清——暴露窗口 = 一次普通聊天，等价 `/proc/pid/mem`，不越 `ENCRYPTION.md` 爆炸半径。
- 设备协助意味着**服务端可在设备在线时主动发起解密**（chat_v2 是用户主动）。缓解：设备端仅对 `compute_kagent_wire` 且用途=dream 响应；可加用户开关「允许后台记忆维护」；可限频。
- 快照是密文拷贝，快照键同样加密；回滚走 dream 自带 restore helper。

---

## 9. 改动清单

**新增**
- `agent/memory_system/dream.py`（核心 + backup/restore helper）
- dream 的 system / user prompts（`mode=dream`）
- WS `compute_kagent_wire` 收发 + `request_id→Queue` pending map + `_executor_ws_send_compute_wire`
- `POST /api/agent/{id}/dream`（用户鉴权）
- `POST /internal/dream/tick`（绑 127.0.0.1 + `X-Internal-Dream-Token`）
- `_users_with_online_executors()`（枚举有在线执行端的用户；若无现成集合，用 executor 连接时维护的 Redis set 或扫描）
- cron 行（`0 3 * * *`）+ 内部 token 配置
- 设备端 `compute_kagent_wire` handler + 能力位 `executor.crypto.kagent_wire`

**修改（小）**
- `_agent_k_agent_blob(user_id, agent_id)` 瘦身版（读单个 agent 的 `k_agent_blob`）
- 挑设备时按 `executor.crypto.kagent_wire` 能力过滤
- Redis 键：`dream:tick:lock` / `dream:lock:{uid}:{aid}` / `agent:{uid}:{aid}:dreamsnap:*`

---

## 10. 分期

- **v1（本方案）**：定时 3AM + 手动 API，设备协助解密，dream 核心（备份 / GC / 去重 / 不碰 SOUL）+ 两层锁 + 降级。
- **phase-2**：dream 中途 reload 的 keystash 续命（`kagent:dream:{run_id}`，done 即 evict）· 历史天截断疤修复（放开 `today_iso` 锁做只读回看 + 定点重写）· dream 酌情微调 SOUL（§7 的「dramatic」，强约束 + 审计 + 一键回滚）· 「记忆整理摘要」用户可见 · 多时区睡眠窗口。

---

## 11. 配置项 / 环境变量

| 键 | 默认 | 说明 |
|---|---|---|
| `FLOPS_MEMORY_DREAM` | `1` | 总闸，`0/false/off/no` 关闭 |
| `FLOPS_DREAM_CRON`（cron 侧） | `0 3 * * *` | 触发时刻（服务器本地时区） |
| `X-Internal-Dream-Token` | — | `/internal/dream/tick` 的内部鉴权，仅 127.0.0.1 |
| `FLOPS_DREAM_LONG_TARGET_PCT` | `80` | long GC 压回的目标水位 |
| `FLOPS_DREAM_SNAPSHOT_KEEP` | `0` | 保留快照份数上限，`0`=全部保留、不轮替（§6.1） |
| `FLOPS_DREAM_MAX_TOKENS` | 待定 | 单次 dream token 预算上限 |

---

*本文为落地规格；§6.1 备份策略已定：全部保留、带时间戳、不轮替（`FLOPS_DREAM_SNAPSHOT_KEEP=0`）。*
