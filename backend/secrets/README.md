# `secrets/`

本目录存放各类机密文件（API keys、证书、token），整个目录被 `.gitignore` 忽略，**仅本 README 例外**（见根目录 `.gitignore` 的 `!secrets/README.md` 规则）。

新机器初始化时，这里是空的，需要从安全渠道（1Password / 加密 USB / 已有机器 scp）把所有 .p8 文件拷过来。**永远不要 commit、贴聊天、发 email**。

---

## 文件清单

### `AuthKey_XXXXXXXXXX.p8` — APNs Provider Authentication Key

服务端给 iOS 设备发推送时用来签 JWT。

- **用途**：`backend/subsystems/push_system/apns.py` 通过 `config.py` 的 `APNS_AUTH_KEY_PATH` 读取，构造 ES256 JWT 调用 `api.push.apple.com` / `api.sandbox.push.apple.com`
- **签发位置**：[Apple Developer 后台 → Keys](https://developer.apple.com/account/resources/authkeys/list) → Apple Push Notifications service (APNs)
- **Key ID**：`XXXXXXXXXX`
- **Team ID**：`TEAMIDXXXX` (Xenotech)
- **绑定范围**：Team `TEAMIDXXXX` 下所有 App ID 通用（不限 bundle id）
- **配套环境变量 / 配置**（在 `config.py`）：
  - `APNS_AUTH_KEY_PATH = "secrets/AuthKey_XXXXXXXXXX.p8"`
  - `APNS_KEY_ID = "XXXXXXXXXX"`
  - `APNS_TEAM_ID = "TEAMIDXXXX"`
  - `APNS_BUNDLE_ID = "com.xenotech.FlopsMobile"`
- **有效期**：永久（除非主动 revoke）
- **revoke 后果**：所有 APNs 推送立即失败（`InvalidProviderToken`），需重建 + 改 `config.py`

### `AuthKey_YYYYYYYYYY.p8` — App Store Connect API Key

CI / 本地脚本通过 ASC API 上传 IPA 到 TestFlight / App Store 用。

- **存放位置**：`FlopsMobile/secrets/AuthKey_YYYYYYYYYY.p8`（归属 FlopsMobile 子仓库，不在本目录）
- **用途**：`FlopsMobile/scripts/build-and-upload-ios.js` 通过 `FlopsMobile/ios-upload-config.json` 的 `ASC_API_KEY_PATH` 读取，调用 `xcrun altool --upload-app --apiKey ...` 上传 build
- **签发位置**：[App Store Connect → Users and Access → Integrations](https://appstoreconnect.apple.com/access/integrations) → Team Keys
- **Key ID**：`YYYYYYYYYY`
- **Issuer ID**：`00000000-0000-0000-0000-000000000000`（Team `TEAMIDXXXX` 下所有 ASC API keys 共享同一个 Issuer ID）
- **角色**：`App Manager`（可上传 build、管理 TestFlight；不能删 app / 改财务设置）
- **配套配置**（在 `FlopsMobile/ios-upload-config.json`）：
  - `ASC_API_KEY_ID = "YYYYYYYYYY"`
  - `ASC_ISSUER_ID = "00000000-0000-0000-0000-000000000000"`
  - `ASC_API_KEY_PATH = "secrets/AuthKey_YYYYYYYYYY.p8"`
- **有效期**：永久（除非主动 revoke）
- **revoke 后果**：CI 无法上传新 build；TestFlight 上已发布给 testers 的 build / App Store 上架的 app 不受影响

---

## 区分：APNs Key vs ASC API Key

两者都是 `.p8` 文件、都是 ES256、文件格式完全一样，但**用途和后台来源完全不同**，不能混用：

| 项 | APNs Key | ASC API Key |
|---|---|---|
| 后台位置 | Apple Developer Portal → Keys | App Store Connect → Integrations |
| 给谁用 | 后端服务（推 push 给设备） | CI（上传 build 给 ASC） |
| JWT iss | Team ID (`TEAMIDXXXX`) | Issuer ID (UUID) |
| JWT aud | (none，APNs 协议自有) | `appstoreconnect-v1` |
| 失误后果 | 推不动 push | 传不动 build |

判断手里某个 .p8 是哪种最简单的方法：看签发后台。文件本身没法区分。

---

## 配套的 .gitignore 客户端配置文件

除了本目录下的 .p8 文件，部分子模块还有同样不进 git 的 JSON 配置（包含本目录下 .p8 的引用路径），换机器后需要一并重建：

| 文件 | 用途 | 模板 |
|---|---|---|
| `FlopsMobile/upload-config.json` | Android 上传 Flops 后端的 token | （无） |
| `FlopsMobile/ios-upload-config.json` | iOS TestFlight 上传的 ASC API Key 引用 | `FlopsMobile/ios-upload-config.example.json` |

新机器 setup 时，复制 example 文件 → 填真实值 → 确认 `git status` 不显示该文件。

## 添加新 key 时

1. 文件名约定：`AuthKey_<KEY_ID>.p8`（这是 Apple 默认命名，部分工具如 `xcrun altool` 默认按这个命名查找）
2. `chmod 600 AuthKey_xxx.p8`
3. **更新本 README**：在上面加一节，列 Key ID / Issuer ID（如有）/ 用途 / 关联代码 / revoke 后果
4. 在对应 config 文件（`config.py` / `upload-config.json` / 其他）里引用

## 丢失 / 泄漏时的应急流程

1. 立即去 Apple 后台 **revoke** 该 key
2. 如果是 APNs key 泄漏：所有人都能给你的 app 发推送（中等危害，不能直接读用户数据）
3. 如果是 ASC API key 泄漏：泄漏者能上传任意 build 到你的 app（**高危**，可能被替换成恶意 build 推给 TestFlight users）
4. 重建 key、更新 secrets/、改 config，全机器同步
