---
title: 设备与身份
group: 设备与身份
order: 1
section: contribute
---
# 设备与身份

Flops 复用各客户端已有的 `device_id` 记录操作来源。它标识安装或浏览器存储实例，不保证对应唯一物理机器。发起方与执行目标可以不同；归因不是授权，也不是不可伪造的审计凭证。

## 只有一个 ID

系统里没有独立于 `device_id` 的「执行端 ID」——「执行端」是设备在 Flops 中扮演的角色，不是单独的标识空间。同一个 `device_id` 既用于执行端注册，也用于在线状态上报。

新建信标 ID 使用 `{platform}_{uuid}`；独立站复用的既有实例 ID 可以保留旧格式：

| 形态 | 前缀 | 示例 |
| --- | --- | --- |
| 桌面端 | `dev_` | `dev_1a2b3c4d…` |
| Web | `web_` | `web_9f3c2e81…` |
| iOS | `ios_` | `ios_7d214c9a…` |
| Android | `android_` | `android_4c88b7e0…` |

桌面端的前缀是 `dev_` 而不是 `desktop_`，与其它端的命名习惯不一致。**不要靠前缀推断平台**，在线状态里另有 `platform` 字段。

## 铸造与存储

每端都在本地铸造一次，然后向服务端自报，没有中心签发。

### 桌面端（有内核）

内核在首次运行时铸造并落盘，之后一直复用。

```
① 铸造      config.json                          dev_{uuid4().hex}
② 单向拷贝   会话对象 → session.json               登录时从 config.json 拷入，永不反向
③ 执行端表    local_executor:{user_id}:{device_id}  注册时读 config.json
④ 在线状态    presence:{user_id}:{device_id}        读取时以 config.json 校正会话副本
```

`config.json` 是权威来源；`session.json` 是登录凭据包（`user_id` / `access_token` / `server_base_url` / `device_id` / 本机主密钥），不是长连接状态——WebSocket 连接只在运行时存在，不落盘。

### Web（浏览器）

```
① 铸造      localStorage["beaconDeviceId"]        web_{uuid}
② 在线状态    presence:{user_id}:{device_id}        心跳读 localStorage
```

Web 的 API 请求与心跳复用 `beaconDeviceId`。清空站点数据、换浏览器或换设备会得到新的 ID；存储不可用时退化为仅本次页面有效的临时 ID。这是浏览器实例身份，不能据此认定物理机器。

独立 FlowDoc / FlowTask 优先复用本站 `beaconDeviceId`，否则复用已有的 `flowdoc_device_instance_id` / `flowtask_device_instance_id`；两者都没有才持久化一个 `web_...`。各站点的浏览器存储相互隔离，不承诺跨站同 ID。共享编辑器只接收宿主注入的 getter，不另造编辑器归因 ID；现有协作 peers 的实例键及合并方式不变。

### Mobile（iOS / Android）

```
① 铸造      AsyncStorage["@FlopsMobile/flowtask_client_instance_id"] 生成一次 uuid
② 在线状态    presence:{user_id}:{device_id}        {platform}_{clientInstanceId}
```

推送令牌也关联到同一个 `device_id`，用于后台唤醒。卸载重装会得到新 ID；同一台手机的开发版与正式版是两个独立安装，各有各的 ID。

## 两张服务端表

设备信息落在两处，**是交叉关系而不是包含关系**：

| 表 | 写入方 | 含义 |
| --- | --- | --- |
| 执行端表 `local_executor` | 执行端注册 | 这台设备可以接任务 |
| 在线状态表 `presence` | 心跳 | 这个客户端现在活着 |

- 只有执行端表：无界面的内核安装（服务器、GPU 机器等），不产生心跳
- 只有在线状态表：手机与浏览器，不承担执行端角色
- 两张表都有：桌面端

所以「遍历设备」的代码必须先说清查的是哪张表。要做跨端的设备视图，应当以 `device_id` 为主键再从两处取证。

## 一致性

桌面端有两处服务端副本，它们的一致性由客户端保证：两条读路径最终都源自同一个本地文件。服务端之间没有交叉校验——在线状态只校验格式，不核对执行端表。

需区分两种情况：

**过期会话副本。** 桌面端两条会话读取路径都用 `config.json` 校正 `session.device_id`，包括非空但过期的值；不是只补空值。旧版客户端仍可能漂移，源码已修复不等于用户运行中的旧二进制已经更新。

**同一台设备换了 ID。** Web 清缓存、Mobile 重装、桌面端删除配置，都会铸出新 ID。历史记录里的旧 ID 无法自动关联回来。

同一台物理机还可能出现多个 `device_id`——例如桌面端安装与命令行内核安装各有一份配置。判断「是不是同一台机器」不能只看 ID，`device_name` 也只是显示名（重装、改名都会变），不能作为键。

## 传输约定：X-Flops-Device-Id

HTTP 请求用请求头 `X-Flops-Device-Id` 携带发起方设备身份。

```
X-Flops-Device-Id: dev_1a2b3c4d…
```

**值的语义是发起方**（谁在操作），不是目标执行端。两者在多数时候指向同一台机器，但委托场景会分裂：A 设备的会话让 B 设备执行命令时，发起方是 A、目标端是 B。

**谁发**：Flops Web、Mobile、独立 FlowDoc / FlowTask 的自家 API 客户端集中补头。共享编辑器在连接、重连、手动/自动快照发送时重新读取注入的权威 getter，不依赖过期 session 闭包。第三方 API 不加此头；浏览器 fetch 携带归因头时禁止自动跟随重定向，以免把身份转发到第三方。原生网络实现须随安装包验收。桌面端由宿主从当前 config 注入，具体运行版本需单独验收，不能由共享库发布状态推断。

**谁收**：Flops 网关按请求上下文转发到 FlowDoc / FlowTask；服务端集中记录 `/api/` 下的 POST、PUT、PATCH、DELETE，包括树节点、内嵌文档删改、回滚、快照、CoWriter 和 FlowTask 写入，而不只记录几个 snapshot 接口。

**缺省容忍**：不带该头时请求照常处理，不做强制校验——旧客户端不因此失败。日志侧以 `-` 记缺失。

**一致性检查**：执行端注册与心跳接口会比对请求头与请求体里的 `device_id`，不一致返回 400。二者都来自客户端，因此只能发现不一致，不能防止冒用身份；真正的权限检查仍依赖认证用户及文档/任务权限。

**用途边界**：这个头来自客户端自报，只能用于归因与可观测性，**不能用于授权判断**。

**WebSocket**：浏览器 WebSocket API 无法设置自定义握手头（不是协议本身禁止），因此客户端用查询参数 `origin_device_id`。服务端按连接绑定来源；重连重新取值。工具调用的 `device_id` 始终指目标端，不改成来源。

## 工具与日志

用户请求的来源写入本次 query 的元数据，经无请求状态的 Runtime / 工具执行器传递；同一进程的其它用户和会话不共享身份。排队输入保留各自来源，重启续跑从原始消息恢复；无可确认源的后台调用记未知，不使用服务器或目标执行器的 ID 冒充。A 发起、B 执行时，`run_tool.origin_device_id` 为 A，工具参数 `device_id` 仍为 B；执行器须继续传递原始来源。

各服务默认写 `logs/device-attribution.jsonl`（可用 `FLOPS_DEVICE_AUDIT_PATH` 指定），单文件约 5 MB，保留 3 份轮转。HTTP 记录方法、路径、状态和来源；FlowDoc 的实际协作更新成功入库后计数，首条记录、之后至多每 30 秒一条汇总，断开时补记剩余计数。日志不包含正文、查询串或 token；来源去空白/控制字符并截到 128 字符。

日志中的 `-` 明确表示未知。旧客户端、无来源的后台任务、尚未更新/验收的桌面与 Mobile 安装都不能宣称全链路带 ID。是否线上生效须同时核发布 bundle / 运行版本、真实入口请求和服务端日志，不能以源码已推送或 health 200 代替。

## 给开发者的约定

- **以 `device_id` 为主键**，`device_name` 只做显示；显示名按「执行端表 → 在线状态表 → `device_id` 本身」的顺序兜底
- **`device_id` 由客户端自报**，服务端只校验形态。它可以用于可观测性与归因，**不能用于授权判断**
- 需要「哪台设备」时，从权威来源取（桌面端读 `config.json`），不要取会话对象里的副本
- 请求参数里出现 `device_id` 时先确认语义：工具调用的 `device_id` 通常是**目标执行端**，不是调用方
- 协同链路（文档会话、在线名单）目前按 `user_id` 聚合，多设备会合并为一条；要区分设备需要单独设计
