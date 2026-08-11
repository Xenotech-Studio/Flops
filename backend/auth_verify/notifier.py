"""发码通道抽象：邮件（腾讯云 SES）与短信（腾讯云 SMS）各一套 Notifier。

两条通道**协议分开**（CodeNotifier / SmsNotifier）而不是塞进同一个 Protocol：
SES 实现没有理由被迫实现 send_sms_code，反之亦然。路由层按 `sms_notifier is None`
决定是否注册短信端点，与既有的 `captcha_verifier=None` 惯例一致。
"""

from __future__ import annotations

import json
import logging
from typing import Optional, Protocol

log = logging.getLogger(__name__)


class CodeNotifier(Protocol):
    def send_email_code(self, to: str, code: str) -> None: ...
    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None: ...


class SmsNotifier(Protocol):
    def send_sms_code(self, to_e164: str, code: str) -> None: ...


class DummyNotifier:
    """开发态用：不发邮件，只把验证码打到 server stdout/日志，让本地肉眼读。"""

    def send_email_code(self, to: str, code: str) -> None:
        log.warning("[DummyNotifier] email code -> %s : %s", to, code)
        # 同时写一份到 stdout，方便本地 hot-reload server 直接看见
        print(f"[DummyNotifier] email code -> {to} : {code}", flush=True)

    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None:
        log.warning("[DummyNotifier] recovery secret -> %s : %s", to, recovery_secret_b64)
        print(f"[DummyNotifier] recovery secret -> {to} : {recovery_secret_b64}", flush=True)


class DummySmsNotifier:
    """开发态用：不发短信（不花钱），只把验证码打到 server stdout/日志。"""

    def send_sms_code(self, to_e164: str, code: str) -> None:
        log.warning("[DummySmsNotifier] sms code -> %s : %s", to_e164, code)
        print(f"[DummySmsNotifier] sms code -> {to_e164} : {code}", flush=True)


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


class TencentSMSNotifier:
    """腾讯云 SMS（短信）发码实现。region 可选 ap-guangzhou / ap-beijing / ap-nanjing
    （短信资源不按地域隔离，填哪个都能发，就近即可）。"""

    def __init__(
        self,
        *,
        secret_id: str,
        secret_key: str,
        region: str,
        sdk_app_id: str,
        sign_name: str,
        template_id: str,
    ):
        from tencentcloud.common import credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.sms.v20210111 import sms_client

        cred = credential.Credential(secret_id, secret_key)
        http_profile = HttpProfile()
        http_profile.endpoint = "sms.tencentcloudapi.com"
        http_profile.reqTimeout = 10
        client_profile = ClientProfile()
        client_profile.httpProfile = http_profile

        self._client = sms_client.SmsClient(cred, region, client_profile)
        self._sdk_app_id = str(sdk_app_id)
        # SignName 必须是签名**内容**（如"深圳异度次元科技"），不是签名 ID
        self._sign_name = sign_name
        self._template_id = str(template_id)

    def send_sms_code(self, to_e164: str, code: str) -> None:
        """发一条验证码短信。to_e164 必须是 E.164（+8613800138000）。

        ⚠️ SendSms 返回 HTTP 200 **不代表发送成功**：业务结果在 SendStatusSet[].Code 里，
        SDK 不会为业务失败抛异常。签名未审过 / 模板变量个数对不上 / 号码格式错，
        全都是 200 + 非 Ok 的 Code。这里显式判 Ok，失败抛异常交给路由层转 502。
        """
        from tencentcloud.sms.v20210111 import models

        req = models.SendSmsRequest()
        req.SmsSdkAppId = self._sdk_app_id
        req.SignName = self._sign_name
        req.TemplateId = self._template_id
        # 模板参数个数必须与已审模板的变量个数一致；我们的模板只有 {1} = 验证码
        req.TemplateParamSet = [code]
        req.PhoneNumberSet = [to_e164]

        resp = self._client.SendSms(req)
        statuses = getattr(resp, "SendStatusSet", None) or []
        if not statuses:
            raise RuntimeError("SendSms 返回空 SendStatusSet")
        st = statuses[0]
        if getattr(st, "Code", None) != "Ok":
            raise RuntimeError(
                f"SendSms failed: code={getattr(st, 'Code', '?')} "
                f"message={getattr(st, 'Message', '?')}"
            )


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


def build_default_sms_notifier() -> Optional[SmsNotifier]:
    """根据 config.py 是否提供 SMS 配置，决定用真发还是 Dummy。

    与 build_default_notifier 同构：密钥复用 TENCENT_SECRET_*（与 COS / 搜索 / SES /
    Captcha 共用同一对；主账号密钥开箱可用，子账号密钥需在 CAM 挂 QcloudSMSFullAccess）。
    四项业务配置缺任一 → 回退 DummySmsNotifier，验证码只打日志、不真发、不花钱，
    本地联调无需任何腾讯云配置。

    返回 None 的情况：SDK 未安装（tencentcloud-sdk-python-sms）且配置齐全 —— 此时
    与其在 import 期炸掉整个 server，不如让短信端点不注册、其余功能照常。
    """
    try:
        import config
    except Exception:
        config = None

    secret_id = getattr(config, "TENCENT_SECRET_ID", None) if config else None
    secret_key = getattr(config, "TENCENT_SECRET_KEY", None) if config else None
    sdk_app_id = getattr(config, "FLOPS_SMS_SDK_APP_ID", None) if config else None
    sign_name = getattr(config, "FLOPS_SMS_SIGN_NAME", None) if config else None
    template_id = getattr(config, "FLOPS_SMS_TEMPLATE_ID", None) if config else None
    region = getattr(config, "FLOPS_SMS_REGION", "ap-guangzhou") if config else "ap-guangzhou"

    if not (secret_id and secret_key and sdk_app_id and sign_name and template_id):
        log.warning("auth_verify: SMS 未完整配置，回退到 DummySmsNotifier（验证码会打到 server 日志）")
        return DummySmsNotifier()

    try:
        return TencentSMSNotifier(
            secret_id=secret_id,
            secret_key=secret_key,
            region=region,
            sdk_app_id=sdk_app_id,
            sign_name=sign_name,
            template_id=template_id,
        )
    except ImportError as e:
        log.error(
            "auth_verify: SMS 配置齐全但 SDK 缺失（pip install tencentcloud-sdk-python-sms）：%s", e
        )
        return None
