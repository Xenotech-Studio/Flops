"""发码通道抽象：邮件（腾讯云 SES）与短信（腾讯云 SMS）各一套 Notifier。

两条通道**协议分开**（CodeNotifier / SmsNotifier）而不是塞进同一个 Protocol：
SES 实现没有理由被迫实现 send_sms_code，反之亦然。路由层按 `sms_notifier is None`
决定是否注册短信端点，与既有的 `captcha_verifier=None` 惯例一致。
"""

from __future__ import annotations

import json
import logging
from typing import Any, List, Optional, Protocol

log = logging.getLogger(__name__)


class CodeNotifier(Protocol):
    def send_email_code(self, to: str, code: str) -> None: ...
    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None: ...


class SmsNotifier(Protocol):
    def send_sms_code(self, to_e164: str, code: str) -> None: ...


class SmsSendError(RuntimeError):
    """短信发送失败，携带**可安全外传**的发送通道业务错误码。

    `code`  —— 如 "FailedOperation.InsufficientBalanceInSmsPackage"。只是错误分类，
               不含密钥 / 账号 ID / requestId / 内网地址，可以直接进 HTTP detail 给前端展示。
    `provider_message` —— 发送通道返回的原文。**只进服务端日志**，不外传：里面可能夹带
               requestId、账号线索等排查信息，也可能带上游厂商名，与对外口径冲突。

    原先这里抛裸 RuntimeError，路由层只回 `type(e).__name__` → 前端永远只看到
    "短信发送失败: RuntimeError"，等于没有错误信息。
    """

    def __init__(self, code: str, message: str = "", *, provider_message: str = ""):
        self.code = (code or "UnknownError").strip()
        self.provider_message = provider_message or ""
        super().__init__(message or self.code)


# 发送通道业务错误码 → 面向用户的中文。
#
# 口径约定（产品决策）：**一律用"我们系统的限制"的语气**。
# 频率上限实际由下游发送通道强制（30s≤1 条 / 1h≤5 条 / 1d≤10 条，不可调），
# 本地已不再做任何频率自检；但对用户就说成是本系统的规则 ——
# 文案里不出现"运营商 / 服务商 / 第三方"之类把责任外推的字眼。
# 括号里的原始错误码由路由层附加，供排查用，不影响可读性。
#
# 未收录的码不翻译，只回原码（见 sms_error_hint），不影响可诊断性。
SMS_ERROR_HINTS = {
    # —— 频率类：用户最常撞到的，措辞要给出明确的等待预期 ——
    "PhoneNumberThirtySecondLimit": "发送过于频繁，请 30 秒后再试",
    "PhoneNumberOneHourLimit": "发送过于频繁，请稍后再试（1 小时内最多 5 条）",
    "PhoneNumberDailyLimit": "今日发送次数已达上限，请明天再试（每天最多 10 条）",
    "DeliveryFrequencyLimit": "发送过于频繁，请稍后再试",
    "RequestLimitExceeded": "请求过于频繁，请稍后再试",
    # —— 号码类 ——
    "IncorrectPhoneNumber": "手机号格式不正确",
    "PhoneNumberInBlacklist": "该手机号已被限制接收短信，请联系管理员",
    # —— 配置 / 额度类：用户无法自助解决，一律引导找管理员 ——
    "InsufficientBalanceInSmsPackage": "短信套餐包余额不足，请联系管理员",
    "SignatureIncorrectOrUnapproved": "短信签名配置有误，请联系管理员",
    "TemplateIncorrectOrUnapproved": "短信模板配置有误，请联系管理员",
    "TemplateParamSetNotMatchApprovedTemplate": "短信模板参数不匹配，请联系管理员",
    "SmsSdkAppIdVerifyFail": "短信应用配置有误，请联系管理员",
    "AuthFailure": "短信发送鉴权失败，请联系管理员",
    "SignatureFailure": "短信发送鉴权失败，请联系管理员",
    # —— 其它 ——
    "EmptySendStatusSet": "未收到发送结果，请稍后重试",
}

# 这些码属于"撞到了发送频率上限"，对外按 429 回（语义上就是我们系统的限流），
# 而不是 502（502 读起来像系统故障，会误导用户以为坏了）。
SMS_RATE_LIMIT_CODES = frozenset({
    "PhoneNumberThirtySecondLimit",
    "PhoneNumberOneHourLimit",
    "PhoneNumberDailyLimit",
    "DeliveryFrequencyLimit",
    "RequestLimitExceeded",
})


def _code_leaf(code: str) -> str:
    """码形如 "FailedOperation.Xxx" / "LimitExceeded.Xxx"，取叶子名做查表键，
    避免为每个前缀各写一份。"""
    return (code or "").rsplit(".", 1)[-1]


def sms_error_hint(code: str) -> str:
    """业务错误码 → 面向用户的中文；未收录返回 ''（调用方只展示原码）。"""
    if not code:
        return ""
    if code in SMS_ERROR_HINTS:
        return SMS_ERROR_HINTS[code]
    return SMS_ERROR_HINTS.get(_code_leaf(code), "")


def sms_error_status(code: str) -> int:
    """业务错误码 → 对外 HTTP 状态码。频率类 429，其余 502。"""
    if not code:
        return 502
    if code in SMS_RATE_LIMIT_CODES or _code_leaf(code) in SMS_RATE_LIMIT_CODES:
        return 429
    return 502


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
        # 腾讯云 SDK 未随包发布类型 stub，以下调用点均属此故
        from tencentcloud.common import credential  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.client_profile import ClientProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.http_profile import HttpProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.ses.v20201002 import ses_client  # pyright: ignore[reportMissingTypeStubs]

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
        from tencentcloud.ses.v20201002 import models  # pyright: ignore[reportMissingTypeStubs]

        req = models.SendEmailRequest()
        req.from_json_string(json.dumps({  # pyright: ignore[reportUnknownMemberType]
            "FromEmailAddress": self._from,
            "Destination": [to],
            "Subject": self._subject,
            "Template": {
                "TemplateID": self._template_id,
                "TemplateData": json.dumps({"code": code}),
            },
        }))
        self._client.SendEmail(req)  # pyright: ignore[reportUnknownMemberType]

    def send_recovery_secret(self, to: str, recovery_secret_b64: str) -> None:
        """复用同一邮件模板（{code} 槽位）；recovery_secret 字符长一点而已。
        用户邮箱里看到："您的恢复密钥：<base64 串>。请妥善保存，丢密码时凭此恢复加密对话历史。"
        如果模板里 wording 写死成"验证码"会让用户困惑——建议为 recovery 单独开 template 后改这里。
        """
        from tencentcloud.ses.v20201002 import models  # pyright: ignore[reportMissingTypeStubs]

        req = models.SendEmailRequest()
        req.from_json_string(json.dumps({  # pyright: ignore[reportUnknownMemberType]
            "FromEmailAddress": self._from,
            "Destination": [to],
            "Subject": "Flops 加密对话恢复密钥",
            "Template": {
                "TemplateID": self._template_id,
                "TemplateData": json.dumps({"code": recovery_secret_b64}),
            },
        }))
        self._client.SendEmail(req)  # pyright: ignore[reportUnknownMemberType]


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
        # 腾讯云 SDK 未随包发布类型 stub，以下调用点均属此故
        from tencentcloud.common import credential  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.client_profile import ClientProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.http_profile import HttpProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.sms.v20210111 import sms_client  # pyright: ignore[reportMissingTypeStubs]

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
        SDK 不会为业务失败抛异常。签名未审过 / 模板变量个数对不上 / 号码格式错 / 套餐包
        余额不足，全都是 200 + 非 Ok 的 Code。

        失败一律抛 SmsSendError（带业务码），由路由层转成 502 + 可读 detail。
        """
        from tencentcloud.sms.v20210111 import models  # pyright: ignore[reportMissingTypeStubs]

        req = models.SendSmsRequest()
        req.SmsSdkAppId = self._sdk_app_id
        req.SignName = self._sign_name
        req.TemplateId = self._template_id
        # 模板参数个数必须与已审模板的变量个数一致；我们的模板只有 {1} = 验证码
        req.TemplateParamSet = [code]
        req.PhoneNumberSet = [to_e164]

        try:
            resp = self._client.SendSms(req)  # pyright: ignore[reportUnknownMemberType]
        except Exception as e:
            # SDK 层异常（网络超时 / 凭据无效 / 签名算法失败）。
            # TencentCloudSDKException 带 .code（如 AuthFailure.SignatureFailure）；
            # 其它异常退回类名，至少让前端知道是哪一类问题。
            provider_code = getattr(e, "code", None) or type(e).__name__
            raise SmsSendError(str(provider_code), provider_message=str(e)) from e

        statuses: List[Any] = getattr(resp, "SendStatusSet", None) or []
        if not statuses:
            raise SmsSendError("EmptySendStatusSet")
        st: Any = statuses[0]
        st_code = getattr(st, "Code", None)
        if st_code != "Ok":
            raise SmsSendError(
                str(st_code or "UnknownError"),
                provider_message=str(getattr(st, "Message", "") or ""),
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
