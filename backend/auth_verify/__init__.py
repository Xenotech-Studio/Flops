"""
邮箱/手机号验证码注册流程：
- /api/auth/send_email_code：发码，限速 + 入库
- /api/auth/verify_email_code：验码 + 换取一次性 verify_token
- /api/auth/register：用 verify_token 落库 user，建邮箱反查索引

短信通道留口，等运营商签名/模板审过后接同一套 code_store。
"""

from .routes import register_auth_verify_routes
from .notifier import CodeNotifier, DummyNotifier, TencentSESNotifier

__all__ = [
    "register_auth_verify_routes",
    "CodeNotifier",
    "DummyNotifier",
    "TencentSESNotifier",
]
