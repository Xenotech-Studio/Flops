---
title: 设备与身份
group: 设备与身份
order: 1
section: build
---
# 设备与身份

Flops 用同一个 `device_id` 标识「哪台设备」。对话归属、工具调度、在线状态、协同编辑的溯源，都靠它回答「是哪里在操作」。这篇说明它从哪来、存在哪，以及几处副本之间的关系。

## 只有一个 ID

系统里没有独立于 `device_id` 的「执行端 ID」——「执行端」是设备在 Flops 中扮演的角色，不是单独的标识空间。同一个 `device_id` 既用于执行端注册，也用于在线状态上报。

格式统一为 `{platform}_{uuid}`：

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
④ 在线状态    presence:{user_id}:{device_id}        心跳读会话对象里的副本
```

`config.json` 是权威来源；`session.json` 是登录凭据包（`user_id` / `access_token` / `server_base_url` / `device_id` / 本机主密钥），不是长连接状态——WebSocket 连接只在运行时存在，不落盘。

### Web（浏览器）

```
① 铸造      localStorage["beaconDeviceId"]        web_{uuid}
② 在线状态    presence:{user_id}:{device_id}        心跳读 localStorage
```

浏览器没有文件系统，也没有执行端身份，因此只有一处副本。清空站点数据、换浏览器或换设备都会得到新的 `device_id`；无痕模式下 localStorage 不可用，会退化为仅本次会话有效的临时 ID。

### Mobile（iOS / Android）

```
① 铸造      AsyncStorage["clientInstanceId"]      生成一次 uuid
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

因此存在两类漂移：

**同一台设备在两表里分裂。** 内核的 `config.json` 被重建，而会话文件仍持有旧的 `device_id` 时，执行端表记下新 ID、在线状态报旧 ID。触发场景包括重装、更换运行用户、容器重建。会话对象里的 ID 只在为空时才会从 `config.json` 回填，非空但过期的值不会被纠正。

**同一台设备换了 ID。** Web 清缓存、Mobile 重装、桌面端删除配置，都会铸出新 ID。历史记录里的旧 ID 无法自动关联回来。

同一台物理机还可能出现多个 `device_id`——例如桌面端安装与命令行内核安装各有一份配置。判断「是不是同一台机器」不能只看 ID，`device_name` 也只是显示名（重装、改名都会变），不能作为键。

## 给开发者的约定

- **以 `device_id` 为主键**，`device_name` 只做显示；显示名按「执行端表 → 在线状态表 → `device_id` 本身」的顺序兜底
- **`device_id` 由客户端自报**，服务端只校验形态。它可以用于可观测性与归因，**不能用于授权判断**
- 需要「哪台设备」时，从权威来源取（桌面端读 `config.json`），不要取会话对象里的副本
- 请求参数里出现 `device_id` 时先确认语义：工具调用的 `device_id` 通常是**目标执行端**，不是调用方
- 协同链路（文档会话、在线名单）目前按 `user_id` 聚合，多设备会合并为一条；要区分设备需要单独设计
