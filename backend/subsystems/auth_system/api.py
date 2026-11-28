"""自助注册的三段式路由：发码 / 验码 / 落库；以及老用户补绑/改绑邮箱。"""

import datetime
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, cast

from infra.transport_key import TRANSPORT_KEY
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from flops_agent.crypto import TransportError, public_key_pem

from . import code_store
from .data import user_mutation
from .user_mirror import publish_pending_contacts, publish_user_revision
from .captcha import CaptchaVerifier
from .captcha_page import render_captcha_page
from .notifier import CodeNotifier, SmsNotifier, SmsSendError, sms_error_hint, sms_error_status

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_valid_email(email: str) -> bool:
    return bool(email and len(email) < 256 and EMAIL_RE.match(email))


def _client_ip(req: Request) -> str:
    """Flops 部署在 Nginx 反代后；FastAPI 直接读 request.client.host 会是 127.0.0.1。
    优先 X-Forwarded-For 第一段（链路最前端的真实客户端）。"""
    forwarded = req.headers.get("x-forwarded-for") if req else None
    if forwarded:
        ip = forwarded.split(",")[0].strip()
        if ip:
            return ip
    return req.client.host if (req and req.client) else ""


def register_auth_verify_routes(
    app: FastAPI,
    *,
    notifier: CodeNotifier,
    get_current_user_id: Callable[..., str],
    captcha_verifier: Optional[CaptchaVerifier] = None,
    captcha_app_id: Optional[Any] = None,
    sms_notifier: Optional[SmsNotifier] = None,
    sqlite_accounts: bool = False,
) -> None:
    """
    注册自助注册相关 API 路由。

    依赖：register_user_apis 已经被调用过（app.state.redis_user 可用）。

    参数:
      notifier: 实现 send_email_code(to, code) 的对象。
      get_current_user_id: FastAPI 依赖项，bind_email 用它解析 Bearer token。
      captcha_verifier: 实现 verify(ticket, randstr, user_ip)->bool 的对象；None = 跳过 captcha。
      captcha_app_id: 公开给前端的 captcha 业务 ID（纯数字）；None 表示前端跳过 captcha。
      sms_notifier: 实现 send_sms_code(to_e164, code) 的对象；None = 不注册手机号绑定端点
                    （与 captcha_verifier=None 同一惯例）。
    """

    def _redis():
        r = getattr(app.state, "redis_user", None)
        if r is None:
            raise HTTPException(status_code=500, detail="redis_user 未初始化")
        return r

    def _owner(channel: user_mutation.ContactChannel, address: str) -> str | None:
        if sqlite_accounts:
            return user_mutation.contact_owner(channel, address)
        return code_store.get_owner(_redis(), address, ch=channel)

    def _read_account(user_id: str) -> tuple[Any, int | None]:
        if sqlite_accounts:
            revision = user_mutation.read_user_revision(user_id)
            return revision.profile, revision.revision
        raw = _redis().get(f"user:{user_id}")
        return (json.loads(raw) if raw else None), None

    def _exists(user_id: str) -> bool:
        if sqlite_accounts:
            return _read_account(user_id)[0] is not None
        return bool(_redis().exists(f"user:{user_id}"))

    def _publish(revision: user_mutation.UserRevision) -> None:
        try:
            if publish_user_revision(_redis(), revision):
                publish_pending_contacts(_redis())
        except Exception:
            log.warning("Committed account update awaits Redis publication")

    def _write_verified_contact(
        profile: dict[str, Any], channel: user_mutation.ContactChannel, address: str,
        previous_address: str | None, *, creating: bool = False, expected_revision: int | None = None,
    ) -> None:
        try:
            revision = user_mutation.mutate_user(
                profile["id"], "create" if creating else "update", lambda _: profile,
                expected_revision=expected_revision, verified_contact=(channel, address, previous_address),
            )
        except user_mutation.ContactConflict as exc:
            detail = "该邮箱已被注册" if channel == "email" else "该手机号已被其他账号绑定"
            raise HTTPException(status_code=400, detail=detail) from exc
        except user_mutation.UserWriteConflict as exc:
            detail = "该用户ID 已被占用" if creating else "用户资料已更新，请重试"
            raise HTTPException(status_code=400 if creating else 409, detail=detail) from exc
        _publish(revision)

    @app.get("/api/auth/config")
    async def auth_config():  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """前端启动时拉一次：知不知道要弹 captcha + 用哪个 AppId + 显不显示手机号绑定入口。"""
        return {
            "captcha_enabled": captcha_verifier is not None and captcha_app_id is not None,
            "captcha_app_id": captcha_app_id,
            # 短信通道强制 captcha（见 send_sms_code），所以两者都齐才算真正可用
            "sms_enabled": sms_notifier is not None and captcha_verifier is not None,
        }

    @app.get("/api/auth/captcha.html", response_class=HTMLResponse)
    async def captcha_page():  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """移动端 WebView 用的验证码承载页。

        必须由服务端以真实 https 源提供 —— RN 侧内联 HTML 的话页面源是
        about:blank，腾讯云风控会判为异常设备导致验证码不可用。
        页面只含公开的 CaptchaAppId，无机密；未配置 captcha 时 404。
        """
        if captcha_app_id is None:
            raise HTTPException(status_code=404, detail="captcha 未配置")
        try:
            html = render_captcha_page(captcha_app_id)
        except ValueError as e:
            log.error("captcha_page: %s", e)
            raise HTTPException(status_code=500, detail="captcha 配置有误")
        return HTMLResponse(
            content=html,
            headers={
                # WebView 是顶层文档加载，不受影响；顺手挡掉第三方 iframe 套用
                "X-Frame-Options": "DENY",
                "Cache-Control": "public, max-age=300",
            },
        )

    @app.post("/api/auth/send_email_code")
    async def send_email_code(payload: Dict[str, Any], request: Request):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        email = (payload.get("email") or "").strip().lower()
        if not _is_valid_email(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")

        # 先做 Redis 侧的廉价检查 —— 别让用户解了 captcha 才发现冷却中或邮箱已占。
        # captcha 校验放在最后，且仅在所有 Redis 检查通过后执行；daily 计数也在 captcha 通过后才加，
        # 这样匿名脚本无法仅靠重复打 API 就把某个邮箱的日上限刷爆来锁人。
        r = _redis()
        if _owner("email", email) is not None:
            raise HTTPException(status_code=400, detail="该邮箱已被注册")
        if code_store.cooldown_active(r, email):
            raise HTTPException(status_code=429, detail="发送过于频繁，请稍后再试")

        # 人机验证（captcha 未配置时直接放行；防滥用仍靠 cooldown / daily limit 兜底）
        if captcha_verifier is not None:
            ticket = (payload.get("captcha_ticket") or "").strip()
            randstr = (payload.get("captcha_randstr") or "").strip()
            if not ticket or not randstr:
                raise HTTPException(status_code=400, detail="缺少人机验证凭据")
            ok = captcha_verifier.verify(
                ticket=ticket, randstr=randstr, user_ip=_client_ip(request)
            )
            if not ok:
                raise HTTPException(status_code=400, detail="人机验证未通过，请重试")

        if code_store.incr_daily(r, email) > code_store.DAILY_SEND_LIMIT:
            raise HTTPException(status_code=429, detail="该邮箱今日发送次数已达上限")

        code = code_store.gen_code()
        code_store.store_code(r, email, code)
        code_store.set_cooldown(r, email)
        try:
            notifier.send_email_code(email, code)
        except Exception:
            log.exception("send_email_code: notifier failed for %s", email)
            raise HTTPException(status_code=502, detail="验证码发送失败，请稍后重试")

        return {"ok": True, "cooldown": code_store.RESEND_COOLDOWN, "code_ttl": code_store.CODE_TTL}

    @app.post("/api/auth/verify_email_code")
    async def verify_email_code(payload: Dict[str, Any]):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        email = (payload.get("email") or "").strip().lower()
        code = (payload.get("code") or "").strip()
        if not _is_valid_email(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
        if not code:
            raise HTTPException(status_code=400, detail="验证码不能为空")

        r = _redis()
        data = code_store.get_code(r, email)
        if not data:
            raise HTTPException(status_code=400, detail="验证码已过期或未发送")
        if int(data.get("attempts", 0)) >= code_store.MAX_ATTEMPTS:
            code_store.consume_code(r, email)
            raise HTTPException(status_code=429, detail="尝试次数过多，请重新获取")
        if str(data.get("code")) != code:
            code_store.bump_attempts(r, email)
            raise HTTPException(status_code=400, detail="验证码不正确")

        code_store.consume_code(r, email)
        token = code_store.store_token(r, email)
        return {"ok": True, "verify_token": token, "token_ttl": code_store.TOKEN_TTL}

    @app.post("/api/auth/register")
    async def register(payload: Dict[str, Any]):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id = (payload.get("id") or "").strip()
        email_in = (payload.get("email") or "").strip().lower()
        token = payload.get("verify_token") or ""

        # 新前端走 SRP 三件套；老前端可能只发 password 明文（迁移期兼容）
        srp_salt = (payload.get("srp_salt") or "").strip()
        srp_verifier = (payload.get("srp_verifier") or "").strip()
        password_envelope = (payload.get("password_envelope") or "").strip()
        password = payload.get("password") or ""

        # Phase 1+ 可选：把 K_user 体系字段也带上（KDK 包的 K_user / boss envelope /
        # opt-in recovery）。不传也行 —— 老登录侧 Phase 1 客户端登录后会通过
        # /api/srp/upload_k_user 补一次。这里全是 additive。
        k_user_blob_in = (payload.get("k_user_blob") or "").strip()
        k_user_envelope_in = (payload.get("k_user_envelope") or "").strip()
        k_user_recovery_blob_in = (payload.get("k_user_recovery_blob") or "").strip()

        srp_complete = bool(srp_salt and srp_verifier and password_envelope)
        if not srp_complete and not password:
            raise HTTPException(status_code=400, detail="缺少密码（srp 三件套或明文 password）")

        if not user_id:
            raise HTTPException(status_code=400, detail="用户ID 不能为空")
        if ":" in user_id:
            raise HTTPException(status_code=400, detail="用户ID 不能包含冒号")
        if password and len(password) < 6:
            # 明文兜底路径仍保留 6 位下限；SRP 路径下密码强度由前端自己把关
            raise HTTPException(status_code=400, detail="密码至少 6 位")
        if not _is_valid_email(email_in):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
        if not token:
            raise HTTPException(status_code=400, detail="缺少邮箱验证 token")

        r = _redis()
        if _exists(user_id):
            raise HTTPException(status_code=400, detail="该用户ID 已被占用")
        if _owner("email", email_in) is not None:
            raise HTTPException(status_code=400, detail="该邮箱已被注册")

        bound_email = code_store.consume_token(r, token, atomic=sqlite_accounts)
        if not bound_email or bound_email != email_in:
            raise HTTPException(status_code=400, detail="邮箱未通过验证或验证已过期")

        user_data = {
            "id": user_id,
            "email": email_in,
            "created_at": datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat() + "Z",
        }
        if srp_complete:
            user_data["srp_salt"] = srp_salt
            user_data["srp_verifier"] = srp_verifier
            user_data["password_envelope"] = password_envelope
            if k_user_blob_in:
                user_data["k_user_blob"] = k_user_blob_in
            if k_user_envelope_in:
                user_data["k_user_envelope"] = k_user_envelope_in
            if k_user_recovery_blob_in:
                user_data["k_user_recovery_blob"] = k_user_recovery_blob_in
        else:
            # 老路径：留明文 password，等 migrate_plaintext_to_srp 脚本去转
            user_data["password"] = password

        # 再次防 race：登记前最后再核一次 key 与邮箱索引
        if _exists(user_id):
            raise HTTPException(status_code=400, detail="该用户ID 已被占用")
        if _owner("email", email_in) is not None:
            raise HTTPException(status_code=400, detail="该邮箱已被注册")

        if sqlite_accounts:
            _write_verified_contact(user_data, "email", email_in, None, creating=True)
        else:
            r.set(f"user:{user_id}", json.dumps(user_data).encode("utf-8"))
            r.sadd("users:index", user_id)
            code_store.set_email_index(r, email_in, user_id)
            # SQLite dual-write of new user (best-effort)
            try:
                from subsystems.user_system.user_apis import _hs_dual_save_user  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
                _hs_dual_save_user(user_data)
            except Exception as _e:  # noqa: BLE001
                import logging as _logging
                _logging.getLogger("flops.user.dualwrite").warning(
                    "auth_verify register dual-write failed uid=%s: %s", user_id, _e,
                )

        # 出参隐藏所有敏感字段（password / verifier / envelope / K_user 包/envelope/recovery）
        sensitive = {
            "password",
            "srp_verifier",
            "password_envelope",
            "k_user_blob",
            "k_user_envelope",
            "k_user_recovery_blob",
        }
        return {
            "message": "User registered successfully",
            "user": {k: v for k, v in user_data.items() if k not in sensitive},
        }

    @app.post("/api/auth/bind_email")
    async def bind_email(payload: Dict[str, Any], user_id: str = Depends(get_current_user_id)):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """老用户补绑（user 无 email）/ 改绑邮箱。

        前置：前端先走 send_email_code → verify_email_code 拿到 verify_token。
        本端只负责消费 token，把 user.email 写新值并切换 email_index。
        """
        email_in = (payload.get("email") or "").strip().lower()
        token = payload.get("verify_token") or ""
        if not _is_valid_email(email_in):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
        if not token:
            raise HTTPException(status_code=400, detail="缺少邮箱验证 token")

        r = _redis()
        key = f"user:{user_id}"
        user, revision = _read_account(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        old_email = (user.get("email") or "").strip().lower()

        # 消费 token —— 一次性
        bound_email = code_store.consume_token(r, token, atomic=sqlite_accounts)
        if not bound_email or bound_email != email_in:
            raise HTTPException(status_code=400, detail="邮箱未通过验证或验证已过期")

        # 抢 race：再核一次新邮箱是否被别人拿走（自己持有则继续）
        owner_raw = _owner("email", email_in)
        if owner_raw is not None:
            owner = owner_raw.decode("utf-8") if isinstance(owner_raw, bytes) else owner_raw
            if owner != user_id:
                raise HTTPException(status_code=400, detail="该邮箱已被注册")

        # 落库 + 切索引
        user["email"] = email_in
        if sqlite_accounts:
            _write_verified_contact(user, "email", email_in, old_email, expected_revision=revision)
        else:
            r.set(key, json.dumps(user).encode("utf-8"))
            if old_email and old_email != email_in:
                r.delete(code_store.EMAIL_INDEX_PREFIX + old_email)
            code_store.set_email_index(r, email_in, user_id)
            # SQLite dual-write
            try:
                from subsystems.user_system.user_apis import _hs_dual_save_user  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
                _hs_dual_save_user(user)
            except Exception as _e:  # noqa: BLE001
                import logging as _logging
                _logging.getLogger("flops.user.dualwrite").warning(
                    "auth_verify bind_email dual-write failed uid=%s: %s", user_id, _e,
                )

        return {
            "ok": True,
            "email": email_in,
            "previous_email": old_email or None,
        }

    # ============== 手机号绑定（短信验证码）==============
    #
    # 与邮箱三段式同构，两处**刻意的收紧**，因为每条短信都是真金白银：
    #   1. 三个端点全部要求登录（Depends(get_current_user_id)）——绑定场景用户必然已登录，
    #      匿名烧钱面直接归零。邮箱侧 send_email_code 匿名是因为注册要用，这里没这需求。
    #   2. captcha 缺失时**拒绝发送**，而不是像邮箱侧那样静默放行（routes.py 的
    #      send_email_code 注释"captcha 未配置时直接放行"）。
    #
    # 频控：**本地不做任何频率自检**，一律由下游发送通道的硬限流兜底
    # （按号码 30s≤1 条 / 1h≤5 条 / 1d≤10 条，且不可调）。
    # 曾经这里叠了一层自己的 cooldown + 号码日限 + 账号日限 + 发送锁，问题有二：
    #   - 双重限制口径不一致，用户被我们这层挡住时下游其实还有额度
    #   - 计数一旦被失败请求吃掉就把号码锁死（已修过一轮，但根子在"多此一举"）
    # 现在删干净：被限流时下游会返回 LimitExceeded.PhoneNumber* 业务码，
    # 由 sms_error_hint 翻成**我们自己口径**的中文（不出现下游服务方字样）+ 429 回给前端。
    #
    # 手机号只是账号的绑定属性：登录仍然只认 user_id，此处不引入任何登录路径。

    if sms_notifier is not None:

        def _require_sms_captcha(payload: Dict[str, Any], request: Request) -> None:
            """短信通道的人机验证：未配置 captcha 就拒绝发送（不静默放行）。"""
            if captcha_verifier is None:
                raise HTTPException(
                    status_code=503,
                    detail="短信通道要求人机验证，但服务端未配置 captcha",
                )
            ticket = (payload.get("captcha_ticket") or "").strip()
            randstr = (payload.get("captcha_randstr") or "").strip()
            if not ticket or not randstr:
                raise HTTPException(status_code=400, detail="缺少人机验证凭据")
            if not captcha_verifier.verify(
                ticket=ticket, randstr=randstr, user_ip=_client_ip(request)
            ):
                raise HTTPException(status_code=400, detail="人机验证未通过，请重试")

        @app.post("/api/auth/send_sms_code")
        async def send_sms_code(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
            payload: Dict[str, Any],
            request: Request,
            user_id: str = Depends(get_current_user_id),
        ):
            phone = code_store.normalize_phone(payload.get("phone"))
            if not phone:
                raise HTTPException(
                    status_code=400, detail="手机号格式不正确（目前仅支持中国大陆 11 位手机号）"
                )

            # 仅剩两道闸：号码归属（廉价 Redis 读，别让用户解了 captcha 才发现号被占）
            # 与 captcha。频率一概不查 —— 交给下游通道的硬限流。
            r = _redis()
            owner = _owner("phone", phone)
            if owner is not None and owner != user_id:
                raise HTTPException(status_code=400, detail="该手机号已被其他账号绑定")

            _require_sms_captcha(payload, request)

            code = code_store.gen_code()
            try:
                sms_notifier.send_sms_code(phone, code)
            except SmsSendError as e:
                # provider 原文只进日志（可能含 requestId / 账号线索），不外传
                log.warning(
                    "send_sms_code: send rejected phone=%s code=%s message=%s",
                    phone, e.code, e.provider_message,
                )
                hint = sms_error_hint(e.code)
                status = sms_error_status(e.code)
                if status == 429:
                    # 限流类：对外就是"我们系统的限制"，不提"发送失败"（听起来像故障）
                    detail = f"{hint}（{e.code}）" if hint else f"发送过于频繁，请稍后再试（{e.code}）"
                else:
                    detail = f"短信发送失败：{hint}（{e.code}）" if hint else f"短信发送失败：{e.code}"
                raise HTTPException(status_code=status, detail=detail)
            except Exception:
                log.exception("send_sms_code: unexpected failure for %s", phone)
                raise HTTPException(
                    status_code=502, detail="短信发送失败：服务暂时不可用，请稍后重试"
                )

            # 发出去了才落验证码（供 verify_sms_code 校验）。失败路径不写任何 Redis 状态。
            code_store.store_code(r, phone, code, ch=code_store.CHANNEL_PHONE)

            return {
                "ok": True,
                # 纯前端按钮倒计时用的提示值，**服务端不再据此拦截**；
                # 取 30s 是为了和下游"同号码 30s 内 1 条"对齐，按钮解禁时确实能重发。
                "cooldown": code_store.SMS_RESEND_HINT_SEC,
                "code_ttl": code_store.SMS_CODE_TTL,
            }

        @app.post("/api/auth/verify_sms_code")
        async def verify_sms_code(payload: Dict[str, Any], user_id: str = Depends(get_current_user_id)):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
            phone = code_store.normalize_phone(payload.get("phone"))
            code = (payload.get("code") or "").strip()
            if not phone:
                raise HTTPException(status_code=400, detail="手机号格式不正确")
            if not code:
                raise HTTPException(status_code=400, detail="验证码不能为空")

            r = _redis()
            data = code_store.get_code(r, phone, ch=code_store.CHANNEL_PHONE)
            if not data:
                raise HTTPException(status_code=400, detail="验证码已过期或未发送")
            if int(data.get("attempts", 0)) >= code_store.MAX_ATTEMPTS:
                code_store.consume_code(r, phone, ch=code_store.CHANNEL_PHONE)
                raise HTTPException(status_code=429, detail="尝试次数过多，请重新获取")
            if str(data.get("code")) != code:
                code_store.bump_attempts(r, phone, ch=code_store.CHANNEL_PHONE)
                raise HTTPException(status_code=400, detail="验证码不正确")

            code_store.consume_code(r, phone, ch=code_store.CHANNEL_PHONE)
            # token 存在 phone 专属命名空间，bind_email 消费不到（跨通道隔离）
            token = code_store.store_token(r, phone, ch=code_store.CHANNEL_PHONE)
            return {"ok": True, "verify_token": token, "token_ttl": code_store.SMS_TOKEN_TTL}

        @app.post("/api/auth/bind_phone")
        async def bind_phone(payload: Dict[str, Any], user_id: str = Depends(get_current_user_id)):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
            """补绑（user 无 phone）/ 改绑手机号。与 bind_email 逐行同构。

            前置：前端先走 send_sms_code → verify_sms_code 拿到 verify_token。
            本端只负责消费 token，把 user.phone 写新值并切换 phone_index。
            """
            phone_in = code_store.normalize_phone(payload.get("phone"))
            token = payload.get("verify_token") or ""
            if not phone_in:
                raise HTTPException(status_code=400, detail="手机号格式不正确")
            if not token:
                raise HTTPException(status_code=400, detail="缺少手机验证 token")

            r = _redis()
            key = f"user:{user_id}"
            user, revision = _read_account(user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="用户不存在")
            old_phone = code_store.normalize_phone(user.get("phone") or "") or ""

            # 消费 token —— 一次性
            bound_phone = code_store.consume_token(r, token, ch=code_store.CHANNEL_PHONE, atomic=sqlite_accounts)
            if not bound_phone or bound_phone != phone_in:
                raise HTTPException(status_code=400, detail="手机号未通过验证或验证已过期")

            # 抢 race：再核一次新号码是否被别人拿走（自己持有则继续）
            owner = _owner("phone", phone_in)
            if owner is not None and owner != user_id:
                raise HTTPException(status_code=400, detail="该手机号已被其他账号绑定")

            # 落库 + 切索引
            user["phone"] = phone_in
            if sqlite_accounts:
                _write_verified_contact(user, "phone", phone_in, old_phone, expected_revision=revision)
            else:
                r.set(key, json.dumps(user).encode("utf-8"))
                if old_phone and old_phone != phone_in:
                    r.delete(code_store.PHONE_INDEX_PREFIX + old_phone)
                code_store.set_phone_index(r, phone_in, user_id)
                # SQLite dual-write（phone 非 promoted 列，跟 email 一样落 meta_json）
                try:
                    from subsystems.user_system.user_apis import _hs_dual_save_user  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
                    _hs_dual_save_user(user)
                except Exception as _e:  # noqa: BLE001
                    import logging as _logging
                    _logging.getLogger("flops.user.dualwrite").warning(
                        "auth_verify bind_phone dual-write failed uid=%s: %s", user_id, _e,
                    )

            return {
                "ok": True,
                "phone": phone_in,
                "previous_phone": old_phone or None,
            }

    # ============== Tier 2 recovery key ==============
    #
    # 用户注册/改密时 opt-in 勾「生成恢复密钥并发邮件」时：
    #   1) client 现场生成 recovery_secret = 32B random
    #   2) k_user_recovery_blob = AES-GCM(K_user, recovery_secret) → 跟 SRP 三件套
    #      一起 POST 注册 / change_password（已支持）
    #   3) client 调 /api/auth/email_recovery_secret 让 server 把 recovery_secret 邮件
    #      给本人。**server 不持久 recovery_secret，仅作为短暂邮件传输介质**
    # 用户忘密码 + Tier 1 失败时：
    #   1) /api/auth/recovery/request：用户输 email → server 发验证码到该邮箱
    #   2) /api/auth/recovery/init：验证码 + email → server 回 user_id / srp_salt /
    #      k_user_recovery_blob + 一次性 recovery_token
    #   3) client 让用户输 recovery_secret（从邮件粘）→ 本地解 K_user → 新密码 →
    #      算新 SRP 三件套 + 新 k_user_blob
    #   4) /api/auth/recovery/complete：recovery_token + 新凭据 → server 替换

    @app.post("/api/auth/email_recovery_secret")
    async def email_recovery_secret(payload: Dict[str, Any], user_id: str = Depends(get_current_user_id)):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """把 client 现场生成的 recovery_secret 发邮件给当前用户。

        server 收到 → 调 notifier 发邮件 → 立刻丢弃，不持久。
        client 负责把 k_user_recovery_blob 走别的端点上传（register / change_password / upload）。
        """
        secret_b64 = (payload.get("recovery_secret") or "").strip()
        if not secret_b64 or len(secret_b64) > 200:
            raise HTTPException(status_code=400, detail="recovery_secret 缺失或非法")
        user, _ = _read_account(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        email = (user.get("email") or "").strip().lower()
        if not _is_valid_email(email):
            raise HTTPException(status_code=400, detail="账户未绑定有效邮箱")
        try:
            notifier.send_recovery_secret(email, secret_b64)
        except Exception as e:
            log.exception("send_recovery_secret failed")
            raise HTTPException(status_code=502, detail=f"邮件发送失败: {type(e).__name__}")
        return {"ok": True, "emailed_to": email}

    @app.post("/api/auth/recovery/request")
    async def recovery_request(payload: Dict[str, Any], request: Request):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """忘密码恢复第一步：用户输 email → 发验证码（同 send_email_code 的限流+captcha）。

        与 send_email_code 主要区别：不检查邮箱"被占"（这里要求邮箱已绑用户），
        其余 captcha / 冷却 / 日发送上限沿用同一套。
        """
        email = (payload.get("email") or "").strip().lower()
        if not _is_valid_email(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")
        r = _redis()
        owner_raw = _owner("email", email)
        if owner_raw is None:
            # 安全 / UX 抉择：故意不告知"邮箱不存在"以防枚举；用同样的成功响应假装发了。
            # 不耗 cooldown / daily 也行（反正没真发邮件）。
            return {"ok": True, "cooldown": 60, "code_ttl": 600}
        if code_store.cooldown_active(r, email):
            raise HTTPException(status_code=429, detail="发送过于频繁，请稍后再试")
        if captcha_verifier is not None:
            ticket = (payload.get("captcha_ticket") or "").strip()
            randstr = (payload.get("captcha_randstr") or "").strip()
            if not ticket or not randstr:
                raise HTTPException(status_code=400, detail="缺少人机验证凭据")
            if not captcha_verifier.verify(
                ticket=ticket, randstr=randstr, user_ip=_client_ip(request)
            ):
                raise HTTPException(status_code=400, detail="人机验证未通过，请重试")
        if code_store.incr_daily(r, email) > code_store.DAILY_SEND_LIMIT:
            raise HTTPException(status_code=429, detail="该邮箱今日发送次数已达上限")

        code = code_store.gen_code()
        code_store.store_code(r, email, code)
        code_store.set_cooldown(r, email)
        try:
            notifier.send_email_code(email, code)
        except Exception as e:
            log.exception("notifier.send_email_code failed during recovery")
            raise HTTPException(status_code=502, detail=f"邮件发送失败: {type(e).__name__}")
        return {"ok": True, "cooldown": 60, "code_ttl": 600}

    @app.post("/api/auth/recovery/init")
    async def recovery_init(payload: Dict[str, Any]):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """验证 email+code → 返回 k_user_recovery_blob + srp_salt + 一次性 recovery_token。"""
        email = (payload.get("email") or "").strip().lower()
        code = (payload.get("code") or "").strip()
        if not _is_valid_email(email) or not code:
            raise HTTPException(status_code=400, detail="email / code 缺失或非法")
        r = _redis()
        data = code_store.get_code(r, email)
        if not data:
            raise HTTPException(status_code=400, detail="验证码已过期或未发送")
        if int(data.get("attempts", 0)) >= code_store.MAX_ATTEMPTS:
            code_store.consume_code(r, email)
            raise HTTPException(status_code=429, detail="尝试次数过多，请重新获取")
        if str(data.get("code")) != code:
            code_store.bump_attempts(r, email)
            raise HTTPException(status_code=400, detail="验证码不正确")
        owner_raw = _owner("email", email)
        if owner_raw is None:
            raise HTTPException(status_code=400, detail="邮箱无对应账号")
        user_id = owner_raw.decode("utf-8") if isinstance(owner_raw, bytes) else owner_raw
        user, _ = _read_account(user_id)
        if user is None:
            raise HTTPException(status_code=400, detail="账户已不可用")
        srp_salt = user.get("srp_salt")
        k_user_recovery_blob = user.get("k_user_recovery_blob")
        if not srp_salt or not k_user_recovery_blob:
            raise HTTPException(
                status_code=400,
                detail="此账户没有恢复密钥（未开启 Tier 2）。请通过工单走人工恢复（Tier 3）。",
            )
        code_store.consume_code(r, email)
        # recovery_token 用 store_token 同一份机制：10 分钟 TTL，一次性。
        token = code_store.store_token(r, email)
        return {
            "ok": True,
            "user_id": user_id,
            "srp_salt": srp_salt,
            "k_user_recovery_blob": k_user_recovery_blob,
            "recovery_token": token,
        }

    @app.post("/api/auth/recovery/complete")
    async def recovery_complete(payload: Dict[str, Any]):  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        """凭一次性 recovery_token 替换用户的 SRP 凭据 + k_user_blob。

        client 端：用 recovery_secret 解 k_user_recovery_blob → K_user → 用新密码
        派 KDK_new → 包出新 k_user_blob + 同时算 SRP 三件套（新 salt/verifier/envelope）。
        全部塞进 body POST 来这里。
        """
        email = (payload.get("email") or "").strip().lower()
        token = (payload.get("recovery_token") or "").strip()
        new_salt = (payload.get("srp_salt") or "").strip()
        new_verifier = (payload.get("srp_verifier") or "").strip()
        new_envelope = (payload.get("password_envelope") or "").strip()
        new_k_user_blob = (payload.get("k_user_blob") or "").strip()
        if not email or not token or not new_salt or not new_verifier or not new_envelope or not new_k_user_blob:
            raise HTTPException(status_code=400, detail="recovery_complete: 缺少必要字段")
        r = _redis()
        bound = code_store.consume_token(r, token, atomic=sqlite_accounts)
        if not bound or bound != email:
            raise HTTPException(status_code=400, detail="recovery_token 已过期或不匹配")
        owner_raw = _owner("email", email)
        if owner_raw is None:
            raise HTTPException(status_code=400, detail="邮箱无对应账号")
        user_id = owner_raw.decode("utf-8") if isinstance(owner_raw, bytes) else owner_raw
        # 复用 user_system.srp_apis.set_srp_credentials：含同一套写库 + 清明文 password 兜底
        from subsystems.user_system.srp_apis import set_srp_credentials
        # 可选：客户端 happy path 也允许重发 recovery_blob（如果用户在恢复时换了新 recovery_secret）
        opt_k_user_envelope = (payload.get("k_user_envelope") or "").strip() or None
        opt_k_user_recovery_blob = (payload.get("k_user_recovery_blob") or "").strip() or None
        if sqlite_accounts:
            from subsystems.user_system.srp_apis import _apply_srp_credentials  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]

            def recover(profile: dict[str, Any] | None) -> dict[str, Any] | None:
                if profile is None:
                    raise HTTPException(status_code=404, detail="User not found")
                _apply_srp_credentials(
                    profile, new_salt, new_verifier, new_envelope,
                    k_user_blob=new_k_user_blob,
                    k_user_envelope=opt_k_user_envelope,
                    k_user_recovery_blob=opt_k_user_recovery_blob,
                )
                return profile

            try:
                revision = user_mutation.mutate_user(
                    user_id, "update", recover, required_contact=("email", email),
                )
            except user_mutation.ContactConflict as exc:
                raise HTTPException(status_code=400, detail="邮箱无对应账号") from exc
            except user_mutation.UserWriteConflict as exc:
                raise HTTPException(status_code=404, detail="User not found") from exc
            _publish(revision)
        else:
            set_srp_credentials(
                r, user_id,
                new_salt, new_verifier, new_envelope,
                k_user_blob=new_k_user_blob,
                k_user_envelope=opt_k_user_envelope,
                k_user_recovery_blob=opt_k_user_recovery_blob,
            )
        # 强制其他设备登出，所有 access_token 作废（连带清理 lookup 反向索引）
        try:
            from subsystems.user_system.user_apis import _hs_dual_delete_token  # pyright: ignore[reportPrivateUsage]
        except Exception:
            _hs_dual_delete_token = None  # noqa
        try:
            for tk in cast(List[Any], r.keys(f"access_token:{user_id}:*") or []):
                tk_s = tk.decode("utf-8") if isinstance(tk, (bytes, bytearray)) else str(tk)
                tok = tk_s.split(":")[-1]
                r.delete(tk)
                r.delete(f"access_token_lookup:{tok}")
                if _hs_dual_delete_token is not None:
                    _hs_dual_delete_token(tok)
        except Exception:
            pass
        return {"ok": True, "user_id": user_id, "message": "Password reset; all sessions revoked"}


# ── 不需要注入依赖的端点走 router（server.py include）────────────────────────
router = APIRouter()


@router.get("/api/transport/pubkey")
def get_transport_pubkey() -> Dict[str, str]:
    """transport 公钥：客户端拉一次 forever 缓存，用来加密 K_conv 包。返回格式与 /api/srp/pubkey 对齐。"""
    try:
        pem = public_key_pem(TRANSPORT_KEY)
    except TransportError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"pubkey_pem": pem, "alg": "RSA-OAEP-SHA256"}
