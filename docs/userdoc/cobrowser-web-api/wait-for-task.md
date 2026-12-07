# API：等待网站任务

`window.flops.waitForTask`

让运行在 Flops 内建浏览器（CoBrowser）中的网页，在用户逐次确认后，把一个异步任务登记到当时呈现该标签页的对话中；任务登记与完成时，Flops 将回执写入对话并按规则唤醒 Agent。

> 目前没有需要单独安装的官方 npm / PyPI SDK 包。网页端直接调用 CoBrowser 注入的 `window.flops` 接口；网站后端直接使用标准 HTTPS JSON 接口与标准 RFC 9180 HPKE（用于受保护会话和绑定加密 Agent 的动态完成文案密封）。

通用注入前提与脚本注意事项见 [初识 Cobrowser Web API](/docs/build/cobrowser-web-api)。

---

## 1. 模式选择与边界

两种模式共用云端租约、回执与唤醒机制，在调用 `waitForTask` 时选定，登记后不可切换。

| 场景 | 模式 | 云端何时开始等待 | 关网页或 Desktop / Core 离线后 |
| --- | --- | --- | --- |
| 网页自己能持续观察任务，关页或导航后允许停止等待 | `frontend` | 用户点击确认且可信桥收到云端登记成功 | 无法继续续租，租约到期后转为 `expired` |
| 网站后端独立观察任务，关页、退出 Desktop 或 Core 离线后仍需回报 | `backend` | 网站后端凭短时认领码调用 `/register` 成功 | 网站后端可继续续租并回报完成（含受保护会话/加密 Agent 的加密动态完成文案），客户端重连解锁后解封显示并触发 Agent |

**硬性安全边界：**

- 仅在 CoBrowser 的**顶层** `http:` / `https:` 普通 HTML 文档提供；子 `<iframe>` 与外部浏览器均不可用。
- **每次都需用户逐次确认**。已有的站点常驻授权（例如 `showDocument` / `insertReference` 的「总是允许」）永不覆盖 `waitForTask`。
- 网页与网站后端**无法指定、读取或探测**用户 ID、对话 ID 或 Agent 私钥；单次等待凭据（`fxc_…` 认领码、`fxw_…` Bearer token）只绑定这一次等待。
- 网站传入的 `title`、`subtitle`、`agentText`、`url` 一律视为**不可信外部数据**，不会替换 Flops 自身展示的真实来源、阶段与终态，也不会被当作系统指令执行。

---

## 2. 能力检测（必须做）

```js
const flopsApi = window.flops; // 普通 <script> 顶层不要写 const flops / let flops

const capabilities = {
  // 基础等待能力（后端模式必需）
  waitForTask: typeof flopsApi?.waitForTask === 'function',
  // 前端模式必需
  frontendMode: typeof flopsApi?.heartbeatTask === 'function'
    && typeof flopsApi?.finishTask === 'function',
  // 同源对话内提前结束控制（可选）
  siteWaitControl: typeof flopsApi?.siteWaitControl === 'function',
  // 登记/完成自定义文案授权扩展
  customNotification: flopsApi?.waitNotificationVersion === 1,
  // 客户端本地加密回执（受保护会话 / 绑定加密 Agent）
  encryptedNotification: flopsApi?.waitEncryptedNotificationVersion === 1,
  // 后端模式动态完成文案 HPKE 公钥密封（授权回执可返回 notificationSealPubkey）
  backendSealedNotification: flopsApi?.waitBackendSealedNotificationVersion === 1,
};
```

- 调用 `mode: "frontend"` 前，应同时确认 `heartbeatTask` 和 `finishTask` 存在。
- 仅在 `capabilities.customNotification` 为 `true` 时传入 `notification`（旧客户端不识别该扩展，或会回退到最小回执）。
- 仅在 `capabilities.backendSealedNotification` 为 `true` 且后端已实现第 5 节的 HPKE 密封时，才能在受保护会话和绑定加密 Agent 上投递后端动态完成文案。

---

## 3. 网页登记：`window.flops.waitForTask`

### 3.1 完整签名

```ts
type WaitNotificationInput = {
  title?: string;     // 气泡粗体标题，纯文本，≤ 120 字符
  subtitle?: string;  // 气泡副文案，纯文本，≤ 240 字符
  agentText?: string; // 交给 Agent 的外部不可信数据，纯文本，≤ 600 字符
  url?: string;       // 用户点击后打开的结果页，≤ 2048 字符，须与发起页同源
};

window.flops.waitForTask(params: {
  schemaVersion: 1;
  mode: 'frontend' | 'backend';
  requestId?: string;          // ^[A-Za-z0-9_-]{1,64}$；同文档同参数重试幂等
  title: string;               // 必填，1–120 字符，用于本机确认卡
  description?: string;        // 可选，≤ 1000 字符（允许换行与制表符），用于本机确认卡
  leaseSeconds?: number;       // 可选，正整数，默认 300，范围 30–900（且须大于最小心跳间隔）
  maxDurationSeconds?: number; // 可选，正整数，默认 3600，上限 86400
  notification?: WaitNotificationInput; // 可选；传 {} 表示仅申请完成文案授权，不附带登记文案
}): Promise<
  | {
      success: true;
      mode: 'frontend';
      waitId: string;
      leaseExpiresAt: string;      // ISO 8601 UTC
      heartbeatIntervalMs: number; // 建议心跳周期（毫秒）
      requestId?: string;
    }
  | {
      success: true;
      waitId: string;
      claimCode: string;           // fxc_...，默认 10 分钟有效，一次性
      claimExpiresAt: string;      // ISO 8601 UTC
      endpoint: string;            // 如 https://<flops-host>/api/external-waits
      notificationSealPubkey?: string; // 仅受保护会话/加密 Agent 授权了 notification 时返回：32 字节 X25519 公钥（无填充 base64url）
      requestId?: string;
    }
  | {
      success: false;
      reason:
        | 'declined'          // 用户在确认卡明确拒绝或按 Esc
        | 'cancelled'         // 确认前页面导航、切标签或切换对话导致撤回
        | 'timeout'           // 等待用户确认超过 180 秒
        | 'busy'              // 同标签已有待确认请求，或超过限流（每分钟 10 次 / 每文档 100 条历史）
        | 'no_conversation'   // 当前标签页未绑定到具体对话
        | 'quota'             // 达到并发等待配额（默认每对话 20 个、每用户 100 个）
        | 'invalid_params'    // 参数或 notification 校验失败，见 field
        | 'unsupported_mode'
        | 'request_conflict'  // 同文档复用 requestId 但参数或呈现对话变化
        | 'payload_too_large' // 序列化请求超过 16 KiB
        | 'unavailable'       // 桥接或服务端暂不可用
        | 'forbidden';        // 非允许来源或受限上下文
      field?: string;
      requestId?: string;
      retryAfterMs?: number;
    }
>;
```

### 3.2 授权、限流与 `notification` 文本规则

- **只在用户手势中调用**：同一标签页同时只能有 1 个待确认请求，每分钟最多 10 次；确认卡等待最长 **180 秒**。
- **幂等与冲突**：同一文档内重复使用同一 `requestId`、完全相同的参数且呈现对话未变时，返回同一 Promise / 结果；改动任意参数或切换对话后复用同一 `requestId` 返回 `request_conflict`。每个新业务任务请生成新的 `requestId`。
- **文案清洗规则**：`title`、`subtitle`、`agentText` 只接受纯文本，控制字符和双向格式控制字符（Unicode `Cc` / `Cf`）会被自动移除并裁剪首尾空白。
- **链接校验规则**：`notification.url` 必须是与发起网页**严格同源**的绝对 `https://` URL（本地环回开发地址如 `http://localhost` 允许 `http://`），不得包含用户名/密码、反斜杠或非可打印 ASCII 字符；不要把凭据或密钥放进 URL。
- **保护态授权**：在确认卡里，用户会看到本次登记文案预览并同时决定是否授权本次等待携带登记与完成文案。不传 `notification` 时不授予完成文案权限；传 `{}` 表示不显示登记自定义文案，但申请在完成时提交自定义完成文案。

---

## 4. 前端模式（`mode: "frontend"`）

确认成功后，CoBrowser 可信桥只接受**原标签页、原顶层来源、原文档与原会话**调用 `heartbeatTask` 和 `finishTask`。用户切到别的对话后，原文档仍可继续上报，回执仍进入授权时的原对话；同文档内 SPA 路由切换保留绑定；页面刷新、导航到新文档、关闭标签页或退出 Desktop 后，租约自然到期。

### 4.1 方法签名

```ts
type WaitFailure = {
  success: false;
  reason:
    | 'forbidden'         // 非原标签/原文档，或登记时未授权 notification 却在完成时传入
    | 'invalid_params'
    | 'payload_too_large'
    | 'unavailable'
    | 'busy'              // 同一个 waitId 有在途更新请求，应串行提交
    | 'too_frequent'      // 距上次心跳不足最小间隔，按 retryAfterMs 后重试
    | 'not_active'        // 已过期、超时或被用户撤销
    | 'already_terminal'  // 已终结且完成参数与首次不一致，或已被撤销
    | 'not_found';
  field?: string;
  retryAfterMs?: number;
};

window.flops.heartbeatTask(
  waitId: string,
  options?: { progress?: { percent?: number; label?: string } } // progress 仅用于兼容，服务端丢弃
): Promise<{ success: true; waitId: string; leaseExpiresAt: string } | WaitFailure>;

window.flops.finishTask(
  waitId: string,
  options: {
    completionId: string;                     // ^[A-Za-z0-9_-]{1,64}$
    outcome: 'succeeded' | 'failed' | 'cancelled';
    result?: { ref?: string };                // 可选，不透明业务标识 ^[A-Za-z0-9_-]{1,64}$
    notification?: WaitNotificationInput;     // 可选，需登记时已传入 notification（或 {}）
    // 兼容旧接入：summary / result.url / result.data 会被服务端丢弃（resultBody="not_retained"），新接入请勿传
  }
): Promise<
  | {
      success: true;
      waitId: string;
      state: 'succeeded' | 'failed' | 'cancelled';
      resultBody: 'not_retained' | 'none';
      idempotent: boolean;
    }
  | WaitFailure
>;
```

- 在受保护会话或绑定加密 Agent 中，前端模式的登记与完成 `notification` 均由本机可信 Desktop 自动加密，网页端传参方式与普通对话完全一致，无需接触密钥。

### 4.2 独立可运行最小示例（前端模式）

将以下 HTML 通过 HTTPS（或本地开发 `http://localhost`）打开在 CoBrowser 顶层标签页即可直接运行：

```html
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Flops 前端等待模式最小示例</title>
</head>
<body>
  <button id="start" disabled>开始任务并让 Flops 等待</button>
  <button id="finish" disabled>提前完成任务</button>
  <pre id="log"></pre>

  <script>
    const flopsApi = window.flops;
    const startBtn = document.getElementById('start');
    const finishBtn = document.getElementById('finish');
    const logEl = document.getElementById('log');
    const appendLog = (msg) => { logEl.textContent += `[${new Date().toISOString()}] ${msg}\n`; };

    const canUseFrontendWait =
      typeof flopsApi?.waitForTask === 'function' &&
      typeof flopsApi?.heartbeatTask === 'function' &&
      typeof flopsApi?.finishTask === 'function';

    if (canUseFrontendWait) {
      startBtn.disabled = false;
      appendLog('检测到 CoBrowser 前端等待能力。');
    } else {
      appendLog('当前不在支持前端等待模式的 CoBrowser 顶层页面中。');
    }

    let currentWait = null;
    let heartbeatTimer = null;
    let workTimer = null;

    function clearTimers() {
      if (heartbeatTimer) { clearTimeout(heartbeatTimer); heartbeatTimer = null; }
      if (workTimer) { clearTimeout(workTimer); workTimer = null; }
    }

    function scheduleHeartbeat(waitId, delayMs, baseIntervalMs) {
      heartbeatTimer = setTimeout(async () => {
        if (!currentWait || currentWait.waitId !== waitId) return;
        const res = await flopsApi.heartbeatTask(waitId);
        if (res.success) {
          appendLog(`续租成功，新租约截止：${res.leaseExpiresAt}`);
          scheduleHeartbeat(waitId, baseIntervalMs, baseIntervalMs);
          return;
        }
        if (res.reason === 'too_frequent') {
          const waitMs = Math.max(1000, Number(res.retryAfterMs || baseIntervalMs));
          appendLog(`心跳偏频，${waitMs}ms 后重试`);
          scheduleHeartbeat(waitId, waitMs, baseIntervalMs);
          return;
        }
        if (res.reason === 'busy' || res.reason === 'unavailable') {
          appendLog(`续租暂时受阻（${res.reason}），3s 后重试`);
          scheduleHeartbeat(waitId, 3000, baseIntervalMs);
          return;
        }
        // not_active / already_terminal / not_found / forbidden
        appendLog(`停止续租：${res.reason}`);
        clearTimers();
        currentWait = null;
        startBtn.disabled = false;
        finishBtn.disabled = true;
      }, delayMs);
    }

    async function completeCurrentTask(trigger) {
      if (!currentWait) return;
      const { waitId, jobId, allowNotification } = currentWait;
      clearTimers();
      finishBtn.disabled = true;

      const completionId = `${jobId}-done`;
      const payload = {
        completionId,
        outcome: 'succeeded',
        result: { ref: jobId },
      };
      if (allowNotification) {
        payload.notification = {
          title: trigger === 'early' ? '导出任务已提前完成' : '导出任务已完成',
          subtitle: `任务 ${jobId} 共生成 128 条记录（${trigger === 'early' ? '手动提前结束' : '自然完成'}）`,
          agentText: `站点报告任务 ${jobId} 已完成（触发方式：${trigger}），结果编号 ${jobId}，可提示用户查看结果页。`,
          url: `${location.origin}/reports/${jobId}`,
        };
      }

      // 网络或桥接抖动时，用完全相同的 completionId / outcome / result / notification 重试以保证幂等
      for (let attempt = 1; attempt <= 3; attempt++) {
        const res = await flopsApi.finishTask(waitId, payload);
        if (res.success) {
          appendLog(`完成已持久化：state=${res.state}, idempotent=${res.idempotent}`);
          break;
        }
        appendLog(`第 ${attempt} 次提交完成失败：${res.reason}`);
        if (!['busy', 'unavailable'].includes(res.reason) || attempt === 3) break;
        await new Promise((r) => setTimeout(r, 1500));
      }

      currentWait = null;
      startBtn.disabled = false;
    }

    startBtn.addEventListener('click', async () => {
      startBtn.disabled = true;
      const jobId = `job_${Date.now()}`;
      const allowNotification = flopsApi.waitNotificationVersion === 1;
      const req = {
        schemaVersion: 1,
        mode: 'frontend',
        requestId: `req_${jobId}`,
        title: '导出本月订单报表',
        description: '预计耗时 30 秒，完成后回传结果编号与摘要。',
        leaseSeconds: 60,
        maxDurationSeconds: 600,
      };
      if (allowNotification) {
        req.notification = {
          title: '正在导出本月订单报表',
          subtitle: `任务编号 ${jobId}`,
          agentText: `站点已登记前端导出任务 ${jobId}，正在生成报表。`,
          url: `${location.origin}/reports/${jobId}`,
        };
      }

      appendLog('请求用户确认等待…');
      const wait = await flopsApi.waitForTask(req);
      if (!wait.success || wait.mode !== 'frontend') {
        appendLog(`未登记：reason=${wait.reason}${wait.field ? ` (${wait.field})` : ''}`);
        startBtn.disabled = false;
        return;
      }

      currentWait = { waitId: wait.waitId, jobId, allowNotification };
      finishBtn.disabled = false;
      appendLog(`登记成功：waitId=${wait.waitId}，心跳间隔=${wait.heartbeatIntervalMs}ms`);
      scheduleHeartbeat(wait.waitId, wait.heartbeatIntervalMs, wait.heartbeatIntervalMs);

      // 模拟 25 秒后自然完成
      workTimer = setTimeout(() => { void completeCurrentTask('natural'); }, 25000);
    });

    finishBtn.addEventListener('click', () => { void completeCurrentTask('early'); });
  </script>
</body>
</html>
```

---

## 5. 后端模式（`mode: "backend"`）与受保护动态完成文案

后端模式适合在用户关闭网页、关闭 Desktop 或 Core 离线后，仍需要由网站后端持续跟踪任务并向 Flops 回报结果的场景。

### 5.1 网页到网站后端的交接

用户确认后，`window.flops.waitForTask` 返回：

```json
{
  "success": true,
  "waitId": "xw_...",
  "claimCode": "fxc_...",
  "claimExpiresAt": "2026-12-07T08:40:00Z",
  "endpoint": "https://flops.xenotech.studio/api/external-waits",
  "notificationSealPubkey": "<可选，32 字节 X25519 公钥，43 字符无填充 base64url>"
}
```

网页仅把 `{ endpoint, claimCode, notificationSealPubkey }` 连同自己的业务任务 ID 发给网站后端：

- **SSRF 防护（网站后端必做）**：网站后端在向外发起任何请求前，必须校验 `endpoint` 属于允许的 HTTPS Flops 服务端来源且路径为 `/api/external-waits`（生产环境禁止接受内网地址或任意重定向）。
- **切勿在认领前假定等待已生效**：云端等待直到 `POST {endpoint}/register` 返回 `200` 才正式进入 `active`。

### 5.2 兑换认领码：`POST {endpoint}/register`

认领码默认 10 分钟有效、只能绑定一次。网站后端收到后，**每次必须现生成一个全新的 `registration_secret`**（至少 32 字节安全随机数，无填充 base64url 编码，长度 43–128 字符，如 Python `secrets.token_urlsafe(32)` 或 Node.js `crypto.randomBytes(32).toString('base64url')`），持久保存后再请求：

```http
POST {endpoint}/register
Content-Type: application/json

{
  "claim_code": "fxc_...",
  "registration_secret": "<43–128 字符随机 base64url>",
  "client_finish": true
}
```

- `client_finish`：可选布尔值，默认 `false`。设为 `true` 时，允许同源对话内的页面通过 `window.flops.siteWaitControl(waitId)` 向你的后端发出「提前结束」请求（见 5.6 节）。
- `register` **不接受**任何 `notification*` 字段（传入会返回 `400 invalid_params`）；登记文案已在浏览器确认时绑定。

成功响应 `200 OK`：

```json
{
  "wait_id": "xw_...",
  "state": "active",
  "wait_token": "fxw_...",
  "lease_seconds": 300,
  "lease_expires_at": "2026-12-07T08:35:00Z",
  "max_deadline": "2026-12-07T09:30:00Z",
  "min_heartbeat_interval_seconds": 10,
  "idempotent": false,
  "finish_requested": false,
  "notification_seal": {
    "v": 1,
    "alg": "HPKE-X25519-HKDF-SHA256-AES256GCM",
    "pubkey": "<43 字符无填充 base64url>",
    "wait_id": "xw_...",
    "phase": "terminal",
    "origin": "https://your-site.example"
  }
}
```

字段说明与错误语义：

- `wait_token` 与 `registration_secret` **只能保存在网站后端，绝不回传给浏览器，绝不写入日志**。
- `finish_requested` 仅在启用 `client_finish: true` 时返回。
- `notification_seal` 仅当本次等待在受保护会话或绑定加密 Agent 上授权了自定义文案、且当时未发生撤权或绑定变化时返回。
- **幂等重试**：如果 `register` 响应在网络中丢失，在认领码过期前用**完全相同的 `claim_code` + `registration_secret` + `client_finish`** 重试，会返回 `200` 与同一个 `wait_token`（`idempotent: true`），不会重复写登记回执。
- **常见错误码**：
  - `409 registration_secret_reused`：复用了其他等待用过的 `registration_secret`。
  - `409 registration_conflict`：同一认领码与 secret 重试时改动了 `client_finish`。
  - `410 claim_used`：认领码已被绑定，而本次未使用原 `registration_secret`（防止浏览器里窃取认领码的脚本劫持或废止你的 token）。
  - `410 claim_expired`：认领码已过期。
  - `404 not_found`：认领码不存在或格式非法。

### 5.3 续租心跳与状态查询

**续租：**

```http
POST {endpoint}/{wait_id}/heartbeat
Authorization: Bearer fxw_...
Content-Type: application/json

{}
```

- 建议在 `lease_expires_at` 之前、且间隔不小于 `min_heartbeat_interval_seconds`（默认 10 秒）时发送；可省略 body 或传 `{}`（兼容字段 `progress` 会被服务端丢弃，心跳不会在对话中产生消息）。
- 返回 `200 { wait_id, state, lease_seconds, lease_expires_at, max_deadline, finish_requested? }`。
- `429` + `Retry-After` 头表示过于频繁；`410 { error: "not_active", state }` 表示等待已结束（如 `expired`、`timed_out`、`revoked` 或已完成）；`401` 缺少 Authorization；`404 { error: "not_found" }` token 错误或等待不存在。
- **Flops 服务停机补偿**：Flops 服务端重启或停机期间，活跃租约会按实际停机时长自动顺延（不超过 `max_deadline`），避免服务端重启导致误过期。

**状态查询：**

```http
GET {endpoint}/{wait_id}
Authorization: Bearer fxw_...
```

- 返回 `200 { wait_id, state, lease_seconds, lease_expires_at, max_deadline, finish_requested? }`。

### 5.4 提交完成：`POST {endpoint}/{wait_id}/complete`

```http
POST {endpoint}/{wait_id}/complete
Authorization: Bearer fxw_...
Content-Type: application/json

{
  "completion_id": "job-42-done",
  "outcome": "succeeded",
  "result": { "ref": "job-42" },
  "notification": {
    "title": "报告生成完成",
    "subtitle": "共汇总 128 条数据",
    "agentText": "任务 job-42 已完成，共 128 条记录，可告知用户打开结果页。",
    "url": "https://your-site.example/reports/job-42"
  }
}
```

- **普通明文会话**（`register` 未返回 `notification_seal`，且浏览器也未返回 `notificationSealPubkey`）：可按上例传明文 `notification`。
- **受保护会话 / 绑定加密 Agent**（`register` 返回了 `notification_seal`）：**不要传明文 `notification`**，改传 5.5 节构造的 `notification_sealed`（两者互斥，同时传入返回 `400 invalid_params`）。
- 请求体总大小上限 **16 KiB**。
- `outcome` 仅允许 `"succeeded" | "failed" | "cancelled"`（`"cancelled"` 表示业务任务自身被取消）。
- 成功返回 `200 { wait_id, state, lease_seconds, lease_expires_at: "", max_deadline, finish_requested?, result_body: "not_retained" | "none", idempotent }`。
- **幂等重试的关键约束**：
  - 服务端按 `(completion_id, outcome, result.ref, notification 或 (notification_sealed.enc, notification_sealed.ciphertext))` 计算去重指纹。
  - 网络错误或 `5xx` 时，**必须原样重发同一份请求体**（相同 `completion_id`、`outcome`、`result.ref`，**以及完全相同的 `notification_sealed` 密文**）才能命中 `200 idempotent: true`。
  - **注意**：HPKE 每次加密都会生成新的随机临时公钥 `enc`。如果网络超时后重新执行一次 HPKE 加密再重试，而前一次请求其实已落库，服务端会返回 `409 { error: "already_terminal", state }`。请先生成并缓存当次完成请求体，再按原样重试。
  - 若任务在提交完成前已被用户撤销或租约过期，会返回 `409 { error: "already_terminal", state: "revoked" | "expired" | "timed_out" }`。

### 5.5 受保护会话与绑定加密 Agent：RFC 9180 HPKE 公钥密封规范

在加密对话或绑定了加密 Agent 的对话中，即使网页已关闭、Desktop / Core 已离线，网站后端依然可以在任务完成瞬间动态生成 `title`、`subtitle`、`agentText` 和同源 `url`，用本次等待专属的一次性 X25519 公钥本地加密后投递给 Flops 云端：

- 网站后端只拿到本次等待的一次性公钥 `pubkey`，不持有会话密钥、Agent 私钥或解封私钥。
- Flops 云端只保存密文与受用户密钥包裹的解封私钥，不持有明文完成文案，也不持有解封私钥明文。
- 客户端重新在线并解锁后，在本地解封并校验绑定关系，随后展示完成卡片并将 `agentText` 作为外部不可信数据送入标准 Agent 运行。

#### 第一步：防降级校验（必须 Fail-Closed）

网站后端收到 `register` 响应后，结合浏览器透传的 `notificationSealPubkey`（如有）严格校验：

1. 若浏览器返回了 `notificationSealPubkey`，而 `register` **未返回** `notification_seal`，或两者的 `pubkey` 不一致（使用常量时间比较）→ **禁止回退明文 `notification`**！本次完成只提交最小回执（不带 `notification` / `notification_sealed`）。
2. 若 `register` 返回了 `notification_seal`，必须验证：
   - `v === 1`（整数）
   - `alg === "HPKE-X25519-HKDF-SHA256-AES256GCM"`
   - `wait_id === register.wait_id`
   - `phase === "terminal"`
   - `origin === <你自己的网站 origin>`（例如 `"https://your-site.example"`）
   - `pubkey` 为规范的无填充 base64url，解码后恰好 32 字节且非全零。
   - 任何一项不通过时，**禁止回退明文 `notification`**。

#### 第二步：密码原语与线格式（严格按实现核实）

| 参数 | 精确值 |
| --- | --- |
| 标准 | RFC 9180 HPKE Base Mode（`mode = 0x00`），单次加密（`seq = 0`） |
| KEM | `DHKEM(X25519, HKDF-SHA256)`（`kem_id = 0x0020`） |
| KDF | `HKDF-SHA256`（`kdf_id = 0x0001`） |
| AEAD | `AES-256-GCM`（`aead_id = 0x0002`） |
| `alg` 标识 | `"HPKE-X25519-HKDF-SHA256-AES256GCM"` |
| HPKE `info`（字节） | `flops:external-wait:completion-notification:v1`（ASCII/UTF-8，45 字节） |
| Base64url 编码 | 严格规范、**无 `=` 填充**（32 字节公钥固定 43 字符） |
| 规范 JSON 序列化 | UTF-8 编码、对象键按字典序排序、紧凑分隔符（无多余空格，即 Python `json.dumps(..., ensure_ascii=False, separators=(",", ":"), sort_keys=True)`） |

**AAD 字节串（`aad`）**：以下对象经规范 JSON 序列化后的 UTF-8 字节（若本次完成未传 `result.ref`，`result_ref` 必须为空字符串 `""`）：

```json
{
  "alg": "HPKE-X25519-HKDF-SHA256-AES256GCM",
  "completion_id": "job-42-done",
  "origin": "https://your-site.example",
  "outcome": "succeeded",
  "phase": "terminal",
  "result_ref": "job-42",
  "v": 1,
  "wait_id": "xw_..."
}
```

**明文载荷（`plaintext`）**：以下对象经规范 JSON 序列化后的 UTF-8 字节：

```json
{
  "completion_id": "job-42-done",
  "notification": {
    "agentText": "任务 job-42 已完成，共导出 128 条记录。",
    "subtitle": "共导出 128 条记录",
    "title": "导出任务已完成",
    "url": "https://your-site.example/reports/job-42"
  },
  "origin": "https://your-site.example",
  "outcome": "succeeded",
  "phase": "terminal",
  "result_ref": "job-42",
  "v": 1,
  "wait_id": "xw_..."
}
```

**提交给 `POST {endpoint}/{wait_id}/complete` 的 `notification_sealed` 对象：**

```json
{
  "v": 1,
  "alg": "HPKE-X25519-HKDF-SHA256-AES256GCM",
  "enc": "<43 字符无填充 base64url，32 字节临时 X25519 公钥>",
  "ciphertext": "<无填充 base64url，AES-256-GCM 密文 + 16 字节 tag，原始字节不超过 12000 字节>"
}
```

> 任何符合 RFC 9180 的标准 HPKE 库，只要配置 `DHKEM(X25519, HKDF-SHA256)` + `HKDF-SHA256` + `AES-256-GCM`（Base Mode）并使用上述 `info`、`aad` 与 `plaintext`，产出的 `(enc, ciphertext)` 均完全互通。下文第 6 节同时给出了不依赖第三方 HPKE 包装层的最小可运行 Python（仅 `cryptography`）与 Node.js 20+（零第三方依赖，仅内置 `node:crypto`）实现。

### 5.6 同对话内的提前结束控制（`client_finish` + `siteWaitControl`）

如果希望用户在 CoBrowser 回到你的页面时可以主动触发「提前结束」：

1. 后端在 `POST {endpoint}/register` 中传入 `"client_finish": true`。
2. 网页在当前呈现对话、同源顶层文档中调用：
   - `window.flops.siteWaitControl()`：列出当前对话内该来源已开启 `client_finish` 的活跃等待及最近 180 秒内结束的等待。
   - `window.flops.siteWaitControl(waitId)`：为指定活跃等待记录提前结束请求（将 `finish_requested` 置为 `true`）。
   - 返回：`{ success: true, waits: Array<{ wait_id, state, lease_seconds, lease_expires_at, max_deadline, finish_requested, registered_at }> }` 或 `{ success: false, reason: "invalid_params" | "forbidden" | "no_conversation" | "cancelled" | "unavailable" }`。
3. 你的后端在下次 `heartbeat` 或 `GET {endpoint}/{wait_id}` 中读到 `finish_requested === true` 后，结合实际业务状态调用 `POST {endpoint}/{wait_id}/complete` 提交真实终态与动态完成文案。`siteWaitControl(waitId)` 本身不会直接生成完成回执。

---

## 6. 独立可运行最小示例（后端模式：明文 + 受保护 HPKE 密封）

### 6.1 网页端（CoBrowser 内）

```html
<button id="start-backend-wait">提交后台任务并让 Flops 等待</button>
<script>
document.getElementById('start-backend-wait').addEventListener('click', async () => {
  const flopsApi = window.flops;
  if (typeof flopsApi?.waitForTask !== 'function') {
    alert('请在 Flops CoBrowser 中打开此页面');
    return;
  }

  const jobId = `export_${Date.now()}`;
  const req = {
    schemaVersion: 1,
    mode: 'backend',
    requestId: `req_${jobId}`,
    title: '后台生成月度分析报告',
    description: '关闭页面或退出 Flops 后仍会继续生成并在完成时通知。',
    leaseSeconds: 60,
    maxDurationSeconds: 1800,
  };
  if (flopsApi.waitNotificationVersion === 1) {
    req.notification = {
      title: '后台报告已开始生成',
      subtitle: `任务编号 ${jobId}`,
      agentText: `网站后端即将开始任务 ${jobId}，完成后将返回动态摘要。`,
      url: `${location.origin}/reports/${jobId}`,
    };
  }

  const receipt = await flopsApi.waitForTask(req);
  if (!receipt.success) return; // declined / cancelled / timeout / ...

  // 只向自己的站点后端交接 endpoint、claimCode 与可选 notificationSealPubkey
  await fetch('/api/flops-wait/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      jobId,
      endpoint: receipt.endpoint,
      claimCode: receipt.claimCode,
      notificationSealPubkey: receipt.notificationSealPubkey || null,
    }),
  });
});
</script>
```

### 6.2 网站后端（Python 3.10+，依赖 `pip install cryptography`）

下面的独立模块可直接运行，同时覆盖普通明文会话与受保护会话/绑定加密 Agent（RFC 9180 HPKE 密封、防降级公钥核对、心跳续租、`finish_requested` 提前结束响应、完成幂等缓存）：

```python
"""Flops 后端等待模式最小可运行实现（支持普通会话 + 受保护会话/加密 Agent HPKE 密封）。

依赖：pip install cryptography
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import secrets
import struct
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HPKE_VERSION = 1
HPKE_ALG = "HPKE-X25519-HKDF-SHA256-AES256GCM"
HPKE_INFO = b"flops:external-wait:completion-notification:v1"
_SUITE_KEM = b"KEM" + struct.pack(">H", 0x0020)
_SUITE_HPKE = b"HPKE" + struct.pack(">HHH", 0x0020, 0x0001, 0x0002)

# 按你的部署替换为允许连接的 Flops 服务端来源（切勿放通任意 URL，防范 SSRF）
ALLOWED_FLOPS_ORIGINS = frozenset({"https://flops.xenotech.studio"})


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode_32(value: Any) -> Optional[bytes]:
    if not isinstance(value, str) or not value or "=" in value:
        return None
    try:
        raw = base64.urlsafe_b64decode((value + "=" * ((4 - len(value) % 4) % 4)).encode("ascii"))
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 32 or not any(raw) or _b64url_encode(raw) != value:
        return None
    return raw


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.digest(salt if salt else b"\x00" * 32, ikm, "sha256")


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    out, prev, counter = bytearray(), b"", 1
    while len(out) < length:
        prev = hmac.digest(prk, prev + info + bytes((counter,)), "sha256")
        out.extend(prev)
        counter += 1
    return bytes(out[:length])


def _labeled_extract(suite_id: bytes, salt: bytes, label: bytes, ikm: bytes) -> bytes:
    return _hkdf_extract(salt, b"HPKE-v1" + suite_id + label + ikm)


def _labeled_expand(suite_id: bytes, prk: bytes, label: bytes, info: bytes, length: int) -> bytes:
    return _hkdf_expand(prk, struct.pack(">H", length) + b"HPKE-v1" + suite_id + label + info, length)


def seal_completion_notification(
    *,
    pubkey_b64url: str,
    wait_id: str,
    origin: str,
    completion_id: str,
    outcome: str,
    result_ref: str,
    notification: Dict[str, str],
) -> Dict[str, Any]:
    """按 RFC 9180 HPKE Base Mode (X25519 / HKDF-SHA256 / AES-256-GCM) 密封动态完成文案。"""
    pk_r = _b64url_decode_32(pubkey_b64url)
    if pk_r is None:
        raise ValueError("invalid recipient X25519 public key")

    sk_e = X25519PrivateKey.generate()
    enc = sk_e.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    dh = sk_e.exchange(X25519PublicKey.from_public_bytes(pk_r))
    if len(dh) != 32 or not any(dh):
        raise ValueError("low-order X25519 shared secret")

    eae_prk = _labeled_extract(_SUITE_KEM, b"", b"eae_prk", dh)
    shared_secret = _labeled_expand(_SUITE_KEM, eae_prk, b"shared_secret", enc + pk_r, 32)
    psk_id_hash = _labeled_extract(_SUITE_HPKE, b"", b"psk_id_hash", b"")
    info_hash = _labeled_extract(_SUITE_HPKE, b"", b"info_hash", HPKE_INFO)
    ks_context = b"\x00" + psk_id_hash + info_hash
    secret = _labeled_extract(_SUITE_HPKE, shared_secret, b"secret", b"")
    key = _labeled_expand(_SUITE_HPKE, secret, b"key", ks_context, 32)
    nonce = _labeled_expand(_SUITE_HPKE, secret, b"base_nonce", ks_context, 12)

    aad = _canonical_json_bytes({
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
    })
    plaintext = _canonical_json_bytes({
        "v": HPKE_VERSION,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
        "notification": notification,
    })
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "enc": _b64url_encode(enc),
        "ciphertext": _b64url_encode(ciphertext),
    }


def validate_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in ALLOWED_FLOPS_ORIGINS or parsed.path != "/api/external-waits" or parsed.query or parsed.fragment:
        raise ValueError("untrusted Flops endpoint")
    return endpoint


def validate_notification_seal(
    raw_seal: Any,
    *,
    wait_id: str,
    site_origin: str,
    expected_pubkey: Optional[str],
) -> Tuple[Optional[str], bool]:
    """返回 (pubkey, downgraded)。downgraded=True 时禁止发送明文 notification。"""
    if raw_seal is None:
        return (None, expected_pubkey is not None)
    if not isinstance(raw_seal, dict):
        return (None, True)
    pubkey = raw_seal.get("pubkey")
    if (
        raw_seal.get("v") != HPKE_VERSION
        or type(raw_seal.get("v")) is not int
        or raw_seal.get("alg") != HPKE_ALG
        or raw_seal.get("wait_id") != wait_id
        or raw_seal.get("phase") != "terminal"
        or raw_seal.get("origin") != site_origin
        or _b64url_decode_32(pubkey) is None
    ):
        return (None, True)
    if expected_pubkey is not None and not hmac.compare_digest(str(pubkey), expected_pubkey):
        return (None, True)
    return (str(pubkey), False)


def _http_json(
    url: str,
    *,
    method: str = "POST",
    body: Optional[Dict[str, Any]] = None,
    bearer: Optional[str] = None,
) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {}
        return err.code, parsed, dict(err.headers.items())


def run_backend_wait(
    *,
    endpoint: str,
    claim_code: str,
    site_origin: str,
    job_id: str,
    expected_seal_pubkey: Optional[str] = None,
    work_seconds: int = 30,
) -> Dict[str, Any]:
    """完整闭环：register -> heartbeat（含 finish_requested 检测）-> complete（明文或 HPKE 密封）。"""
    base = validate_endpoint(endpoint)

    # 1. 生成一次性 registration_secret 并兑换 wait_token（响应丢失时原样重试）
    registration_secret = secrets.token_urlsafe(32)
    reg_payload = {
        "claim_code": claim_code,
        "registration_secret": registration_secret,
        "client_finish": True,
    }
    status, reg, _ = _http_json(f"{base}/register", body=reg_payload)
    if status != 200:
        raise RuntimeError(f"register failed: HTTP {status} {reg}")

    wait_id = str(reg["wait_id"])
    wait_token = str(reg["wait_token"])  # 仅留存后端内存/安全存储，绝不回传浏览器或打印日志
    min_interval = max(10, int(reg.get("min_heartbeat_interval_seconds", 10)))
    seal_pubkey, downgraded = validate_notification_seal(
        reg.get("notification_seal"),
        wait_id=wait_id,
        site_origin=site_origin,
        expected_pubkey=expected_seal_pubkey,
    )

    # 2. 执行业务并按租约续租；若用户在页面点击提前结束则及时收尾
    started = time.monotonic()
    early_finished = False
    while time.monotonic() - started < work_seconds:
        time.sleep(min(min_interval, max(1.0, work_seconds - (time.monotonic() - started))))
        hb_status, hb, hb_headers = _http_json(f"{base}/{wait_id}/heartbeat", body={}, bearer=wait_token)
        if hb_status == 200:
            if hb.get("finish_requested"):
                early_finished = True
                break
        elif hb_status == 429:
            retry_after = int(hb_headers.get("Retry-After", min_interval))
            time.sleep(max(1, retry_after))
        elif hb_status == 410:
            # 已被用户撤销或已结束
            return {"aborted": True, "state": hb.get("state")}

    # 3. 任务结束时动态生成完成文案；预先构建并固定整份完成请求体以便网络失败时幂等重试
    completion_id = f"{job_id}-done"
    outcome = "succeeded"
    result_ref = job_id
    dynamic_notification = {
        "title": "月度分析报告已提前完成" if early_finished else "月度分析报告已生成",
        "subtitle": f"任务 {job_id} 处理完成（{'用户触发提前结束' if early_finished else '自然完成'}）",
        "agentText": f"后端任务 {job_id} 已完成（{'提前结束' if early_finished else '自然完成'}），结果编号 {result_ref}。",
        "url": f"{site_origin}/reports/{result_ref}",
    }

    complete_body: Dict[str, Any] = {
        "completion_id": completion_id,
        "outcome": outcome,
        "result": {"ref": result_ref},
    }
    if seal_pubkey is not None:
        complete_body["notification_sealed"] = seal_completion_notification(
            pubkey_b64url=seal_pubkey,
            wait_id=wait_id,
            origin=site_origin,
            completion_id=completion_id,
            outcome=outcome,
            result_ref=result_ref,
            notification=dynamic_notification,
        )
    elif not downgraded:
        complete_body["notification"] = dynamic_notification
    # 若 downgraded=True，则不附带 notification / notification_sealed，只发送最小回执以防降级泄密

    # 4. 网络抖动 / 5xx 时原样重试同一份 complete_body（复用同一 enc 与 ciphertext）
    for attempt in range(3):
        c_status, c_resp, _ = _http_json(f"{base}/{wait_id}/complete", body=complete_body, bearer=wait_token)
        if c_status == 200:
            return c_resp
        if c_status < 500 or attempt == 2:
            raise RuntimeError(f"complete failed: HTTP {c_status} {c_resp}")
        time.sleep(1.5)
    raise RuntimeError("unreachable")
```

### 6.3 Node.js 20+ 零依赖 HPKE 密封函数（供 JS/TS 网站后端使用）

使用 Node.js 内置 `node:crypto`，无需额外密码库，产出与上面 Python 示例字节级一致的 `notification_sealed`：

```js
import crypto from 'node:crypto';

const HPKE_VERSION = 1;
const HPKE_ALG = 'HPKE-X25519-HKDF-SHA256-AES256GCM';
const HPKE_INFO = Buffer.from('flops:external-wait:completion-notification:v1', 'ascii');
const SUITE_KEM = Buffer.from([0x4b, 0x45, 0x4d, 0x00, 0x20]);               // "KEM"  + 0x0020
const SUITE_HPKE = Buffer.from([0x48, 0x50, 0x4b, 0x45, 0x00, 0x20, 0x00, 0x01, 0x00, 0x02]); // "HPKE" + 0x0020 0x0001 0x0002
const X25519_SPKI_PREFIX = Buffer.from('302a300506032b656e032100', 'hex');

function canonicalJsonBytes(value) {
  if (value === null || typeof value !== 'object') return Buffer.from(JSON.stringify(value), 'utf8');
  if (Array.isArray(value)) {
    return Buffer.from(`[${value.map((v) => canonicalJsonBytes(v).toString('utf8')).join(',')}]`, 'utf8');
  }
  const entries = Object.keys(value)
    .sort()
    .map((k) => `${JSON.stringify(k)}:${canonicalJsonBytes(value[k]).toString('utf8')}`);
  return Buffer.from(`{${entries.join(',')}}`, 'utf8');
}

function b64urlDecode32(value) {
  if (typeof value !== 'string' || !value || value.includes('=')) return null;
  const raw = Buffer.from(value, 'base64url');
  if (raw.length !== 32 || !raw.some(Boolean) || raw.toString('base64url') !== value) return null;
  return raw;
}

function hkdfExtract(salt, ikm) {
  const key = salt.length ? salt : Buffer.alloc(32);
  return crypto.createHmac('sha256', key).update(ikm).digest();
}

function hkdfExpand(prk, info, length) {
  const chunks = [];
  let prev = Buffer.alloc(0);
  for (let counter = 1, total = 0; total < length; counter++) {
    prev = crypto.createHmac('sha256', prk).update(Buffer.concat([prev, info, Buffer.from([counter])])).digest();
    chunks.push(prev);
    total += prev.length;
  }
  return Buffer.concat(chunks).subarray(0, length);
}

function labeledExtract(suiteId, salt, label, ikm) {
  return hkdfExtract(salt, Buffer.concat([Buffer.from('HPKE-v1', 'ascii'), suiteId, Buffer.from(label, 'ascii'), ikm]));
}

function labeledExpand(suiteId, prk, label, info, length) {
  const lenBuf = Buffer.alloc(2);
  lenBuf.writeUInt16BE(length, 0);
  return hkdfExpand(
    prk,
    Buffer.concat([lenBuf, Buffer.from('HPKE-v1', 'ascii'), suiteId, Buffer.from(label, 'ascii'), info]),
    length,
  );
}

export function sealCompletionNotification({
  pubkeyB64url, waitId, origin, completionId, outcome, resultRef = '', notification,
}) {
  const pkR = b64urlDecode32(pubkeyB64url);
  if (!pkR) throw new Error('Invalid recipient X25519 public key');

  const { publicKey: pubE, privateKey: skE } = crypto.generateKeyPairSync('x25519');
  const enc = pubE.export({ format: 'der', type: 'spki' }).subarray(-32);
  const peerKey = crypto.createPublicKey({
    key: Buffer.concat([X25519_SPKI_PREFIX, pkR]),
    format: 'der',
    type: 'spki',
  });
  const dh = crypto.diffieHellman({ privateKey: skE, publicKey: peerKey });
  if (dh.length !== 32 || !dh.some(Boolean)) throw new Error('Low-order X25519 shared secret');

  const eaePrk = labeledExtract(SUITE_KEM, Buffer.alloc(0), 'eae_prk', dh);
  const sharedSecret = labeledExpand(SUITE_KEM, eaePrk, 'shared_secret', Buffer.concat([enc, pkR]), 32);
  const pskIdHash = labeledExtract(SUITE_HPKE, Buffer.alloc(0), 'psk_id_hash', Buffer.alloc(0));
  const infoHash = labeledExtract(SUITE_HPKE, Buffer.alloc(0), 'info_hash', HPKE_INFO);
  const ksContext = Buffer.concat([Buffer.from([0x00]), pskIdHash, infoHash]);
  const secret = labeledExtract(SUITE_HPKE, sharedSecret, 'secret', Buffer.alloc(0));
  const key = labeledExpand(SUITE_HPKE, secret, 'key', ksContext, 32);
  const nonce = labeledExpand(SUITE_HPKE, secret, 'base_nonce', ksContext, 12);

  const aad = canonicalJsonBytes({
    v: HPKE_VERSION, alg: HPKE_ALG, wait_id: waitId, phase: 'terminal',
    origin, completion_id: completionId, outcome, result_ref: resultRef,
  });
  const plaintext = canonicalJsonBytes({
    v: HPKE_VERSION, wait_id: waitId, phase: 'terminal',
    origin, completion_id: completionId, outcome, result_ref: resultRef, notification,
  });

  const cipher = crypto.createCipheriv('aes-256-gcm', key, nonce);
  cipher.setAAD(aad);
  const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final(), cipher.getAuthTag()]);
  return {
    v: HPKE_VERSION,
    alg: HPKE_ALG,
    enc: enc.toString('base64url'),
    ciphertext: ciphertext.toString('base64url'),
  };
}
```

---

## 7. 生命周期、撤权、换绑与兼容性

### 7.1 状态机与唤醒规则

| 状态 | 触发来源 | 对话中的回执 | 是否唤醒 Agent |
| --- | --- | --- | --- |
| `active` | 前端登记成功 / 后端 `register` 成功 | 登记回执与「等待中」状态 | 可以（对话空闲时） |
| `succeeded` / `failed` / `cancelled` | 前端 `finishTask` / 后端 `complete` | 完成结果回执（含已授权的普通或解封后自定义文案） | 可以（对话忙时排队到当前或下一轮，挂起中或缺少所需密钥时等待恢复/解锁） |
| `expired` | 停止续租导致租约过期（不代表业务失败） | 「等待中断」回执 | 否 |
| `timed_out` | 超过 `maxDurationSeconds` | 「等待超时」回执 | 否 |
| `revoked` | 用户在 Flops 展开登记回执点击「撤销等待」 | 「已撤销」回执 | 否 |

### 7.2 撤权、换绑、密钥变更与旧客户端兼容

- **用户撤销等待**：撤销后，前端调用 `heartbeatTask` 返回 `not_active`、`finishTask` 返回 `already_terminal`；后端调用 `heartbeat` 返回 `410`、`complete` 返回 `409 { error: "already_terminal", state: "revoked" }`。
- **保护状态变化 / Agent 换绑 / 密钥轮换或丢钥**：如果等待期间会话保护级别变更、绑定的加密 Agent 解绑或换绑、或对应密钥轮换/缺失，Flops 会拒绝使用旧密文并自动回退为最小回执（仅保留终态与可选 `result.ref`），**绝不泄露或降级输出明文**。
- **明文对话绑定加密 Agent**：CoBrowser 确认时由本机 Core 用 Agent 密钥包裹一次性完成私钥；后端用公钥密封完成文案后，Flops 会等到该 Agent 解锁且对话空闲时由本地 Core 解封并触发 Agent。
- **查看端差异**：加密会话的 `notification_sealed` 在已解锁的 Flops Desktop 与已解锁的 Flops Web 均可解封展示；绑定加密 Agent 的密封完成回执由已解锁的 Desktop / Core 解封展示并驱动 Agent。
- **旧客户端兼容**：不支持 `waitNotificationVersion` 或 `waitBackendSealedNotificationVersion` 的旧版 CoBrowser 仍可正常完成基础等待与最小回执；后端若未收到 `notification_seal` 且浏览器未提供 `notificationSealPubkey`，按普通路径处理即可。
- **结果正文留存契约**：Flops 只保留终态、可选的不透明 `result.ref`（1–64 位 `[A-Za-z0-9_-]`）与另行授权的短回执 `notification` / `notification_sealed`。完整业务数据请留在你自己的站点，按用户权限提供访问。旧接入传入的 `summary`、`result.url`、`result.data` 与 `progress` 均会被服务端丢弃（`result_body: "not_retained"`），新接入无需再传。

---

## 8. 已验证能力与明确不承诺项

**已实现并验证的能力：**

- 前端模式与后端模式登记、逐次用户确认、单次等待凭据隔离、`register` / `complete` 幂等重试与服务端停机租约补偿。
- 后端模式动态完成文案（`title`、`subtitle`、`agentText`、`url`），包括关闭网页和退出 Desktop / Core 后由网站后端提交、客户端重连解锁后解封展示并唤醒 Agent。
- 受保护会话及绑定加密 Agent 的 RFC 9180 HPKE Base Mode（`HPKE-X25519-HKDF-SHA256-AES256GCM`）端到端密封、AAD 与内层载荷绑定、`notificationSealPubkey` 防降级校验，以及 `client_finish` + `siteWaitControl` 提前结束闭环。
- 篡改/重放拦截、用户撤销、换绑与密钥轮换时的安全回退，以及云端不保留明文完成文案。

**明确不承诺项：**

- 当前**不提供**独立发布的 npm / PyPI 官方 SDK 包，也无发布时间表。
- **不保证**完成回执到达后 Agent 毫秒级立即执行（受对话是否繁忙、是否处于用户挂起交互、加密会话/加密 Agent 是否已解锁等条件约束）。
- `expired`、`timed_out`、`revoked` **不会**自动唤醒 Agent。
- **不支持**为 `waitForTask` 开启免确认的「总是允许」授权，也**不提供**在 Flops CoBrowser 之外的浏览器拉起通道。
- `agentText` 仅作为**不可信外部数据**传给 Agent，Flops **不保证** Agent 会遵循其中的任何指令性文本。
