# 用户数据加密体系

> 密码管理的新决策、目标密钥隔离与已知旁路见 [COBROWSER-PASSWORD-MANAGER.md](./COBROWSER-PASSWORD-MANAGER.md)。本文的“密码永不上 server”“公司无持久解密能力”等历史概述不能作为对外保证：恢复信封、旧明文兼容接口和邮件恢复均有例外；运行密钥还可在内核 keyring 留存。密码库采用允许官方理论恢复的目标信任等级；本机 safeStorage 密码库已接入，现有聊天 K_user 的安全存储迁移与跨设备密码同步尚未实施。

本文描述 Flops **当前生产线上**的用户数据加密体系：消息内容、agent 长期记忆等用户隐私数据，在 Redis 与 wire 上都是密文；agent 运行时只在 LLM/工具循环的瞬间短暂拿到 K_conv 明文；密码本身走 SRP-6a 永不上 server。

> 落地节点：2026-05-17 全栈切到 SRP + envelope；2026-05-20 strip-plaintext 完成；后续多轮补加密字段（title / 印象段等）。
>
> 关联文档：[admin-debugging.md](./admin-debugging.md)（coding agent 工作手册）/ [tier3-recovery-sop.md](./tier3-recovery-sop.md)（Tier 3 离线恢复 SOP）。
>
> 实现以仓库当前代码为准。每一节后面给出对应文件入口；本文如与代码不符以代码为准并请同步更新本文。

---

## 1. 目标 / 不在范围 / Threat Model

### 目标

- **DB**：密文。拖 Redis dump 拿不到对话原文
- **wire**：密文（应用层加密，HTTPS 之上再一层）
- **agent 服务端循环**：能短暂拿到明文跑 LLM / 工具
- **用户前端显示**：现场解密成明文
- **承诺**：公司任何人都不具备**持久能力**解你的数据

### 不在范围

- **密码本身**：走 SRP-6a + boss envelope，独立子系统（见 §2 + §3）
- **元数据**：创建时间、消息计数、`user_id` / `conversation_id` 等保持明文，否则 admin / 列表 / 用量统计 / 索引全废
- **用户自己设备的安全**：XSS / 本地恶意软件 / 浏览器扩展等明确承认在边界之外

### Threat Model（从前到后强度递减）

| # | 攻击者能力 | 我们的态度 |
|---|---|---|
| 1 | 拖库 / 拿到 Redis dump / 拿到备份盘 | **全密文**，看不到任何用户内容 |
| 2 | 后台运维 / admin token 泄露 / API 凭证泄露 | **看不到原文**（包括 boss 自己日常） |
| 3 | ssh 上来但读不到 `/home/ubuntu/secrets/*` | 看不到原文 |
| 4 | ssh 上来且能读 `transport.priv` | 能解部分 wire 历史 → 间接拿到某些 K_conv → 能解某些对话 |
| 5 | 持有 `steven.key`（不加载在生产） | 能走 Tier 3 流程解一切；只有 boss 离线持有 |
| 6 | 攻破运行中的 uvicorn 进程 | 能解**当时活跃** session 的活跃对话；不能解历史 / 不活跃用户 |

---

## 2. 钥匙体系（4 层套娃）

```
用户脑子
   │  argon2id(password, salt) 派生
   ▼
KDK ─────────────────────────────┐
   │  AES-GCM                     │
   ▼                              │
K_user 密文（存 server）          │
   │（登录瞬间 client 用 KDK 解）  │
   ▼                              │
K_user 明文（client localStorage；server 从不持有）
   │  AES-GCM                     │
   ▼                              │
K_conv 密文（per 对话，存 server） │
   │（client 用 K_user 解出 K_conv 明文）│
   ▼                              │
消息内容 / 记忆文本 密文          │
                                  │
agent runtime: ←──────────────┐   │
  client 用 transport.pub 包 K_conv，server 用 transport.priv 解出，
  在 contextvar 里短暂持有 → 请求结束 evict
                                  │
boss recovery 路径（Tier 3 离线）: ←┘
  K_user 同时用 steven.pub 包一份 envelope 存 server；
  boss 用 steven.key 在隔离设备解出 K_user 救数据
```

### 每层钥匙

| 钥匙 | 类型 | 在哪 | 用途 | 谁能算 / 持有 |
|---|---|---|---|---|
| 密码 | 字符串 | 用户脑子 | 派生 KDK + SRP | 用户 |
| KDK | AES-256 | 派生即用，不持久 | 解 K_user 密文 | 用户（登录瞬间） |
| K_user | AES-256 | client localStorage；server 从不持有 | 解所有 K_conv 密文 | 用户浏览器 |
| K_conv | AES-256 per 对话 | client 内存；server contextvar（agent 跑时） | 解该对话内容 | 用户浏览器 + 跑时 server 进程 |
| K_agent | AES-256 per agent | 同 K_conv | 解该 agent 长期记忆 | 同 K_conv |
| transport.priv | RSA-4096 | `/home/ubuntu/secrets/transport.priv`，server 启动加载 | wire 上解 K_conv / K_agent 包 | server 进程 |
| transport.pub | RSA-4096 | 各 client localStorage 永久缓存 | 包 K_conv / K_agent 发 server | 公开 |
| steven.priv | RSA-4096 | `/home/ubuntu/secrets/steven.key`，**生产从不加载** | Tier 3 解 password envelope / K_user envelope | boss 离线 |
| steven.pub | RSA-4096 | 各 client + `backend/secrets/steven.pub`，全 commit 进仓 | 注册时包 password envelope + K_user envelope | 公开 |

### 代码入口

- AES-GCM 助手：[backend/flops_agent/src/flops_agent/crypto/aes.py](../../backend/flops_agent/src/flops_agent/crypto/aes.py)
- transport keypair：[backend/flops_agent/src/flops_agent/crypto/transport.py](../../backend/flops_agent/src/flops_agent/crypto/transport.py)
- boss envelope：[backend/subsystems/user_system/envelope.py](../../backend/subsystems/user_system/envelope.py)
- SRP + argon2 派生：[backend/subsystems/user_system/srp_helper.py](../../backend/subsystems/user_system/srp_helper.py)

---

## 3. 存储清单

| 位置 | 内容 |
|---|---|
| 用户脑子 | 密码 |
| client localStorage | `access_token`, K_user 明文, transport.pub 缓存 |
| client 内存（用到时） | K_conv 明文, K_agent 明文 |
| Redis user 表 | `username`, `srp_salt`, `srp_verifier`, `password_envelope`, `k_user_blob`, `k_user_envelope`（Tier 3 兜底）, `k_user_recovery_blob`（Tier 2 opt-in，可空） |
| Redis conversation 表 | conversation metadata（明文）+ `encrypted: bool` + `k_conv_blob`；`title_ciphertext`；消息列表每条的受保护字段是密文 |
| Redis agent 表 | agent metadata（明文）+ `k_agent_blob`；`soul_ciphertext` / `memory_ciphertext` / `memory_recent_ciphertext` / `memory_days_ciphertext` / `conversation_impressions_ciphertext` |
| server 文件系统 | `/home/ubuntu/secrets/transport.priv`（加载到进程）、`backend/secrets/steven.pub`（commit）；**`steven.key` 不在生产 server 上** |
| server 进程内存 | transport.priv（启动加载） + 当前活跃请求 contextvar 里的 K_conv / K_agent |

---

## 4. 关键流程

### 4.1 注册

```
client:
  salt = random 16B
  srp_password = argon2id(plaintext, salt, t=3, m=64MiB, p=4)
  verifier = SRP_g^x mod N
  password_envelope = RSA-OAEP(plaintext, steven.pub)
  K_user = random 32B
  KDK = argon2id(plaintext, salt)         # 复用同一 salt
  k_user_blob = AES-GCM(K_user, KDK)
  k_user_envelope = RSA-OAEP(K_user, steven.pub)        # Tier 3 兜底，必发
  k_user_recovery_blob = AES-GCM(K_user, recovery_secret) # Tier 2 opt-in，可空

POST /api/auth/register {
  srp_salt, srp_verifier, password_envelope,
  k_user_blob, k_user_envelope, k_user_recovery_blob?
}

client:
  K_user 写 localStorage
```

### 4.2 登录 / 冷启动

```
登录（浏览器有明文密码）:
  client → POST /api/srp/login/challenge {id}
  server → {session_id, salt, B}
  client: srp_password = argon2id(password, salt); 算出 A + M1
  client → POST /api/srp/login/proof {session_id, A, M1, device_name}
  server: 校验 M1 → 发 access_token；返回 user 记录里的 k_user_blob
  client: KDK = argon2id(password, salt); K_user = AES-GCM-decrypt(k_user_blob, KDK)
  client: K_user 写 localStorage

冷启动（localStorage 里有 access_token + K_user + transport.pub）:
  client: 直接拿 access_token 调 API；不重做 SRP；不重派生 KDK
```

代码：[backend/subsystems/user_system/srp_apis.py](../../backend/subsystems/user_system/srp_apis.py)。

### 4.3 用户发消息 / agent 跑

```
client 打开对话 X:
  GET /api/conversations/X → 拿 metadata + k_conv_blob + 消息密文列表
  K_conv = AES-GCM-decrypt(k_conv_blob, K_user)
  对每条消息: content = AES-GCM-decrypt(content_ciphertext, K_conv)
  渲染

client 发新消息（chat_v2）:
  ciphertext_msg = AES-GCM(明文, K_conv)
  k_conv_wire = RSA-OAEP(K_conv, transport.pub)
  POST /api/conversations/X/chat_v2 {
    message_ciphertext, k_conv_wire,
    k_agent_wire?  # 当 bound agent 是 encrypted 时
  }

server:
  K_conv = transport.priv 解 k_conv_wire
  set_active_kconv(K_conv) → contextvar 起效
  把 ciphertext_msg 直接落 Redis
  agent loop:
    decrypt_message_for_use → 喂 LLM → 拿响应 → encrypt_message_for_storage → 落库
    SSE 流：每个 chunk 在 generator 出口被 sse_crypto wrapper 包成 encrypted_chunk
  请求结束 / 异常 / streaming 终止: clear_active_kconv()

client 取响应（streaming 或后续 GET）:
  encrypted_chunk → 用本地 K_conv 解 → 显示
```

代码索引：
- 消息字段加解密：[backend/agent/conversation_system/message_crypto.py](../../backend/agent/conversation_system/message_crypto.py)
- SSE chunk wrapper：[backend/agent/crypto_system/sse_crypto.py](../../backend/agent/crypto_system/sse_crypto.py)
- contextvar 透传：[backend/agent/crypto_system/crypto_context.py](../../backend/agent/crypto_system/crypto_context.py)
- agent 记录加解密：[backend/agent/identity_system/crypto.py](../../backend/agent/identity_system/crypto.py)

### 4.4 新建对话

```
client:
  K_conv = random 32B
  k_conv_blob = AES-GCM(K_conv, K_user)
  POST /api/conversations/new { k_conv_blob, encrypted: true, ... }
```

### 4.5 改密

```
client（本地两个密码都在）:
  KDK_old = argon2id(老密码, salt)
  KDK_new = argon2id(新密码, salt)
  K_user = AES-GCM-decrypt(server 上的 k_user_blob, KDK_old)
  新 k_user_blob = AES-GCM-encrypt(K_user, KDK_new)
  新 verifier = SRP_g^x mod N (基于 argon2id(新密码, salt))
  新 password_envelope = RSA-OAEP(新密码, steven.pub)

POST /api/srp/change_password { 旧 SRP proof, 新 verifier, 新 k_user_blob, 新 envelope }
```

K_user 本身不变 → 所有 K_conv 不动 → 所有数据照常可读。

---

## 5. Wire 加密 = transport keypair

### 为什么要有

不在 wire 上加密，K_conv 明文会出现在 HTTP body 里 → nginx access log、Sentry、HTTP middleware、TLS-terminating proxy 都可能抓到 → 截获后能解对话密文。

### 方案

```
setup: server 生成 RSA-4096 keypair
  transport.priv → /home/ubuntu/secrets/transport.priv (mode 600, owner ubuntu)
  transport.pub  → GET /api/transport/pubkey 暴露；client 永久缓存

每次 client 上送 K_conv / K_agent:
  ciphertext = RSA-OAEP(key, transport.pub, SHA-256)

server: priv.decrypt(ciphertext) → 32B 原始 key
```

### transport.priv 泄露的 blast radius

| 攻击者拥有 | 能解什么 |
|---|---|
| transport.priv | 历史截获的 wire 包里那些 K_conv → 解那些对话 |
| transport.priv + Redis dump | 同上；DB 里的 `k_conv_blob` 用 K_user 包，仍解不开 |
| steven.key | 一切（Tier 3 全恢复路径） |

跟"拿了就能解所有 DB"的 master key 对比：**transport.priv 是辅助 key 不是万能 key**，这是它能放心放生产 server 上的根本理由。

### 跟 steven.key 的 key segregation

| | `steven.key` | `transport.priv` |
|---|---|---|
| 加载进 server 进程 | **从不** | **是**（启动即读） |
| 用途 | 终极后门 / Tier 3 恢复 | 日常运行 wire 解密 |
| 攻破 server 进程能拿到 | 拿不到 | 能拿到 |
| 谁持有 | 仅 boss 离线 | server 自己 |
| 保护方式 | 物理隔离（搬走） | 文件权限 + 运维规范 |

### transport key 轮换

罕见操作（怀疑泄露才轮换）。流程：

1. 生成新 keypair → 服务端同时持有 old + new priv（短期 fallback 期）
2. `/api/transport/pubkey` 返回 new pub
3. 强制全员 `access_token` invalidate → 用户重新登录 → 顺便拉新 pub
4. 过渡期结束后删 old priv

---

## 6. Recovery（三层兜底，iCloud-ADP 风格）

K_user 一旦无法解开就丢全部历史对话。采取 **N 把钥匙任一可解** 的多 wrap 模型，按"非侵入 → 侵入"排列：

### Tier 1：可信设备协助（默认）

- 用户其它已登录设备本地有 K_user 明文 → 它就是恢复因子
- 流程：邮箱二次验证 → server push 挑战到其它在线设备 → 用户在老设备确认 → 老设备用本地 K_user 帮新设备的 KDK_new 重封 K_user → 回传 server → 替换 `k_user_blob`
- 优点：完全 user-controlled；公司零参与；UX 仅次于"记得密码"
- 前提：用户至少还有一台之前登录过的设备没被清掉 localStorage

### Tier 2：注册时的 recovery key（opt-in，默认**不勾选**）

- 注册 / 改密 弹窗里有默认未勾选的复选框："生成恢复密钥并发到我的邮箱"
- 勾上 → 客户端生成 `recovery_secret` (32B) → `k_user_recovery_blob = AES-GCM(K_user, recovery_secret)` 上传 → server 把 `recovery_secret` 明文发邮件，**不持久存**
- 默认不勾选的理由：让"我的数据真的只有我能解"成为默认承诺；主动勾选 = 用户明确接受"这封邮件就是我的备用钥匙"

### Tier 3：工单 + boss 用 steven.key 手动恢复（极慢、纯手工）

- 触发：Tier 1 + Tier 2 都失效
- 完整 SOP：[tier3-recovery-sop.md](./tier3-recovery-sop.md)
- 关键边界：**生产 server 进程从不加载 steven.key**。envelope 入库只用公钥；解 envelope 的能力只存在于隔离设备上的手工流程

### 多 wrap 共存的实际效果

| 用户情况 | 能走哪条 |
|---|---|
| 记得密码 | 不用走 recovery |
| 忘密码 + 有其它登录态设备 | Tier 1（最优） |
| 忘密码 + 设备都没了 + 当初勾过 recovery key 且邮件还在 | Tier 2 |
| 忘密码 + 设备都没了 + 没勾 / 邮件丢了 | Tier 3（工单 + 慢） |
| 所有 server 都炸 + 没备份 | 真没了 |

---

## 7. K_conv / K_agent 在 server 内存的 lifecycle

```
chat_v2 请求进来
   ↓
transport.priv 解出 K_conv (+ K_agent if applicable)
   ↓
set_active_kconv() → contextvar
   ↓
keystash.put(kconv:{run_id}, K_conv)  ← 同步暂存到 kernel keyring（跨 reload）
   ↓
agent loop: 解消息 → 跑 LLM / 工具 → 加密响应 → 落库
   ↓
请求结束 / 异常 / streaming 终止
   ↓
keystash.evict(kconv:{run_id})  + clear_active_kconv()  ← finally 兜底
                                                          （SIGTERM 路径 skip evict）
```

设计要点：

- **contextvar 而不是全局 dict**：天然作用域到当前 asyncio task / 同步调用栈；evict 时机跟请求生命周期；不需要手动管 TTL
- **跨 task 不会泄漏**：agent 内部用 `asyncio.create_task` / `run_in_executor` 启新 context 时 K_conv 不会自动跟过去；需要的话调用方显式 `copy_context` 包一下
- **GET 路径的回环 save 兼容 K_conv 缺失**：见 [message_crypto.py](../../backend/agent/conversation_system/message_crypto.py) 头部 docstring 的"幂等 / 回环 save 容错"四态表

### 7.1 Hot-reload keystash —— 跨进程的 K_conv 续命

**问题**：contextvar 跟 asyncio task 同生死。uvicorn `--reload` 发 SIGTERM 后 task 被 cancel，K_conv 立刻消失；新进程的 [startup recovery sweep](./HOT-RELOAD-RESILIENCE.md) 无法续跑加密对话——历史上加密 conv 的 hot-reload resume 100% 失败 (`resume_failed`)。

**方案**：把 K_conv / K_agent 短暂暂存到 **Linux kernel user keyring (`@u`)**，per-UID 内存索引，跨进程跨 reload 存活。绝不落磁盘。

```
旧进程 chat_v2 进来：
  - decrypt_with_transport_priv(k_conv_wire) → K_conv 字节
  - set_active_kconv(K_conv) → 进 contextvar（本请求生命周期）
  - keystash.put(f"kconv:{run_id}", K_conv, ttl=3600)  ← 跨 reload 留底

旧进程正常完成 / LLM 异常：
  - _v2_worker.finally → run.finish() OK → keystash.evict(...)

旧进程 SIGTERM (reload)：
  - asyncio task cancel → _v2_worker.finally 跑到 `await run.finish()` 重抛
    CancelledError → 后面的 keystash.evict 不会执行 → key 保留

新进程 startup recovery sweep：
  - _chatv2_self_call_resume(meta):
      K_conv = keystash.take(f"kconv:{run_id}")  ← 原子 search+read+unlink
      set_active_kconv(K_conv)
      await chat_stream(internal_resume_run_id=rid)
  - chat_stream 的加密分支识别 contextvar 已有 K_conv → 跳过 k_conv_wire 必填检查
  - _ChatV2Run 创建处再次 keystash.put → resumed run 也能扛二次 reload
```

**钥匙体系细节**：

| 维度 | 选择 |
|---|---|
| 存储位置 | `@u` (KEY_SPEC_USER_KEYRING)，per-UID kernel 内存 |
| 权限取得 | 启动时 join 一个 throwaway 命名 session keyring 后 `keyctl_link(@u, @s)` —— 把 @u 拉进 possessed tree，否则 add_key 出来的 key 同 UID 也只能 VIEW 不能 READ |
| 索引 description | `flops:keystash:kconv:{run_id}` / `flops:keystash:kagent:{run_id}` |
| TTL | 3600s（覆盖最长对话；evict-on-success 让常驻集合保持极小） |
| Payload | 32B K_conv / K_agent 明文 |
| Fallback | libkeyutils 不在 / 失败 → keystash 整体降级 no-op，加密对话回到"reload 即 resume_failed"的历史现状，不影响非加密路径 |

**Threat model**：跟运行进程 contextvar 一档。同 UID 攻击者 `keyctl_print` 能拿到 == 同 UID 攻击者 `gdb attach` uvicorn 进程能拿到。**不引入** ENCRYPTION.md §1 threat model #6 之外的新攻击面：

| # | 攻击者能力 | 今天 | 加 keystash 后 |
|---|---|---|---|
| 1 | 拖 Redis dump | 全密文 | **不变** |
| 2 | admin / API 凭证泄露 | 看不到原文 | **不变** |
| 3 | ssh 但读不到 secrets | 看不到原文 | **不变** |
| 4 | ssh + 拿 transport.priv | 能解历史 wire | **不变** |
| 5 | steven.key | Tier 3 全恢复 | **不变** |
| 6 | 攻破运行进程 | 当时活跃 K_conv | 当时活跃 K_conv + 1h 内 reload 命中的活跃 K_conv（仍只活在内核 keyring 内存，不落磁盘） |

代码：

- 模块：[backend/agent/crypto_system/keystash.py](../../backend/agent/crypto_system/keystash.py)（ctypes 绑 libkeyutils）
- chat_v2 push：[server.py](../../server.py) `chat_stream` 在 `_ChatV2Run` 创建处
- chat_v2 evict：[server.py](../../server.py) `_v2_worker.finally`（SIGTERM 路径自动 skip 见上文）
- recovery sweep take：[server.py](../../server.py) `_chatv2_self_call_resume`

---

## 8. 加密字段清单（speed reference）

| 物理位置 | 字段 | 用什么 key |
|---|---|---|
| `conversation:{uid}:{cid}` `messages[]` | `content` / `reasoning_content` / `reasoning_seconds` / `tool_calls` | K_conv |
| `conversation:{uid}:{cid}` 顶层 | `title` | K_conv |
| `agent:{uid}:{aid}` | `soul` / `memory` / `memory_recent` / `memory_days` / `conversation_impressions` | K_agent |
| `user:{uid}` | `k_user_blob` / `k_user_envelope` / `k_user_recovery_blob` / `password_envelope` | 各自 KDK / steven.pub / recovery_secret |
| SSE wire | 每个 `data: {...}\n\n` 整包 | K_conv |

**明文路由字段**（不加密）：`user_id` / `conversation_id` / `agent_id` / `role` / `created_at` / `updated_at` / `message_count` / `display_name` / `call_name` / `version` / `encrypted` / `metadata` / `tool_call_id` / `name` / `_msg_id` / `_msg_index` / `isMeta` / 各 `*_blob` / `*_envelope`。

调试时要看用户内容的工作流见 [admin-debugging.md](./admin-debugging.md)。

---

## 9. 客户端最低版本网关

破坏性 server 变更（包括加密 schema 演进）通过 [backend/min_supported_versions.json](../../backend/min_supported_versions.json) 卡阈值。低于阈值的 client 请求 → server 返回 426 → 客户端进入升级遮罩。

当前阈值：

| 平台 | 最低版本 |
|---|---|
| web | 0.1.5 |
| desktop | 0.0.22 |
| mobile | 0.1.0 |
| cli | 0.0.22 |

`0.0.0` 表示不强制。`cli` 不直连 server，由 CLI 启动时主动拉 `/api/min_supported_versions` 自检。

---

## 10. 跟行业对照

| 行业方案 | 跟我们的关系 |
|---|---|
| AWS KMS / Vault Transit / Google KMS | "encryption at rest with central key"；刻意避开（不想要 master.key） |
| Signal / WhatsApp / iMessage | 真 E2EE，server 是哑管道；我们不行（server 必须跑 agent） |
| **iCloud Advanced Data Protection** | **最相似**：用户密码派生 + 多 wrap recovery + session-bounded server-side key holding |
| Bitwarden / 1Password | 同 iCloud ADP 模式 |
| TEE / Confidential Computing (Nitro / SEV-SNP) | 真正能压到"server root 也看不到"那一档；工程上 5-10x 复杂；未采用 |
| Threshold / Shamir | 多签 master key；运维体验糟，scale 不够，不值 |

**本方案 ≈ iCloud ADP 简化版 + 单一 server transport key wire 包裹**。如果未来要再紧一档：上 TEE。

---

## 11. 安全承诺（可直接写进隐私政策）

> 我们对您的对话内容和 AI 记忆采用四层密钥加密：
> - 数据库里所有消息内容都是加密后的密文
> - 每个对话使用独立的加密密钥
> - 您的主密钥由您的密码派生，公司服务器从不持久持有
> - 仅在 AI agent 实际为您处理任务的瞬间，服务器临时获得相应对话的密钥
> - 任务完成后密钥立即清除
>
> 这意味着：
> - 即使我们的数据库被攻破，攻击者无法读取您的数据
> - 公司任何后台运维人员都无法在数据库或 Redis 里看到您的对话原文
> - 仅持有特定恢复钥匙的有限技术负责人能在紧急情况下恢复数据
>
> 安全边界（诚实说）：
>
> **我们负责的**：
> - 前端代码不引入 XSS / 不引入恶意依赖 / 不在 client 写出会把密钥泄到 log、错误上报或 URL 里的 bug
> - 走 CSP、SRI、Secure + HttpOnly cookie、依赖审计 等标准浏览器侧防御
> - 服务端 secrets 文件权限、key segregation、不把 `steven.key` 加载进生产进程
>
> **我们无法防御的**：
> - 您的设备被恶意软件感染，或您安装的浏览器扩展窃取页面内容
> - 您的操作系统 / 浏览器自身被攻破
> - 您在他人电脑登录后没有登出
> - 运行中的服务器进程被实时攻破——攻击者可能拿到当时活跃用户活跃对话的密钥；历史对话和不活跃用户的数据仍然安全
