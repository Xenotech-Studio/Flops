# 用户数据加密方案

**Status：设计阶段，未实施**。本文是 2026-05-20 一次思维实验的整理；后续要落地需要先把"开放问题"那节里的几条拍掉。

---

## 1. 目标 / 不在范围

### 目标
给 conversation 消息内容、agent 长期记忆 等**用户隐私数据**做加密：
- DB 里：密文
- wire 上：密文（应用层加密，HTTPS 之上再一层）
- agent 服务端循环：能短暂拿到明文跑 LLM / 工具
- 用户前端显示：现场解密成明文
- 给用户的承诺："公司任何人都没有持久能力解你的数据"

### 不在范围
- **密码**：已经走 SRP-6a + boss envelope，这套独立、已落地
- 元数据（创建时间、消息计数、user_id 等）：**不加密**，否则 admin / 列表 / 用量统计 / 索引全废
- 用户**自己设备**的安全（XSS / 本地恶意软件 / 浏览器扩展）：明确承认在范围之外

### Threat Model
按防御强度从前到后：

1. 拖库 / 拿到 Redis dump / 拿到备份盘 → **应该全密文**
2. 后台运维 / 拿到 admin token 的人 / API access 凭证泄露 → **应该看不到原文**
3. ssh 上来但读不到 `/home/ubuntu/secrets/*` 的人 → **应该看不到原文**
4. 能 ssh 上来且能读 `/home/ubuntu/secrets/transport.priv`（日常加载到内存）→ 能解 wire 历史 → 间接拿到某些 K_conv → 能解某些对话
5. 持有 `/home/ubuntu/secrets/steven.key`（恢复后门，不加载）→ 能解一切（如果选 boss-envelope 兜底）
6. 攻破运行中的 uvicorn 进程 → 能解当时活跃 session 的活跃对话；不能解历史 / 不活跃用户

---

## 2. 钥匙体系（4 层套娃）

```
用户脑子
   │  argon2id 派生
   ▼
KDK ─────────────────────────────┐
   │  AES-GCM 加密                │
   ▼                              │
K_user 密文（存 server）          │
   │                              │
   │（登录瞬间 client 用 KDK 解）  │
   ▼                              │
K_user 明文（client localStorage 持久；server 从不持有）
   │                              │
   │  AES-GCM 加密                │
   ▼                              │
K_conv 密文（per 对话，存 server） │
   │                              │
   │（client 拿到 K_conv 密文，用  │
   │ 本地 K_user 解出 K_conv 明文）│
   ▼                              │
K_conv 明文 ─────────────────┐   │
   │                          │   │
   │  AES-GCM 加密             │   │
   ▼                          │   │
消息内容 / 记忆文本 密文       │   │
                              │   │
agent runtime: ←──────────────┘   │
  client 加密包 K_conv 用 transport.pub 寄给 server,
  server 用 transport.priv 解出 K_conv → 内存里短暂持有 → agent 跑完 evict
                                  │
boss recovery 路径（可选）: ←─────┘
  K_user 同时用 steven.pub 包一份 envelope 存 server
  → boss 用 steven.key 能解出 K_user 救数据
```

### 每层钥匙的角色

| 钥匙 | 类型 | 在哪 | 用途 | 谁能算 / 持有 |
|---|---|---|---|---|
| 密码 | 字符串 | 用户脑子 | 派生 KDK | 用户 |
| KDK | AES-256 | 派生即用，不持久 | 解 K_user 密文 | 用户（登录瞬间从密码派生） |
| K_user | AES-256 | client localStorage 持久；server **从不**持有 | 解所有 K_conv 密文 | 用户的浏览器 |
| K_conv | AES-256 per 对话 | client 内存（用到时算出来）；server 内存（agent 跑时） | 解该对话内容 | 用户的浏览器 + agent 跑时的 server 进程 |
| transport.priv | RSA-4096 | `/home/ubuntu/secrets/transport.priv`，server 启动加载 | wire 上解 K_conv 包 | server 进程 |
| transport.pub | RSA-4096 | 各 client localStorage 永久缓存 | 加密 K_conv 发给 server | 公开 |
| steven.priv | RSA-4096 | `/home/ubuntu/secrets/steven.key`（未来搬走），**生产从不加载**；仅在隔离本地设备手工恢复用 | 解密码 envelope + K_user envelope（Tier 3） | boss 离线持有 |
| steven.pub | RSA-4096 | 各 client + server，全 commit 进仓 | 注册时包密码 envelope + K_user envelope | 公开 |

---

## 3. 存储清单

| 位置 | 内容 |
|---|---|
| 用户脑子 | 密码 |
| client localStorage | access_token, K_user 明文, transport.pub 缓存 |
| client 内存（用到时） | K_conv 明文 |
| server Redis 用户表 | username, srp_salt, srp_verifier, password_envelope, **K_user 密文**, **K_user envelope** (可选) |
| server Redis 对话表 | conversation metadata（明文）, **K_conv 密文**, 消息列表（每条 content 字段是密文） |
| server Redis 记忆表 | agent metadata, **memory text 密文** |
| server 文件系统 | `/home/ubuntu/secrets/transport.priv`（加载到进程），`/home/ubuntu/secrets/steven.key`（不加载）, `*.pub` |
| server 进程内存 | 当前活跃用户的某些 K_conv 明文（agent 跑时） + transport.priv |

---

## 4. 关键流程

### 4.1 注册（用户在场，浏览器有明文密码）

```
client:
  K_user = random 32 bytes
  KDK = argon2id(password, salt, info='kuser')
  
  K_user_密文 = AES-GCM(K_user, KDK)
  K_user_envelope = RSA-OAEP(K_user, steven.pub)   # 可选，看 boss-recovery 决策
  
  POST /api/auth/register {
    srp_salt, srp_verifier, password_envelope,    # 现有
    K_user_blob: K_user_密文,                      # 新增
    K_user_envelope                                # 可选
  }

server:
  存 user 记录
  
client:
  K_user 进 localStorage
```

### 4.2 登录 / 冷启动

```
登录瞬间（浏览器有明文密码）：
  client:
    SRP-6a handshake (现有)
    KDK = argon2id(password, salt, info='kuser')
    取 server 上的 K_user_密文 → AES-GCM-decrypt(K_user_密文, KDK) → K_user 明文
    K_user 进 localStorage

冷启动（浏览器只 localStorage 里有 access_token + K_user + transport.pub）：
  client:
    用 access_token 做正常 API 调用
    不需要重做 SRP；不需要重派生 KDK；不需要重传 K_user
```

### 4.3 用户发消息 / agent 跑

```
client 打开对话 X：
  GET /api/conversations/X → 拿到 conv metadata + K_conv_密文 + 消息密文列表
  K_conv = AES-GCM-decrypt(K_conv_密文, K_user)
  对每条消息：content = AES-GCM-decrypt(message.content_密文, K_conv)
  渲染

client 发新消息：
  ciphertext_msg = AES-GCM(明文消息, K_conv)
  K_conv_wire = RSA-OAEP(K_conv, transport.pub)   # 给 agent 用
  
  POST /api/conversations/X/send {
    message_ciphertext: ciphertext_msg,
    K_conv_for_agent: K_conv_wire
  }

server:
  K_conv = RSA-OAEP-decrypt(K_conv_wire, transport.priv)
  把 ciphertext_msg 存 Redis（已经是密文，直接落地）
  内存里：dict[(user, conv)] = K_conv，TTL 跟"对话窗口打开"或"agent task 在跑"绑定
  agent loop 期间：
    解 ciphertext_msg → 喂 LLM → 拿响应 → AES-GCM(响应, K_conv) → 写 Redis
  agent task 完成：
    evict K_conv

client 取响应（streaming 或后续 GET）：
  收到密文 → 本地用 K_conv 解 → 显示
```

### 4.4 新建对话

```
client:
  K_conv = random 32 bytes
  K_conv_密文 = AES-GCM(K_conv, K_user)
  
  POST /api/conversations/new {
    K_conv_blob: K_conv_密文,
    （还有 conv metadata 等）
  }

server: 存到 conversation 记录
```

### 4.5 改密（用户在场，知道老密码 + 新密码）

```
client（本地有两个密码）：
  KDK_old = argon2id(老密码, salt)
  KDK_new = argon2id(新密码, salt)
  
  K_user = AES-decrypt(server 上的 K_user_密文, KDK_old)   # 用老 KDK 解出来
  新 K_user_密文 = AES-encrypt(K_user, KDK_new)            # 用新 KDK 重封
  
  POST /api/change_password { new SRP verifier, new K_user_blob }

K_user 本身不变；只是包装的 KDK 换了；所有 K_conv 不动；所有数据照常可读
```

### 4.6 忘密码恢复（需要 boss 或 邮箱-recovery 兜底）

详见 §6 "Recovery"。

---

## 5. Wire 加密 = transport keypair

### 为什么要有

不加密的话 K_conv 明文出现在 HTTP body 里 → nginx access log、Sentry、HTTP middleware、TLS-terminating proxy / CDN 都可能抓到 → K_conv 泄露 → 那对话密文可解。

### 选了 RSA-OAEP + server-side persistent keypair

```
setup: 服务器生成 RSA-4096 keypair
  transport.priv → /home/ubuntu/secrets/transport.priv (mode 600, owner ubuntu)
  transport.pub → 公开，client 拉一次缓存 forever

每次 client 发 K_conv 给 server：
  ciphertext = RSA-OAEP(K_conv, transport.pub, SHA-256)
  POST ciphertext (放在 request body 里)

server: RSA-decrypt(ciphertext, transport.priv) → K_conv
```

### 为什么不用 SRP 派生的 session key

讨论过用 SRP 副产品的 K 作为 transport key。问题：
- SRP K 只在登录瞬间产生
- 用户冷启动（用 access_token 直接打 API，没重做 SRP）→ server 进程内存里可能没 K（uvicorn 重启过 / TTL 过了）
- 拉链一旦断 → wire 加密用的 key 缺失 → 要么强制重新登录（UX 烂），要么 server 把 K 也持久化（变回方案 A）

RSA pubkey 方案没这个问题：transport.pub 可以永远缓存在 client，server priv 文件不丢就行。

### transport.priv 泄露的 blast radius（必须诚实）

如果 transport.priv 哪天泄露：
- 攻击者能解**所有过去截获的 wire payload**里的 K_conv 包 → 解出当时那些对话的内容
- 但 DB 里的 K_conv_密文（用 K_user 包的）他还是解不开
- 也就是说：拖 DB 没用；得"transport.priv + wire 截获"两个都有

跟 master.key 那种"拿了就能解所有 DB"的对比，transport.priv 是**辅助 key 不是万能 key**。这是它能放心放 server 上的根本理由。

### 跟 steven.key 的 key segregation

| | `steven.key` | `transport.priv` |
|---|---|---|
| 加载进 server 进程 | **从不** | **是**（启动即读） |
| 用途 | 终极后门 / 恢复 | 日常运行 wire 解密 |
| 攻破 server 进程能拿到 | 拿不到 | 能拿到 |
| 谁持有 | 仅 boss 离线 | server 自己 |
| 保护方式 | 物理隔离（搬走） | 文件权限 + 运维规范 |

行业标准 key segregation。

### transport key 轮换

罕见操作（怀疑泄露才轮换）。流程：
1. 生成新 keypair → 服务端同时持有 old + new priv（短期 fallback 期）
2. 让 server `/api/srp/transport-pubkey` 返回 new pub
3. 强制全员 access_token invalidate → 用户重新登录 → 顺便拉新 pub
4. 过渡期结束后删 old priv

---

## 6. Recovery（已定：三层兜底，iCloud-ADP 风格）

K_user 一旦无法解开就丢全部历史对话。我们走 **N 把钥匙任一可解** 的多 wrap 模型（iCloud Advanced Data Protection 同款），按"非侵入 → 侵入"排列三层：

### Tier 1：可信设备协助（默认；类似 iCloud trusted device）
- 概念：用户的其它**已登录设备**（手机 / 另一台电脑）就是它自己的恢复因子
- 每个登录过的设备本地都有 K_user 明文 → 它本身就可以作为 K_user 的"看门人"
- 流程草案：
  - 用户在新设备 / 忘密码态发起恢复
  - 邮箱二次验证通过 → server 推送一个挑战到该用户其它在线设备
  - 用户在老设备上确认 + 老设备用本地 K_user 帮新设备的 KDK_new 重封 K_user → 回传 server
  - server 替换 K_user_密文 字段
- 优点：完全 user-controlled；公司零参与；UX 仅次于"密码本来就记得"
- 前提：用户至少还有一台之前登录过的设备**没被清掉 localStorage**
- 拍定要求：设备身份要可寻址（push 通道 / 邮件兜底拉取）+ 确认 UI

### Tier 2：注册时的 recovery key（opt-in，默认**不勾选**）
- 注册 / 改密 弹窗里有一个 **默认未勾选** 的复选框："生成恢复密钥并发到我的邮箱"
- 勾了之后：
  - 客户端生成 recovery_secret = random 32 bytes
  - K_user_recovery_密文 = AES-GCM(K_user, recovery_secret)
  - 上传 K_user_recovery_密文 到 server
  - server 把 recovery_secret 明文发邮件给用户（"请妥善保存，重置密码时需要"）
  - **server 不持久存 recovery_secret 明文**
- 用户忘密码 + Tier 1 也用不上 → 邮箱 verify → 粘贴那封邮件里的 recovery_secret → 浏览器解出 K_user → 用新 KDK 重封
- 默认不勾选的理由：
  - 让"我的数据真的只有我能解"成为默认承诺
  - 主动勾选 = 用户明确表达"我接受这封邮件就是我的备用钥匙"
- UX：勾选框旁要有 "勾上就意味着这封邮件能解你所有数据；不勾上则没忘密码后备，请记好密码或保证至少一个登录态设备" 类的说明

### Tier 3：终极兜底 — 工单 + boss 用 steven.key 手动恢复（极慢、纯手工）
- 触发条件：Tier 1 + Tier 2 都失效（用户没其它设备 + 没勾过/找不到 recovery key 邮件）
- 流程：
  - 用户提交工单 + 验明正身（邮箱、注册信息、可能要 KYC）
  - 内部责任人把 K_user_envelope（注册时 RSA-OAEP(K_user, steven.pub) 存的那份）从生产 Redis 导出
  - 拿到一台**隔离的本地设备**（不联网、专用、用户离线持有 steven.key 的那台）→ 用 steven.key 解出 K_user
  - 用新密码派生 KDK_new → 重封 K_user → 把新 K_user_密文 写回 Redis
  - 全程**纯手动**，没有任何一段是生产代码自动跑的
- 这条路存在的唯一理由：**防永久数据丢失**。不是性能路径、不是常规路径，是消防斧。
- 用户预期管理：工单回复 SLA 写"较久"，让用户优先用 Tier 1/2

### steven.key 在业务代码里的地位（重要）
- 业务流程**不自动支持** steven.key 解密。生产 server 进程**从不加载** steven.key。
- envelope 入库（注册时把 K_user 用 steven.pub 包一份）是允许的——那只用公钥，公钥泄露无害
- 解 envelope 的能力只存在于 Tier 3 流程，且只在隔离设备上手工执行
- **当前后台 admin 用户表里的 "envelope 解码" 按钮属于临时测试工具**：
  - 它确实在生产 server 上加载了 steven.key 跑解密 → 违反上面那条原则
  - 上线前必须撤掉 / 改成"导出 K_user_envelope 到本地" 之类不解密的形态
  - 真正的恢复操作只在隔离设备上跑

### 多 wrap 共存的实际效果
| 用户情况 | 能走哪条 |
|---|---|
| 记得密码 | 不用走 recovery |
| 忘密码 + 有其它登录态设备 | Tier 1（最优） |
| 忘密码 + 设备都没了 + 当初勾过 recovery key 且邮件还在 | Tier 2 |
| 忘密码 + 设备都没了 + 没勾 / 邮件丢了 | Tier 3（工单 + 慢） |
| 所有 server 都炸 + 我们也没备份 | 真没了 |

---

## 7. K_conv 在 server 内存里的 lifecycle（开放问题）

```
agent task 开始
   ↓
client 发 K_conv (RSA-OAEP 包)
   ↓
server: decrypt → 存内存 dict[(user, conv)] = K_conv
   ↓
agent loop: 解消息 / 跑 LLM / 加密响应 / 落库
   ↓
agent task 完成
   ↓
server: evict K_conv

后续用户取响应时：
  纯密文搬运，不需要 K_conv
```

**关键问题**：evict 时机。三档：

| 选项 | K_conv 内存寿命 | wire 发送频率 | 安全 vs UX |
|---|---|---|---|
| **窗口绑定** | 用户对话窗口打开期间；切走 / 关 tab / 10 分钟 idle → evict | 每次打开对话发一次 | 紧 / 体感正常 |
| **task 绑定** | agent 跑这一轮的时长，跑完立即 evict | 每条消息都得重新发 | 最紧 / wire 发送频繁 |
| **session 绑定** | access_token TTL (30 天) | 每次冷启动后首次访问发一次 | 松 / wire 发送罕见 |

倾向 **窗口绑定**（中庸）。**未决**。

---

## 8. 现存数据迁移

当前 Redis 里 conversation 消息 + agent 记忆**都是明文 JSON**。要让加密生效，需要：

1. 每个老用户首次登录时（浏览器有密码），后台静默生成 K_user + 上传 K_user_密文 等
2. 老对话第一次被打开时，浏览器为之生成 K_conv + 把对话所有老消息加密 + 上传 K_conv_密文 + 消息密文
3. agent 长期记忆同上，per user

迁移要求"用户在场" → 全量迁移得跨多次用户登录，长尾用户的数据可能很久不迁移。

策略选项：
- A. 完全 lazy：用户登录才迁；老数据该明文继续明文
- B. 强制：所有用户上线都看到"数据加密升级中" loading 屏
- C. 分批 + 通知：邮件告知+一段窗口期

跟密码 strip-plaintext 是类似挑战，可复用思路。**未决**。

---

## 9. 跟行业对照

| 行业方案 | 跟我们的关系 |
|---|---|
| **AWS KMS / Vault Transit / Google KMS** | "encryption at rest with central key"；我们刻意避开（不想要 master.key） |
| **Signal / WhatsApp / iMessage** | 真 E2EE，server 是哑管道；我们不行（server 必须跑 agent） |
| **iCloud Advanced Data Protection** | **最相似**：用户密码派生 + 多 wrap recovery + session-bounded server-side key holding。我们的设计基本是它的简化版 |
| **Bitwarden / 1Password** | 同 iCloud ADP 模式 |
| **TEE / Confidential Computing** (Azure / AWS Nitro / AMD SEV-SNP) | 真正能压到"server root 也看不到"那一档；工程上 5-10x 复杂；我们没用 |
| **Threshold cryptography / Shamir** | 多签 master key；运维体验糟，我们 scale 不够，不值 |

**本方案 ≈ iCloud ADP 简化版 + 单一 server transport key wire 包裹**。

如果未来要再紧一档：上 TEE。其他都是同一原型内的微调。

---

## 10. 开放问题汇总（实施前必须拍）

| # | 问题 | 状态 / 选项 |
|---|---|---|
| ~~Q1~~ | ~~K_user recovery 怎么走~~ | **已定**（§6）：三层 — Tier 1 可信设备 / Tier 2 opt-in recovery key (默认不勾) / Tier 3 工单 + 隔离设备 steven.key 手工恢复 |
| Q2 | K_conv 内存 lifecycle | 窗口绑定 / task 绑定 / session 绑定 |
| Q3 | 现存数据迁移策略 | 完全 lazy / 强制 / 分批 |
| Q4 | transport.priv 是 RSA 还是 X25519 (ECIES) | RSA-4096 跟现有 steven.* 一致 / X25519 更现代但要引入新算法 |
| ~~Q5~~ | ~~K_user 也存一份 boss envelope 吗~~ | **已定**（§6 Tier 3）：是；但仅作为最末端兜底，业务代码不自动解，只在隔离设备手工跑 |
| Q6 | 性能：每次 Redis read/write 都加解密 GCM | 测一下 baseline / 加 LRU 缓存解密结果 |
| Q7 | 是否要"加密对话"和"明文对话"两类共存 | 全部加密 / 用户可选 |
| Q8 | streaming 响应怎么加密 | 一次性加密整个响应 / chunked AES-GCM |
| Q9 | search / FTS 怎么办 | 放弃 server-side full-text search / client-side 解后搜 / 维护明文倒排（部分妥协） |
| Q10 | 当前 Admin 的 envelope 解码按钮 | **要撤**：上线前移除 / 改为只能"导出 envelope 到本地"，真正解密只在隔离设备做 |

---

## 11. 工程量初估（拍定后）

| 模块 | 工时 |
|---|---|
| backend `data_crypto` 模块（KDK / K_user wrap / K_conv wrap / content encrypt） | 1-2 天 |
| backend wire decrypt (transport.priv 加载 + RSA decrypt 中间件) | 0.5 天 |
| Redis schema 改：消息 / 记忆字段从明文 JSON 变 ciphertext | 1 天 |
| `transport.priv` 生成 + commit `transport.pub` 公开端点 | 0.5 天 |
| JS SDK `data_crypto`（KDK / K_user / K_conv / content / pubkey 缓存） | 2-3 天 |
| 注册 / 改密 / 创建对话 / 发消息 流程改造（含浏览器侧） | 3-5 天 |
| 迁移脚本（明文 → 密文） | 2-3 天 |
| Recovery 流程（看 Q1 决策） | 2-5 天 |
| 测试 / 跨语言 cross-test | 3-5 天 |

总计大概 **2-3 周**全栈。

---

## 12. 安全承诺（按本方案能写到隐私政策里的话）

> "我们对您的对话内容和 AI 记忆采用四层密钥加密：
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
> - 运行中的服务器进程被实时攻破——攻击者可能拿到当时活跃用户活跃对话的密钥；历史对话和不活跃用户的数据仍然安全"

---

## 13. 落地计划（分阶段 rollout）

核心抓手：**所有客户端先吃下"能识别加密对话 + 不会崩"的那一版，再开放任何加密入口**。min-version gate 是这套迁移的安全阀。

### Phase 0 — server 端打地基（用户完全无感）

后端纯加法，不动任何现有路径：
- `backend/data_crypto/`：AES-GCM、KDK 派生、K_user wrap/unwrap、K_conv wrap/unwrap 工具函数
- `backend/transport/`：生成 `transport.priv`（mode 600，从不进 git）+ commit `transport.pub`；启动加载
- 新端点 `GET /api/transport/pubkey`（公开，client 一次缓存）
- Redis schema 扩字段（全 nullable）：
  - user 表加 `k_user_blob` / `k_user_envelope` / `k_user_recovery_blob`
  - conversation 表加 `encrypted: bool` / `k_conv_blob`
  - message 表加 `content_ciphertext` 字段，与现有 `content` 并存
- agent runtime 改造：识别 `conv.encrypted == true` 走 K_conv 内存 dict 路径，否则走老明文路径（**双轨容错是关键**，要靠测试不让老对话回归）
- conv list / metadata 接口照常返回，metadata 始终明文

### Phase 1 — 客户端"识别加密对话 + 不崩"版本（关键防御版本）

所有客户端（Flops Web / FlowDoc / FlowTask / FlowDrive / Mobile / Desktop GUI / Desktop CLI）一起发一版，内含：
- 遇到 `conv.encrypted == true` 但本地无 K_user → 弹模态："此对话已加密，请重新登录以解锁"（不崩，不空请求）
- 遇到 `conv.encrypted == true` + 本地有 K_user → 走完整加密流程（能力先就绪，UI 入口本阶段不开）
- 登录 / 改密 / 注册 流程升级：
  - 登录后额外查 `k_user_blob`；没有则生成 K_user + 上传，有则用 KDK 解出来写 localStorage
  - 改密重 wrap `k_user_blob`
  - 注册时直接生成 K_user + 上传 `k_user_blob`（recovery 字段视 Phase 3 进度同步）
- `transport.pub` lazy fetch + localStorage 缓存

**这一阶段不暴露任何"创建加密对话"入口**。目的：让全网客户端先具备"看到加密对话不崩 + 重新登录后能进入"的兜底能力。

完事后**把 `backend/min_supported_versions.json` 阈值拉到这一版**，强制所有人升级。此步必须早于 Phase 2，否则老客户端会撞到 `encrypted: true` 集体炸。拉闸前要核对每个产品 package.json / bundle 真的发到目标版本（参考 [[flops-min-version-gate]] 里的边界 bug）。

### Phase 2 — opt-in 创建加密对话（灰度小白鼠）

- 右键 / 长按 "+ 新建对话" 按钮 → 菜单出 "新建加密对话"
- 点击时本地预检：
  - 有 K_user？没有 → 弹 "请重新登录以启用加密功能" + 跳登录页
  - 有 transport.pub？没有 → 拉一次
  - 都齐 → 生成 K_conv → 上传 `k_conv_blob` → 进入对话
- 加密对话内：发消息走 ciphertext + RSA(K_conv, transport.pub)；接消息本地解
- 普通的 "+ 新建对话" 按钮行为不变，仍创建明文对话

灰度策略：自己当唯一小白鼠至少一周，再开给少数信任用户。重点收 argon2 时延、agent loop K_conv 取用频率、streaming 加密延迟、wire payload 体积。

### Phase 3 — recovery 三层落地

默认加密之前**必须**先把 recovery 跑通，否则一次忘密码 = 数据全失 = 心理事故。

| Tier | 工作量 | 建议时机 |
|---|---|---|
| **Tier 3**（工单 + 隔离设备 steven.key 手工恢复）| 写 SOP 文档 + 一个只在离线机器跑的 helper 脚本，不进生产代码 | 即刻可建，**最早就位** |
| **Tier 2**（opt-in recovery key 邮件）| 注册 / 改密弹窗加默认不勾的复选框 + 邮件模板 + 忘密码流程多一步 "粘贴 recovery secret" | Phase 3 主要工作 |
| **Tier 1**（可信设备协助）| 需要设备 push 通道（FCM / APNs / Web Push / Electron 内嵌通道）+ 老设备本地有 K_user 时的 "帮新设备重封" UI 流程 | 最复杂，独立排期，不阻塞 Phase 4 |

Tier 2 是 Phase 4 的硬前置。Tier 1 可以后补。

### Phase 4 — 加密变默认

- "+ 新建对话" 默认加密
- 右键菜单留 "新建明文对话（legacy）" 给特殊场景（公开分享 / 调试 / 用户主动选择）
- 老明文对话继续可读
- 可选：顶上一条提示 "您还有 N 个旧明文对话，点击此处了解迁移"（不强制）

切换前必须确认：Tier 2 已上 + 至少几个内测用户走过完整 "忘密码 → recovery → 重新进入" 演练。

### Phase 5 — 收尾

- 老明文对话迁移工具（用户登录态浏览器侧逐个加密 + 上传）
- 完成度到一定比例后，考虑去掉 "新建明文对话" 入口
- Server 端可以删除明文对话**写入**路径（保留**读**，给历史数据用）

### 横切关注点（贯穿所有阶段）

| 项 | 何时拍 |
|---|---|
| streaming 响应加密格式（一次整加密 / chunked AES-GCM） | Phase 0 末尾 |
| agent 长期记忆的 key shape（K_agent wrap 在 K_user 下，还是 per-conv K_conv 蔓延到 memory） | Phase 0 末尾 |
| GCM nonce 管理（避免复用 → 灾难） | Phase 0 编码时 |
| LLM provider 透传问题（OpenAI / Anthropic 仍要 plaintext prompt → 那一跳必然落地明文，须写进隐私政策） | Phase 2 上线前 |
| 跨池适用性：E-Store / Kiri4D 没有 conversation 概念，加密只对 Flops 有意义；K_user 基建是否要同步铺到另两个池 | Phase 1 前 |
| 客户端用户引导文案（"为什么有时要重新登录"） | Phase 1 |
| 撤掉当前 Admin envelope 解码按钮（Q10） | Phase 0 即可 |

### 高风险时刻 checklist

1. **Phase 1 推 min-version 拉闸前**：核对每个产品的 package.json / bundle 真的发到目标版本，别再撞 "changelog 顶 ≠ 实际发布" 的坑
2. **Phase 2 灰度首批**：第一个加密对话出 bug = 用户内容打不开 = 心理事故；自己当 sole guinea pig 至少一周
3. **Phase 4 默认开关切换前**：Tier 2 必须先上，且有真实用户演练过 recovery
4. **任何阶段加 GCM 加密点**：cross-check nonce 来源 = 单调或随机，绝不复用

---

## 修订记录

- 2026-05-20：初稿，整理自一晚思维实验
- 2026-05-20：§6 Recovery 拍定三层兜底（Tier 1 可信设备 / Tier 2 opt-in recovery key 默认不勾 / Tier 3 工单 + 隔离设备 steven.key 手工恢复）；明确 steven.key 在业务代码里"不自动支持"原则；Q1 + Q5 关闭；新增 Q10：撤掉 / 重做当前 Admin envelope 解码按钮
- 2026-05-20：§12 安全承诺改成"我们负责的 / 我们无法防御的"两段式；新增 §13 落地计划（6 个 phase + 横切关注点 + 高风险时刻 checklist）

