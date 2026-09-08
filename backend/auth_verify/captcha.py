"""腾讯云 CAPTCHA 验证（DescribeCaptchaResult）。

DescribeCaptchaResult 用主账号 TENCENT_SECRET_* 做 HTTP 签名；body 里再带
captcha 业务的 CaptchaAppId + AppSecretKey + 用户提交的 Ticket/Randstr/UserIp。
返回 CaptchaCode == 1 算通过，== 21 是腾讯云容灾票据，按官方建议业务侧放过。
"""

import json
import logging
from typing import Optional

log = logging.getLogger(__name__)

# 业务侧应该当 "通过" 处理的码：1 = 验证通过；21 = 容灾票据，腾讯云侧异常时返回，业务放过避免误伤。
PASS_CODES = {1, 21}


class CaptchaVerifier:
    def __init__(
        self,
        *,
        tencent_secret_id: str,
        tencent_secret_key: str,
        captcha_app_id: int,
        captcha_app_secret: str,
    ):
        # 腾讯云 SDK 未随包发布类型 stub，以下调用点均属此故
        from tencentcloud.common import credential  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.client_profile import ClientProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.common.profile.http_profile import HttpProfile  # pyright: ignore[reportMissingTypeStubs]
        from tencentcloud.captcha.v20190722 import captcha_client  # pyright: ignore[reportMissingTypeStubs]

        cred = credential.Credential(tencent_secret_id, tencent_secret_key)
        http_p = HttpProfile()
        http_p.endpoint = "captcha.tencentcloudapi.com"
        client_p = ClientProfile()
        client_p.httpProfile = http_p

        self._client = captcha_client.CaptchaClient(cred, "", client_p)
        self._app_id = int(captcha_app_id)
        self._app_secret = captcha_app_secret

    def verify(self, *, ticket: str, randstr: str, user_ip: str) -> bool:
        """通过 → True；不通过或异常 → False。异常会被吞，记日志。"""
        from tencentcloud.captcha.v20190722 import models  # pyright: ignore[reportMissingTypeStubs]

        if not ticket or not randstr:
            return False
        if not user_ip:
            # UserIp 是必填，没拿到就拒（说明 XFF 解析有问题）
            log.warning("captcha verify: user_ip missing")
            return False

        try:
            req = models.DescribeCaptchaResultRequest()
            req.from_json_string(json.dumps({  # pyright: ignore[reportUnknownMemberType]
                "CaptchaType": 9,
                "Ticket": ticket,
                "Randstr": randstr,
                "UserIp": user_ip,
                "CaptchaAppId": self._app_id,
                "AppSecretKey": self._app_secret,
            }))
            resp = self._client.DescribeCaptchaResult(req)  # pyright: ignore[reportUnknownMemberType]
            code = getattr(resp, "CaptchaCode", None)
            if code not in PASS_CODES:
                log.warning(
                    "captcha verify failed: code=%s msg=%s",
                    code, getattr(resp, "CaptchaMsg", ""),
                )
                return False
            return True
        except Exception:
            log.exception("captcha verify: exception")
            return False


def build_default_verifier() -> Optional[CaptchaVerifier]:
    """根据 config.py 决定是否启用 captcha。任一缺失返回 None，路由侧跳过校验。"""
    try:
        import config
    except Exception:
        config = None

    if config is None:
        return None

    secret_id = getattr(config, "TENCENT_SECRET_ID", None)
    secret_key = getattr(config, "TENCENT_SECRET_KEY", None)
    app_id = getattr(config, "FLOPS_CAPTCHA_APP_ID", None)
    app_secret = getattr(config, "FLOPS_CAPTCHA_APP_SECRET", None)

    if not (secret_id and secret_key and app_id and app_secret):
        log.warning("auth_verify: captcha 未完整配置，注册/补绑跳过人机验证（仅靠频次限速兜底）")
        return None

    return CaptchaVerifier(
        tencent_secret_id=secret_id,
        tencent_secret_key=secret_key,
        captcha_app_id=app_id,
        captcha_app_secret=app_secret,
    )
