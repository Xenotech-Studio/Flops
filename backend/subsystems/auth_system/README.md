# auth_system —— 鉴权与账户通道

- `current_user.py`：FastAPI 鉴权依赖 `get_current_user_id`（Bearer token → user_id，经 user_system 子模块）。
- `api.py`：验证码通道（邮箱注册 / 补绑 / 找回、手机绑定）经 `register_auth_verify_routes(app, …)` 注册；
  `router` 承载 `GET /api/transport/pubkey`（客户端加密 K_conv 包用的 RSA 公钥）。
- `code_store.py` `captcha.py` `captcha_page.py` `notifier.py`：验证码的存取、限速、人机验证、邮件 / 短信发送。
- `session_store.py`：user_system 的 SessionStore 协议实现（SRP 挑战 / 用户记录 / token），server.py 经 `register_user_apis(session_store_cls=)` 注入。
- `data/`：用户表与 token 表的持久化。`access_token.py`：取用户一个有效 access token（调兄弟服务用）。

依赖：框架 crypto、infra、user_system 子模块。
端点：`/api/auth/*`、`/api/transport/pubkey`。
