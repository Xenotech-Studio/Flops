# passkey_system

Flops Passkeys 端到端加密（E2EE）凭据库与可信设备同步子系统（Layer 2）。

## 职责
- 按 `user_id` 严格隔离每个账号的 Passkey 加密库元数据（`passkey_vault`）与可信设备目录（`passkey_device`）。
- 设备身份不信任自报 `device_id`：每台设备持有本地 Ed25519 签名密钥对与 X25519 加密密钥对；服务端在所有同步与管理接口校验 Ed25519 请求签名、时间戳窗口与防重放 nonce（`passkey_auth_nonce`）。
- 仅保存不透明密文信封：设备密钥包裹信封（`passkey_device_envelope`）与 Passkey 记录密文/删除墓碑（`passkey_record`）。服务端不接触、不存储任何 Passkey 私钥、明文 RP ID、明文账号或 `K_pk_vault` 明文，也不做服务端/管理员恢复包裹。
- 支持首台设备引导建库、新设备待批准登记与短校验码、已授权可信设备显式签名批准、设备撤销与原子 `key_epoch` 密钥轮换、CAS `revision` 冲突检测（409 返回远端密文供客户端解密合并）以及全设备丢失后的显式重设库。

## 依赖
- `infra.sqlite`
- `subsystems.auth_system.current_user`
- `cryptography`（Ed25519 验签）

## 端点
- `GET /api/passkeys/status`
- `POST /api/passkeys/devices/enroll`
- `POST /api/passkeys/devices/{target_device_id}/approve`
- `GET /api/passkeys/devices/me/envelope`
- `POST /api/passkeys/devices/{target_device_id}/revoke`
- `GET /api/passkeys/records`
- `PUT /api/passkeys/records/{credential_id}`
- `POST /api/passkeys/vault/reset`
