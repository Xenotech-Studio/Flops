"""验证码 / verify_token / 邮箱索引 / 限速的 Redis 操作集合。"""

import json
import secrets
import time

CODE_PREFIX = "auth:email_code:"
TOKEN_PREFIX = "auth:verify_token:"
COOL_PREFIX = "auth:email_cool:"
DAILY_PREFIX = "auth:email_day:"
EMAIL_INDEX_PREFIX = "email_index:"

CODE_TTL = 300            # 验证码 5 分钟
TOKEN_TTL = 600           # 验证通过后给前端的一次性 token，10 分钟内须完成注册
RESEND_COOLDOWN = 60      # 同邮箱 60s 内不能再次请求
DAILY_SEND_LIMIT = 10     # 同邮箱每日发送上限
MAX_ATTEMPTS = 5          # 验证码错误尝试上限（超过即作废重发）


def gen_code() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


def gen_token() -> str:
    return secrets.token_urlsafe(24)


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def store_code(r, email: str, code: str) -> None:
    key = CODE_PREFIX + _norm(email)
    payload = {"code": code, "attempts": 0, "created_at": time.time()}
    r.setex(key, CODE_TTL, json.dumps(payload))


def get_code(r, email: str):
    raw = r.get(CODE_PREFIX + _norm(email))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        return json.loads(raw)
    except Exception:
        return None


def bump_attempts(r, email: str):
    key = CODE_PREFIX + _norm(email)
    raw = r.get(key)
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    data = json.loads(raw)
    data["attempts"] = int(data.get("attempts", 0)) + 1
    ttl = r.ttl(key)
    if ttl and ttl > 0:
        r.setex(key, ttl, json.dumps(data))
    return data


def consume_code(r, email: str) -> None:
    r.delete(CODE_PREFIX + _norm(email))


def cooldown_active(r, email: str) -> bool:
    return bool(r.exists(COOL_PREFIX + _norm(email)))


def set_cooldown(r, email: str) -> None:
    r.setex(COOL_PREFIX + _norm(email), RESEND_COOLDOWN, "1")


def incr_daily(r, email: str) -> int:
    today = time.strftime("%Y%m%d")
    key = DAILY_PREFIX + today + ":" + _norm(email)
    n = r.incr(key)
    if n == 1:
        r.expire(key, 86400)
    return int(n)


def store_token(r, email: str) -> str:
    token = gen_token()
    r.setex(TOKEN_PREFIX + token, TOKEN_TTL, _norm(email))
    return token


def consume_token(r, token: str):
    key = TOKEN_PREFIX + (token or "")
    val = r.get(key)
    if val is None:
        return None
    r.delete(key)
    if isinstance(val, bytes):
        val = val.decode("utf-8")
    return val


def email_taken(r, email: str) -> bool:
    return bool(r.exists(EMAIL_INDEX_PREFIX + _norm(email)))


def set_email_index(r, email: str, user_id: str) -> None:
    r.set(EMAIL_INDEX_PREFIX + _norm(email), user_id)
