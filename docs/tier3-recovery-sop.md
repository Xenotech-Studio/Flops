# Tier 3 用户密码恢复 SOP（离线 steven.key 手工）

**Status：内部流程文档。仅在 Tier 1（可信设备协助）+ Tier 2（opt-in 邮件 recovery key）都不可用时启用。**

参见 [`user-data-encryption-plan.md` §6](user-data-encryption-plan.md)。

---

## 触发条件

用户提了「忘密码恢复」工单 且：
- Tier 1 失败：用户没有其他已登录设备（K_user 在 localStorage 但他/她都登出/清掉了）
- Tier 2 失败：用户当初没勾「生成 recovery key 邮件」，或邮件丢了

只有同时满足才走 Tier 3。否则优先走 Tier 1/2 —— 这条路慢、重、需要 steven 本人在场。

---

## 角色与边界

- **用户**：提交工单，验明正身，等待 SLA
- **内部责任人**：导出 envelope，传给 boss；改密后 SRP 三件套换写 Redis
- **boss（steven）**：在隔离设备上用 steven.key 跑 helper 脚本，输出 K_user base64

⚠️ steven.key **不上生产、不上互联网设备**。整套恢复仅在 boss 持有的离线机器上完成。生产端只收 boss 传回来的 K_user 明文 base64（一次性）+ 重封后的 k_user_blob。

---

## 步骤

### 1. 用户身份核验
- 工单回复要求：用户 ID + 注册邮箱 + 注册时间附近的某些细节（最近一次登录的设备名 / 最近一次发消息的大致时间等）
- 比对 Redis `user:{uid}` 的 `email` 字段
- 必要时邮箱二次确认（发验证码到注册邮箱）

不满足 = 不放行。**没有任何捷径**。

### 2. 内部责任人：从 Redis 导出 envelope

```bash
# 在生产服务器上
redis-cli -n 7 GET "user:<uid>" | python3 -c '
import sys, json
u = json.loads(sys.stdin.read())
print("k_user_envelope:", u.get("k_user_envelope") or "<MISSING>")
print("srp_salt:", u.get("srp_salt") or "<MISSING>")
'
```

- 没有 `k_user_envelope` = 用户注册早于 Tier 3 envelope 上传（前 envelope-rollout 老账户）→ Tier 3 也救不回来，告知用户数据无法恢复（这种情况下用户其实也没有加密对话 / 加密 memory，能做的就是允许他重置密码继续用，丢失的只是加密数据）
- 有 envelope = 走第 3 步

把 `k_user_envelope` 这一个字段（base64 字符串）发给 boss。这是公钥包过的密文，传输无需加密通道（即便泄露，没 steven.key 也解不开）。

### 3. boss：在隔离设备解 envelope

⚠️ **离线设备**：拔网线 / 飞行模式 / 物理隔离的笔记本。

```bash
# 跑 scripts/tier3_recover.py 的 unwrap 模式
python3 tier3_recover.py unwrap \
    --priv /path/to/steven.key \
    --envelope-b64 '<paste k_user_envelope here>'
```

输出：`K_user base64`（44 字符）。

把这串 K_user base64 发回给内部责任人。

### 4. 内部责任人：与用户约定新密码

- 跟用户协商新密码（建议立即让用户改一个临时密码）
- 用户在前端 UI 输入新密码（不要让 admin 持有新密码）—— 此处的执行方法：
  - 选项 A：开一个一次性「密码重置」流程让用户在 UI 填新密码 → server 端有特殊端点接收新密码 + 一次性 token + 老 K_user → 计算新 SRP credentials + 重封 K_user_blob
  - 选项 B（更慢但更安全）：让用户当面或视频电话操作；admin 通过共享屏幕辅助

⚠️ 当前**选项 A 端点未实现**（参见下方"待实现"）。临时方案：admin 手工执行：

```bash
# 同样在隔离设备上跑 helper
python3 tier3_recover.py rewrap \
    --k-user-b64 '<paste K_user base64 from step 3>' \
    --user-id '<uid>' \
    --new-password '<new plaintext password, ask user verbally>'
```

输出：`new_salt`, `new_srp_verifier`, `new_password_envelope`, `new_k_user_blob` —— 4 个 base64/hex 字符串。

⚠️ admin **不能记录这套输出之外的任何东西**（密码、KDK 中间值都不许落地）。

### 5. 内部责任人：写回 Redis

```bash
# 在生产服务器上
redis-cli -n 7 GET "user:<uid>" | python3 -c '
import sys, json, redis
u = json.loads(sys.stdin.read())
# 替换 4 个字段
u["srp_salt"] = "<from step 4>"
u["srp_verifier"] = "<from step 4>"
u["password_envelope"] = "<from step 4>"
u["k_user_blob"] = "<from step 4>"
# 老的 password 明文（如果有）一并清掉
u.pop("password", None)
r = redis.Redis(host="127.0.0.1", port=6379, db=7)
r.set("user:<uid>", json.dumps(u, ensure_ascii=False))
print("WROTE")
'
```

### 6. 告知用户 + 强制其他设备登出

- 告知用户新密码（建议立即让他自己改一次以确保 admin 不知道）
- 触发 logout_all 把 user 所有 access_token 作废，强制其他设备重新登录

```bash
# 在生产服务器上
redis-cli -n 7 KEYS "access_token:<uid>:*" | xargs -r redis-cli -n 7 DEL
```

---

## 待实现 / 优化

- **一次性密码重置端点**（"步骤 4 选项 A"）：让用户在 UI 填新密码而不需要告诉 admin。需求详细设计 + auth 一次性 token + 单独权限路径
- **审计日志**：每次 Tier 3 恢复记录 (uid, timestamp, admin_id, ticket_id) 到独立审计表
- **自动化部分步骤**：第 2 步 + 第 5 步可以做成 helper 脚本（在生产服务器上跑，admin 只输 uid + Tier 3 包的 4 个字段）

---

## 失败模式

| 情况 | 结果 |
|---|---|
| 用户身份不能核验 | 工单驳回 |
| k_user_envelope 字段不存在 | 数据无法恢复（老账户没 envelope）；只能允许用户重置密码继续用，丢失加密数据 |
| envelope 解出但不是 32 字节 | 数据损坏，不可恢复 |
| 用户后悔 / 想要不改密码 | 取消恢复 = 什么都不动 |
