"""
验证码通道（邮箱 / 手机号），共用同一套 code_store：

邮箱 —— 自助注册 + 补绑改绑 + 忘密码恢复：
- /api/auth/send_email_code：发码，限速 + 入库
- /api/auth/verify_email_code：验码 + 换取一次性 verify_token
- /api/auth/register：用 verify_token 落库 user，建邮箱反查索引
- /api/auth/bind_email：老用户补绑 / 改绑

手机号 —— 仅「绑定」（登录仍只认 user_id；将来可作为找回通道）：
- /api/auth/send_sms_code：发码，**要求登录态** + captcha 强制 + 号码/账号双日限
- /api/auth/verify_sms_code：验码 + 换取一次性 token（与邮箱 token 命名空间隔离）
- /api/auth/bind_phone：补绑 / 改绑，切 phone_index
"""

from .routes import register_auth_verify_routes
from .notifier import (
    CodeNotifier,
    DummyNotifier,
    DummySmsNotifier,
    SmsNotifier,
    SmsSendError,
    TencentSESNotifier,
    TencentSMSNotifier,
    build_default_sms_notifier,
    sms_error_hint,
    sms_error_status,
)

__all__ = [
    "register_auth_verify_routes",
    "CodeNotifier",
    "DummyNotifier",
    "TencentSESNotifier",
    "SmsNotifier",
    "SmsSendError",
    "DummySmsNotifier",
    "TencentSMSNotifier",
    "build_default_sms_notifier",
    "sms_error_hint",
    "sms_error_status",
]
