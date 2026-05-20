"""发码通道抽象：邮件先实现（腾讯云 SES），将来加 SMS 直接补一个 Notifier。"""

import json
import logging
from typing import Protocol

log = logging.getLogger(__name__)


class CodeNotifier(Protocol):
    def send_email_code(self, to: str, code: str) -> None: ...
    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None: ...


class DummyNotifier:
    """开发态用：不发邮件，只把验证码打到 server stdout/日志，让本地肉眼读。"""

    def send_email_code(self, to: str, code: str) -> None:
        log.warning("[DummyNotifier] email code -> %s : %s", to, code)
        # 同时写一份到 stdout，方便本地 hot-reload server 直接看见
        print(f"[DummyNotifier] email code -> {to} : {code}", flush=True)

    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None:
        log.warning("[DummyNotifier] recovery secret -> %s : %s", to, recovery_secret_b64)
        print(f"[DummyNotifier] recovery secret -> {to} : {recovery_secret_b64}", flush=True)


class TencentSESNotifier:
    """腾讯云 SES（邮件推送）发码实现。region 必须落在 SES 支持的 ap-guangzhou / ap-hongkong。"""

    def __init__(
        self,
        *,
        secret_id: str,
        secret_key: str,
        region: str,
        from_email: str,
        template_id: int,
        subject: str = "Flops 验证码",
    ):
        from tencentcloud.common import credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.ses.v20201002 import ses_client

        cred = credential.Credential(secret_id, secret_key)
        http_profile = HttpProfile()
        http_profile.endpoint = "ses.tencentcloudapi.com"
        client_profile = ClientProfile()
        client_profile.httpProfile = http_profile

        self._client = ses_client.SesClient(cred, region, client_profile)
        self._from = from_email
        self._template_id = int(template_id)
        self._subject = subject

    def send_email_code(self, to: str, code: str) -> None:
        from tencentcloud.ses.v20201002 import models

        req = models.SendEmailRequest()
        req.from_json_string(json.dumps({
            "FromEmailAddress": self._from,
            "Destination": [to],
            "Subject": self._subject,
            "Template": {
                "TemplateID": self._template_id,
                "TemplateData": json.dumps({"code": code}),
            },
        }))
        self._client.SendEmail(req)

    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None:
        """复用同一邮件模板（{code} 槽位）；recovery_secret 字符长一点而已。
        用户邮箱里看到："您的恢复密钥：<base64 串>。请妥善保存，丢密码时凭此恢复加密对话历史。"
        如果模板里 wording 写死成"验证码"会让用户困惑——建议为 recovery 单独开 template 后改这里。
        """
        from tencentcloud.ses.v20201002 import models

        req = models.SendEmailRequest()
        req.from_json_string(json.dumps({
            "FromEmailAddress": self._from,
            "Destination": [to],
            "Subject": "Flops 加密对话恢复密钥",
            "Template": {
                "TemplateID": self._template_id,
                "TemplateData": json.dumps({"code": recovery_secret_b64}),
            },
        }))
        self._client.SendEmail(req)


def build_default_notifier() -> CodeNotifier:
    """根据 config.py 是否提供 SES 配置，决定用真发还是 Dummy。"""
    try:
        import config
    except Exception:
        config = None

    secret_id = getattr(config, "TENCENT_SECRET_ID", None) if config else None
    secret_key = getattr(config, "TENCENT_SECRET_KEY", None) if config else None
    from_email = getattr(config, "FLOPS_SES_FROM_EMAIL", None) if config else None
    template_id = getattr(config, "FLOPS_SES_TEMPLATE_ID", None) if config else None
    region = getattr(config, "FLOPS_SES_REGION", "ap-guangzhou") if config else "ap-guangzhou"
    subject = getattr(config, "FLOPS_SES_SUBJECT", "Flops 验证码") if config else "Flops 验证码"

    if not (secret_id and secret_key and from_email and template_id):
        log.warning("auth_verify: SES 未完整配置，回退到 DummyNotifier（验证码会打到 server 日志）")
        return DummyNotifier()

    return TencentSESNotifier(
        secret_id=secret_id,
        secret_key=secret_key,
        region=region,
        from_email=from_email,
        template_id=template_id,
        subject=subject,
    )
