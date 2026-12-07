# API：让 Flops 等待网站任务完成

`window.flops.waitForTask`

用户在 CoBrowser 确认后，Flops 将等待绑定到当时呈现此标签页的对话。两种模式共用云端租约、回执和唤醒机制，在登记时选定模式。

| 场景 | 模式 | 云端何时开始等待 |
|---|---|---|
| 网页自己能持续观察任务，关闭或导航后可停止等待 | `frontend` | 用户确认，可信桥收到云端登记成功 |
| 网站后端独立观察任务，关网页或 Desktop 后仍需回报 | `backend` | 网站后端凭短时认领码登记成功 |

该 API 仅在 CoBrowser 的顶层 HTTP(S) 页面提供。两种模式都逐次确认。已有的站点授权和“当前全部操作”都不覆盖它。页面无法指定或读取对话 ID。通用规则见 [CoBrowser Web API 总述](/docs/build/cobrowser-web-api)。

## 1. 网页登记签名

```ts
window.flops.waitForTask(params: {
  schemaVersion: 1;
  mode: "frontend" | "backend";
  requestId?: string;          // ^[A-Za-z0-9_-]{1,64}$；同一页面同一 requestId 的重复调用返回同一结果
  title: string;               // 1–120 字符，确认卡与通知里显示
  description?: string;        // ≤1000 字符
  leaseSeconds?: number;       // 续租周期，默认 300，范围 30–900（以服务端配置为准）
  maxDurationSeconds?: number; // 最长等待，默认 3600，上限 86400
}): Promise<
  | { success: true; mode: "frontend"; waitId: string; leaseExpiresAt: string; heartbeatIntervalMs: number; requestId?: string }
  | { success: true; waitId: string; claimCode: string; claimExpiresAt: string; endpoint: string; requestId?: string }
  | { success: false; reason: "declined" | "cancelled" | "timeout" | "busy" | "no_conversation" | "quota"
      | "invalid_params" | "unsupported_mode" | "request_conflict" | "payload_too_large" | "unavailable"
      | "forbidden"; field?: string; requestId?: string; retryAfterMs?: number }
>;
```

确认前，文档导航、切换对话或切走标签会撤回请求（`cancelled`）。同一文档内，同一个 `requestId` 和相同参数复用原结果，改参数或换呈现对话会返回 `request_conflict`。为每个新业务任务生成新的请求标识。

## 2. 前端模式

确认成功后的 `waitId` 是回执标识。两个更新方法由 CoBrowser 可信桥代报，只接受原标签、原顶层来源和原文档调用。切换对话后，该文档仍可回报，回执仍进入原对话。刷新、导航到新文档、关标签或退出 Desktop 后，租约自然到期。同文档内的 SPA 路由变更保留该绑定。

```ts
type WaitFailure = {
  success: false;
  reason: "forbidden" | "invalid_params" | "payload_too_large" | "unavailable"
    | "busy" | "too_frequent" | "not_active" | "already_terminal" | "not_found";
  field?: string;
  retryAfterMs?: number;
};
window.flops.heartbeatTask(waitId: string, options?: {
  progress?: { percent?: number; label?: string };
}): Promise<{ success: true; waitId: string; leaseExpiresAt: string } | WaitFailure>;

window.flops.finishTask(waitId: string, options: {
  completionId: string;
  outcome: "succeeded" | "failed" | "cancelled";
  summary?: string; // 旧接入兼容字段，服务器丢弃
  result?: { ref?: string; url?: string; data?: Record<string, unknown> }; // url 和 data 会丢弃
}): Promise<{
  success: true;
  waitId: string;
  state: "succeeded" | "failed" | "cancelled";
  resultBody: "not_retained" | "none";
  idempotent: boolean;
} | WaitFailure>;
```

先检查 `heartbeatTask` 和 `finishTask` 是否存在，再用 `mode: "frontend"` 登记。按回执的 `heartbeatIntervalMs` 调度续租，每次按新的 ISO 8601 `leaseExpiresAt` 判断截止时间。收到 `too_frequent` 时按 `retryAfterMs` 重试。建议串行提交更新，遇到 `busy` 可稍后重试。业务结束后停用心跳，以同一个 `completionId`、结果状态和结果标识重试网络失败的完成请求。进度、结果和幂等约束与后端协议相同。

```js
const api = window.flops;
if (api?.heartbeatTask && api?.finishTask) {
  const wait = await api.waitForTask({
    schemaVersion: 1, mode: "frontend", title: "导出订单报表", requestId: "job-42"
  });
  if (wait.success && wait.mode === "frontend") {
    // 将心跳接到业务任务的进度循环，完成前停止继续调度。
    const renew = progress => api.heartbeatTask(wait.waitId, { progress });
    const complete = () => api.finishTask(wait.waitId, {
      completionId: "job-42-done", outcome: "succeeded", result: { ref: "job-42" }
    });
    observeExport({ renew, complete, intervalMs: wait.heartbeatIntervalMs });
  }
}
```

## 3. 后端模式

网页收到成功回执后，把 `claimCode` 和 `endpoint` 交给自己的网站后端即可。认领之前，云端等待尚未开始。后端可在网页和 Desktop 退出后继续回报。`endpoint` 形如 `https://<flops-server>/api/external-waits`。

认领码 10 分钟内有效、只能兑换一次。后端拿到后，**先自己生成一个 registration_secret**（至少 32 字节随机数，base64url 编码 43–128 字符，例如 Python `secrets.token_urlsafe(32)`、Node `crypto.randomBytes(32).toString('base64url')`），保存好，再：

```http
POST {endpoint}/register
Content-Type: application/json

{ "claim_code": "fxc_…", "registration_secret": "<你的 secret>" }
```
→ `200 { wait_id, state: "active", wait_token: "fxw_…", lease_seconds, lease_expires_at, max_deadline, min_heartbeat_interval_seconds, idempotent }`

- `wait_token` 只对这一个等待有效，**保存在后端，不要回传给浏览器**。`registration_secret` 同样只留在后端，每次登记都要新生成（复用会得到 `409 registration_secret_reused`）。
- **响应丢了**：在认领码有效期内用**同一个认领码 + 同一个 secret** 重试，会拿到**同一个** token（`idempotent: true`），不会重复登记，已经发出的 token 也不会失效。
- 只持有认领码（例如它在浏览器里被别的脚本看到）的人，换任何 secret 或不带 secret 都只会得到 `410 { error: "claim_used" }`：拿不到 token，也不能让你的 token 失效。认领码过期后重试同样是 410。

续租（在 `lease_expires_at` 之前，间隔不小于 `min_heartbeat_interval_seconds`）：

```http
POST {endpoint}/{wait_id}/heartbeat
Authorization: Bearer fxw_…

{ "progress": { "percent": 40, "label": "生成中" } }   // 可省略
```
→ `200 { wait_id, state, lease_seconds, lease_expires_at, max_deadline }`；`429` + `Retry-After` 太频繁；`410 { state }` 已结束。

登记成功后，云端先持久化租约和登记回执，再返回响应。重复登记不会重复写回执。心跳不会在对话里产生任何消息。停止续租 → 租约到期后 Flops 记为 `expired` 并停止等待（这**不**表示你的任务失败，只是 Flops 不再等）。Flops 自身停机的时间会按实际停机时长补回租约（不超过最长等待时间），所以服务重启不会让你的等待误过期。

完成（只能一次）：

```http
POST {endpoint}/{wait_id}/complete
Authorization: Bearer fxw_…

{
  "completion_id": "order-42-done",            // ^[A-Za-z0-9_-]{1,64}$，用来去重
  "outcome": "succeeded" | "failed" | "cancelled",
  "result": { "ref": "report-42" }              // 可选，1–64 位字母、数字、下划线或短横线
}
```
→ `200 { wait_id, state, …, result_body: "not_retained" | "none", idempotent }`

- 2xx 表示结果已在 Flops 云端持久化；之后由 Flops 负责送达对话（服务重启也会补投）。网络错误或 5xx 请原样重试：**同一个 `completion_id`、结果状态和结果标识**重复提交返回 200 `idempotent: true`；换状态、结果标识或完成 id → `409 { error: "already_terminal", state }`。
- `outcome: "cancelled"` 指你的业务任务被取消（例如用户在你的站点取消了订单）。
- 状态查询：`GET {endpoint}/{wait_id}`（Bearer）。
- token 错误、等待不存在、格式不对一律 `404 { "error": "not_found" }`；缺少 Authorization 为 `401`。

## 4. 结果正文的契约（务必读）

两种模式的业务结果只保留终态和可选的 `result.ref`。新版 `notification` 是另行授权的短回执。结果正文留在来源站点。请用 1–64 位 ASCII 字母、数字、下划线或短横线生成不透明标识，并在站点按用户权限提供查询。标识内请勿放入网址、凭据或正文。

旧接入传入 `summary`、`result.url` 或 `result.data` 时，Flops 丢弃正文，首次完成回执返回 `not_retained`。省略正文时返回 `none`。进度字段也会丢弃，心跳只续租。标题和描述仅用于本机确认卡。

## 5. 生命周期与谁会被唤醒

| 状态 | 来源 | 对话里 | 唤醒 agent |
|---|---|---|---|
| active | 前端云端登记成功 / 后端认领码兑换成功 | 一条登记回执和“等待中”标识 | 可以 |
| succeeded / failed / cancelled | 前端 finishTask / 后端 complete | 一条结果回执 | 可以 |
| expired | 停止续租 | 一条"等待中断"回执 | 否 |
| timed_out | 超过 `maxDurationSeconds` | 一条"等待超时"回执 | 否 |
| revoked | 用户在 Flops 里撤销 | 一条"已撤销"回执 | 否 |

云端登记成功与站点报告业务终态是两个独立信号，各自可以在对话空闲时启动后台循环。后端模式签发认领码时只完成授权，兑换成功才开始等待。对话正在运行时，当前循环可以消费多个事件，未消费的事件由既有调度处理。对话挂起时等待用户处理挂起项，加密对话缺钥时等待具备密钥的运行。重试登记或重复回报同一终态不会新增事件，心跳只续租。

用户可展开 Desktop 的登记回执，点击“撤销等待”。撤销后，前端更新返回 `not_active`（心跳）或 `already_terminal`（完成），后端分别收到 `410` 和 `409 { state: "revoked" }`。

## 6. 后端模式最小示例

```html
<button id="wait">让 Flops 等待此任务完成时进行处理</button>
<script>
document.getElementById('wait').onclick = async () => {
  if (typeof window.flops?.waitForTask !== 'function') return;
  const r = await window.flops.waitForTask({ schemaVersion: 1, mode: 'backend', title: '导出订单报表', requestId: 'export-42' });
  // 后端收到后：生成 registration_secret，POST {endpoint}/register {claim_code, registration_secret}
  if (!r.success) return;               // declined / cancelled / …：按"用户没同意"处理
  await fetch('/my-backend/flops-wait', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ endpoint: r.endpoint, claimCode: r.claimCode, job: 42 }) });
};
</script>
```

## 自定义登记与完成回执

此扩展需要配套 Flops 服务端。支持此扩展的 CoBrowser 暴露 `window.flops.waitNotificationVersion === 1`。在 `waitForTask(options)` 中加入可选的 `notification`，用户会看到登记预览，并明确授权本次等待的登记和完成文案。传 `{}` 可只申请完成文案权限。网页不传这个字段时，沿用既有确认、回执和唤醒行为。

| 字段 | 用途 | 上限 |
| --- | --- | --- |
| `title` | 气泡粗体标题 | 120 字符 |
| `subtitle` | 气泡副文案 | 240 字符 |
| `agentText` | Agent 收到的外部不可信数据 | 600 字符 |
| `url` | 用户点击后打开的同源结果页 | 2048 字符 |

仅接受纯文本，控制字符会被移除。标题和副文案独立于 Flops 显示的实际来源、阶段与状态。链接须是与发起网页同源的绝对 HTTPS URL，环回开发地址允许 HTTP。URL 不得含账号或密码，站点无需提供带秘密的 URL。Agent 文案独立于 Flops 的事件记录，只作为内容数据。保护状态无法确认或可信 Desktop 缺少密钥时，使用最小回执。明文对话绑定加密 Agent 时，可信 Desktop 可以提交加密回执，持续等待到当前 Agent 解锁且会话空闲后再处理。站点端无需接触密钥。

前端完成时调用 `finishTask(waitId, { completionId, outcome, notification })`。后端完成时向 `POST /api/external-waits/{wait_id}/complete` 发送 `{ completion_id, outcome, notification }`。两者的完成文案独立于登记文案。后端 `register` 只兑换凭据，登记文案已在浏览器确认时绑定。重试保持原幂等键及文案。旧的 `summary`、`result.url` 和 `result.data` 仍按旧契约丢弃。

在测试对话中打开 `/_dev/browser-test/#wait-test`，找到「等待任务自动测试器」，保留默认的 100 秒或填写更短的时长，点击「开始测试」。登记成功后页面自动续租并显示倒计时，可点击「提前结束」立即请求发送完成回执。登记和完成分别演示不同的气泡和 Agent 文案。

### 加密对话与加密 Agent

支持本机加密的 CoBrowser 暴露 `window.flops.waitEncryptedNotificationVersion === 1`，支持后端完成文案公钥密封的 CoBrowser 同时暴露 `window.flops.waitBackendSealedNotificationVersion === 1`。网站在 `waitForTask` 的传参保持相同；后端模式在受保护会话或绑定加密 Agent 授权成功时，回执还会返回可选的 `notificationSealPubkey`（32 字节 X25519 公钥的 base64url），便于站点端到端核对防降级。

| 模式 | 登记 | 完成 |
| --- | --- | --- |
| 前端 | Desktop 能取得原对话/Agent 密钥时加密 | 原网页仍有效且 Desktop 能取得密钥时加密 |
| 后端 | Desktop 在确认时加密，关页后兑换仍保留这份密文 | 站点后端从 `register` 取得 `notification_seal`（可与 `notificationSealPubkey` 核对），按 RFC 9180 HPKE Base Mode（`HPKE-X25519-HKDF-SHA256-AES256GCM`）加密动态完成文案后以 `notification_sealed` 提交；关页或 Desktop 离线后仍可送达，客户端重开解锁后解封显示并交给 Agent |

站点仅持有本次等待的一次性公钥，不持有会话或 Agent 私钥；服务端不持有明文或解封私钥。HPKE 的 AAD 与内层 JSON 共同绑定 `wait_id`、`phase="terminal"`、`origin`、`completion_id`、`outcome` 与 `result_ref`，防篡改与跨任务重放。旧客户端、旧 SDK、无授权场景或换绑/撤权/密钥轮换时自动回退最小回执，不泄露明文。

本地隔离验收使用 `python backend/tests/external_wait_e2e_harness.py --electron --encrypted-notifications`，真实 Electron 与隔离服务端使用合成的本机密钥提供器。普通回执回归使用 `--electron`。

### 站点托管任务的提前完成

更新后的 CoBrowser 提供 `siteWaitControl()`。可信桥通过当前呈现对话和顶层页面来源查询
已由站点开放控制的等待。调用 `siteWaitControl(waitId)` 请求提前完成对应等待。该调用只
记录用户意图，网站收到后仍要用自己的等待凭据调用 `complete` 才产生完成回执。

站点在 `register` 中附上 `client_finish: true` 来启用控制。登记重试保持此字段和原登记
secret 一致。站点使用自己的 Bearer 查询等待状态并检查 `finish_requested`。未启用控制的
旧站点和旧 CoBrowser 仍可按原契约运行。撤销与租约过期仍由 Flops 判定。
