"""自助注册的三段式路由：发码 / 验码 / 落库；以及老用户补绑/改绑邮箱。"""

import datetime
import json
import logging
import re

from fastapi import Depends, HTTPException, Request

from . import code_store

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
    app,
    *,
    notifier,
    get_current_user_id,
    captcha_verifier=None,
    captcha_app_id=None,
):
    """
    注册自助注册相关 API 路由。

    依赖：register_user_apis 已经被调用过（app.state.redis_user 可用）。

    参数:
      notifier: 实现 send_email_code(to, code) 的对象。
      get_current_user_id: FastAPI 依赖项，bind_email 用它解析 Bearer token。
      captcha_verifier: 实现 verify(ticket, randstr, user_ip)->bool 的对象；None = 跳过 captcha。
      captcha_app_id: 公开给前端的 captcha 业务 ID（纯数字）；None 表示前端跳过 captcha。
    """

    def _redis():
        r = getattr(app.state, "redis_user", None)
        if r is None:
            raise HTTPException(status_code=500, detail="redis_user 未初始化")
        return r

    @app.get("/api/auth/config")
    async def auth_config():
        """前端启动时拉一次：知不知道要弹 captcha + 用哪个 AppId。"""
        return {
            "captcha_enabled": captcha_verifier is not None and captcha_app_id is not None,
            "captcha_app_id": captcha_app_id,
        }

    @app.post("/api/auth/send_email_code")
    async def send_email_code(payload: dict, request: Request):
        email = (payload.get("email") or "").strip().lower()
        if not _is_valid_email(email):
            raise HTTPException(status_code=400, detail="邮箱格式不正确")

        # 先做 Redis 侧的廉价检查 —— 别让用户解了 captcha 才发现冷却中或邮箱已占。
        # captcha 校验放在最后，且仅在所有 Redis 检查通过后执行；daily 计数也在 captcha 通过后才加，
        # 这样匿名脚本无法仅靠重复打 API 就把某个邮箱的日上限刷爆来锁人。
        r = _redis()
        if code_store.email_taken(r, email):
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
    async def verify_email_code(payload: dict):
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
    async def register(payload: dict):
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
        if r.exists(f"user:{user_id}"):
            raise HTTPException(status_code=400, detail="该用户ID 已被占用")
        if code_store.email_taken(r, email_in):
            raise HTTPException(status_code=400, detail="该邮箱已被注册")

        bound_email = code_store.consume_token(r, token)
        if not bound_email or bound_email != email_in:
            raise HTTPException(status_code=400, detail="邮箱未通过验证或验证已过期")

        user_data = {
            "id": user_id,
            "email": email_in,
            "created_at": datetime.datetime.utcnow().isoformat() + "Z",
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
        if r.exists(f"user:{user_id}"):
            raise HTTPException(status_code=400, detail="该用户ID 已被占用")
        if code_store.email_taken(r, email_in):
            raise HTTPException(status_code=400, detail="该邮箱已被注册")

        r.set(f"user:{user_id}", json.dumps(user_data).encode("utf-8"))
        code_store.set_email_index(r, email_in, user_id)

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
    async def bind_email(payload: dict, user_id: str = Depends(get_current_user_id)):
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
        raw = r.get(key)
        if not raw:
            raise HTTPException(status_code=404, detail="用户不存在")
        user = json.loads(raw)
        old_email = (user.get("email") or "").strip().lower()

        # 消费 token —— 一次性
        bound_email = code_store.consume_token(r, token)
        if not bound_email or bound_email != email_in:
            raise HTTPException(status_code=400, detail="邮箱未通过验证或验证已过期")

        # 抢 race：再核一次新邮箱是否被别人拿走（自己持有则继续）
        owner_raw = r.get(code_store.EMAIL_INDEX_PREFIX + email_in)
        if owner_raw is not None:
            owner = owner_raw.decode("utf-8") if isinstance(owner_raw, bytes) else owner_raw
            if owner != user_id:
                raise HTTPException(status_code=400, detail="该邮箱已被注册")

        # 落库 + 切索引
        user["email"] = email_in
        r.set(key, json.dumps(user).encode("utf-8"))
        if old_email and old_email != email_in:
            r.delete(code_store.EMAIL_INDEX_PREFIX + old_email)
        code_store.set_email_index(r, email_in, user_id)

        return {
            "ok": True,
            "email": email_in,
            "previous_email": old_email or None,
        }
