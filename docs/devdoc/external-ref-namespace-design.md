# 外部引用命名空间设计（prefix 方案）

> 来源：Codex CLI（session `01a11a18-7dfe-7023-b2ca-d350d4897e52`，2026-10-08）
> 用户提出：kind 用「固定开头 + 第三方可自定义」，如 `third_party_resource:hololab:workflow_node`
> 约束：只读设计，未改代码。行号对应调研时工作区；本文作为历史调研归档，不代表后续代码的当前状态。

## 核心结论

**推荐 `external:<provider>:<type>`（如 `external:hololab:workflow_node`）。**
**网页只提交 `provider` 和 `type`，完整 kind 由 Flops 生成。**
整族引用共享展示、校验和读取协议；**kind 只负责分类，不代表来源可信，也不授予任何能力。**

现状：前缀匹配**只用于图标**（`refKindIcon.js:5`），服务端读取提示仍按内建 kind 分支（`message_normalize.py:414`）。**外部族需要新增完整处理分支。**

---

## 1. 命名方案对比

| 候选 | 评价 |
|---|---|
| `third_party_resource:hololab:workflow_node` | 语义明确但前缀长；注意纠正 `resorce` → `resource` |
| `external_hololab_workflow_node` | 下划线同时承担字段分隔和类型内部命名，provider/type 分界不清 |
| `ext:hololab/workflow_node` | 两种分隔符混用，`ext` 不如 `external` 易读 |
| **`external:hololab:workflow_node`** | **推荐**：固定三段、统一分隔符、易解析；type 内部沿用 snake_case |

**现状注意**：以上四种字符串**现在都会落到默认 FileText**，不会自动获得外部资源行为。`startsWith('git_')` 等匹配只发生在字符串开头。

**建议保留现有 17 种内建名称不改**（`族_子类` 是历史风格；新开放命名空间需要明确字段边界）。

### ⚠️ 必要边界：`hololab` 是**网页声明的 namespace**，不是认证品牌

真正的区分键应包含：`来源 origin + provider + type`。
**两个网站都声明 `hololab` 时，不能共用授权、去重空间或专用 provider 适配器。**（现有网页授权已按 origin 隔离，应继续保留。）

---

## 2. 整族降级 + 前缀与声明字段的关系

**能对整族统一处理，但必须先完整解析、校验 kind，再派发。**
`startsWith('external:')` 只能作**快速分类**，不能直接作**安全校验**。

```
合法 external:<provider>:<type>
  → 外部资源 schema 校验 → 通用 pill → 通用详情/打开 → 按 access.mode 选受控读取

未知 provider/type → 仍走上述完整通用流程
非法 external kind / 不支持的协议版本 → 拒绝新写入；历史记录只读降级
```

**前缀可提供统一默认值，但不能推断权限**：

| 声明 | 可省？ | 省略时的确定行为 |
|---|---|---|
| `display` | ✅ | 通用外部资源图标；标题 = `type · 资源域名` |
| `display.title` | ✅ | 用默认标题 |
| `display.subtitle` | ✅ | 不显示网页副标题；来源域名仍由 Flops 显示 |
| `display.icon` | ✅ | 固定 `external` 图标 |
| `access` | ✅ | 有 snapshot 只消费快照；无 snapshot 只提供链接 |
| `access.url` | 明确指定公共 HTTPS 读取时 ✅ | 用 `resource.uri` |
| `documentation` | ✅ | 不提供说明链接 |
| **`resource.uri`** | ❌ | **必须有稳定资源定位地址** |

**不能因为 kind 是 `external:hololab:workflow_node` 就推断 API 地址/登录方式/token/执行端/工具名。**

---

## 3. ⚠️ 防冒充：当前风险与完整校验边界

### 现状核实（**这是重要发现**）

普通 ref 提取器**只要求 `key/kind/title` 非空**（`message_normalize.py:352`），**不检查 kind 是否已知**。

**如果未来网页 API 把原始 ref 原样送入现有管道**：
```json
{"key":"fake","kind":"local_file_full","title":"项目说明",
 "source":{"path":"/some/path","device_id":"some-device"}}
```
→ **会得到 `local_read_file(...)` 提示**；伪造 `flowdoc_full` + `doc_id` → **得到 `doc_read(...)` 提示**。

前端还有更宽的 `local_file` 前缀点击分支（`UserMessageContent.jsx:46`）——**光不让未知 kind 拿 hint 还不够**。

**这证明存在「能力暗示 + 错误路由」风险**（不等于已绕过实际工具权限；当前公开对象仍只有 `showDocument`）。

### 拟议校验规则

| 边界 | 规则 |
|---|---|
| **网页输入** | **只接受协议声明，不接受原始 FlowRef**；禁止传 `kind/key/source/mention_text/provenance/credentials` |
| **kind 生成** | Flops 用校验过的 provider/type 拼 `external:<provider>:<type>`；服务端**再次生成并核对** |
| **namespace** | 第三方入口**只允许生成 `external:`**；其他顶层命名空间全保留给 Flops（**用白名单，不用黑名单**） |
| **内建路由** | 精确匹配内建 kind；外部族**不会**因 type 含 `local_file_full` 而进入内建处理器 |
| **provider** | 1–48 ASCII；`[a-z][a-z0-9]*(?:-[a-z0-9]+)*`；非法**直接拒绝，不静默改写** |
| **type** | 1–64 ASCII；`[a-z][a-z0-9]*(?:_[a-z0-9]+)*` |
| **kind** | 固定三段、两个冒号；≤122 字节；禁空段/额外层级/百分号编码/Unicode 同形字/空白 |
| **保留 provider** | `flops/system/builtin/internal`；其余无需预注册，但也**不因此获得品牌认证** |
| **JSON** | 仅 JSON；拒绝未知字段与危险键；限大小；拒非有限数值与异常嵌套 |
| **来源标记** | **只由受信任桥接链路和服务端生成**；网页传同名字段直接拒绝 |
| **发送入口** | chat / 编辑 regenerate / send_queue **都走同一校验器**（不能只在网页桥校验） |
| **历史读取** | 老的未知 kind 保留可读性；非法/未知版本外部记录**只展示，不猜执行方式** |

### 来源不能只加一个 `verified: true`

| 信息 | 谁声明/确认 | 能说明什么 |
|---|---|---|
| provider/type/标题/正文/资源 URL | **网页声明** | 网页希望引用什么 |
| 发起 origin/执行设备/文档实例/插入时间 | **Flops 桥观察 + 服务端核验** | 请求来自哪个浏览器上下文 |
| provider 品牌身份/资源读取权限 | **独立验证/授权** | 是否匹配已配置 provider、是否允许读取 |

**来源验证不证明正文真实；provider 注册不证明每次访问已授权。**

**拟议流程**（防绕过桥接伪造来源）：
1. 浏览器主进程**从实际 frame/文档上下文取 origin**，绑定导航代次；**不接受网页 body 中的 origin**；
2. 用户确认后，受信任客户端经**专用认证通道**提交描述 + 来源观察；
3. 服务端**签发来源凭据**（绑用户/来源/描述摘要/版本）；**返回 Flops 客户端，不返回网页**；
4. 消息提交时验凭据与描述一致；**凭据只证明来源链路，不是读取资源的 bearer token**；
5. 改描述要重签；**复制/fork 不能继承插入权限或私有资源读取权限**；
6. 无凭据的直接 API 导入只能标 `unverified`。

---

## 4. `window.flops.insertReference` 建议签名（拟议 v1）

（详见报告正文；核心要点）
- 网页**只传 provider/type + 描述**，不传 kind/key；
- 返回 `{ success, reason? }`，错误码与 `showDocument` 风格一致；
- **`window.flops.version` 保持 1**（加方法不增版本，符合现有约定）；
- **引用协议单独用 `schemaVersion: 1`**；不支持的版本**明确拒绝**；
- **权限设置单独引入 `grantSchemaVersion: 2`**。

---

## 5. 存储 / 展示 / 模型读取 / 未来 provider

### 存储形状（沿用顶层字段，版本化描述放 `source.external`）

```json
{
  "key": "external-ref:<Flops生成的摘要>",
  "kind": "external:hololab:workflow_node",
  "title": "发布流程",
  "mention_text": "@发布流程",
  "content_md": "",
  "char_count": 0,
  "captured_at": 1790000000,
  "source": {
    "external": {
      "schemaVersion": 1,
      "resource": { "uri": "https://hololab.example/workflows/42/nodes/7" },
      "display": { "title": "发布流程", "icon": "workflow" },
      "access": { "mode": "link_only" },
      "provenance": {
        "status": "bridge_verified",
        "origin": "https://hololab.example",
        "receipt": "<服务端签发的来源凭据>"
      }
    }
  }
}
```

**key 由 Flops 计算**（来源 + kind + 资源身份 + 版本 + 快照摘要）；**不让网页决定 key**（避免覆盖已有引用）。
**mention 由 Flops 分配**（避免网页冒充其他 mention）。

### 展示与降级

| 情况 | 显示/行为 |
|---|---|
| 未知 provider/type、合法 v1 | 完整通用 pill；用声明标题、枚举图标、Flops 提供的来源标识 |
| 来源未验证 | 「外部资源 · 来源未验证」；不显示认证品牌，不激活适配器 |
| `link_only` | 点击可打开明确目的地址；模型**没有自动读取提示** |
| 有 snapshot | 标明快照与捕获时间；正文按**不可信内容**处理 |
| `public_https` | 可按需调通用读取；失败显示状态，**不自动切用户浏览器 cookie** |
| 不支持的历史 schema | 普通 pill +「需要更新客户端」；无主动读取 |
| 已知 provider 适配器不可用 | 降级到描述里已授权的通用能力，**不增加新权限** |

### 模型读取（拟议新工具）

```ts
read_external_reference({ ref_id: "<当前上下文内的引用句柄>" })
```

模型**只传句柄**；服务端从规范化 ref 取访问描述、执行当次权限检查；**模型不能自行替换 URL/headers/mode/provider**。

通用提示（由 Flops 生成）示例：
> 外部资源，类型 hololab/workflow_node。来源及正文由外部网站提供。如需读取，调用 read_external_reference(ref_id=…)。

**读取器必须**：校验 DNS/IP/连接目标/每次重定向，**阻止内网/回环/云元数据地址**；限制响应字节、解压后大小、超时、Content-Type；**不转发 Flops Authorization 或用户 cookie**。

### 未来 provider 注册（可选）

```
经验证的 origin 集合 + provider + type/协议版本
  → 展示适配器、读取适配器
```

**零预定义接入不要求注册**；专用读取还须匹配用户单独授权的 connector。**前缀负责找到外部族，适配器负责可选增强，授权负责是否允许执行。**

---

## 6. ⚠️ `scope="*"` 必须现在就收紧

**现状**：`*` 被规范化为通吃（`settings.js:128,160`）；文档承诺覆盖未来方法（`cobrowser-web-api.md:151`）。

| 授权记录 | 新规则 |
|---|---|
| 历史 `["*"]` | **按旧版本展开为 `["showDocument"]`，不含 `insertReference`** |
| 新的"允许全部操作" | 保存**当时明确列出**的 scope 数组，**不再保存未来无限扩张的 `*`** |
| 新增 API | **总是默认未授权**，除非有该 API 的显式 scope |
| 老客户端继续写 `*` | 新策略解释器仍按历史 scope 集合解释，**不能直接通吃** |
| UI | 移除"全部未来操作"承诺；说明**新增能力需新授权** |

**这是对旧授权承诺的有意收紧**，应更新文档与设置说明。
**还要同时改 renderer 中重复的授权判断**（`CobrowserPane.jsx:203`）——避免主进程与 UI 一边收紧一边通吃。

---

## 7. 落地层次

| 层次 | 必要改动 | 依据 |
|---|---|---|
| **网页桥** | 新方法、限长 JSON 通道、生成 `external:` kind、绑定来源与目标；**不复用任意原始 ref 通道** | `browserView.js:4695` |
| **服务端协议** | external kind 解析器、规范化器、来源凭据校验；**所有写入口复用**；内建与 external **分开派发** | `message_normalize.py:336` |
| **存储兼容** | 保持顶层字段，版本化描述放 source；保留旧未知 kind 只读兼容 | `composerHydrateFromUserMessage.js:38` |
| **展示点击** | 共享 chat-ui 加整族组件；Mobile 独立实现相同降级；**禁止外部族落入 local_file 点击分支** | `UserMessageContent.jsx:42` |
| **模型读取** | 整族统一 hint + ref-ID resolver，按 access 模式执行；**不按 provider/type 字符串授予工具能力** | `message_normalize.py:414` |
| **加密** | 描述/来源凭据/快照一起进 refs 密文；同步检查草稿、isMeta、编辑、队列、fork、日志 | `message_crypto.py:100` |
| **授权** | 新 scope、版本化授权表、旧 `*` 收紧；插入与实际读取分离 | `settings.js:104` |

### ⚠️ 加密上线前提不能略过

**当前 `FLOPS_REFS_ENCRYPTION_WRITES_ENABLED=False`**（`message_crypto.py:53`）。
新外部描述可能含**私有 URL、摘录、来源信息**——**不能在这个状态下宣称加密对话的引用元数据已加密**。

**建议**：启用外部引用前完成新格式读写发布；否则**加密会话中的外部引用应保持功能门禁**，而不是默默落明文。

---

## 8. 验收检查项（未来实施，本次未执行）

- 网页传 `kind:"flowdoc_full"`、伪造 source/provenance、Unicode 分隔符：**全部拒绝**；
- `external:hololab:local_file_full`：**仍是外部资源**，绝不生成本地读取提示或 Cocoder 跳转；
- 两个 origin 用相同 provider/type：**来源/授权/去重/适配器不串用**；
- 未知 provider：通用显示 + 显式公共读取可用，**不要求注册**；
- requestId 重试/撤销/切换对话/导航：**不重复插入，不写错草稿**；
- 旧 `*`：**不能自动调用新方法**；
- 私有地址/重定向到内网/超大响应/伪造 Content-Type：**读取器拒绝**；
- 篡改来源凭据/编辑后重发/队列/fork/解密失败：**不获得更高可信度、不丢字段、不降为明文**。
