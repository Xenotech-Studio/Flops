"""验证码 / verify_token / 邮箱·手机号索引 / 限速的 Redis 操作集合。

**通道化（channel）**：同一套逻辑服务 email 与 phone 两条发码通道，靠 `ch` 参数区分。
`ch` 默认 "email"，且 email 通道产出的键与通道化之前**逐字节相同**，所以老数据零迁移、
老调用点（routes.py 的邮箱端点）一行不用改。

键结构：
    auth:email_code:{email}          / auth:phone_code:{+86...}      验证码 + attempts
    auth:verify_token:{token}        / auth:verify_token_phone:{token}   一次性换绑 token
    email_index:{email}              / phone_index:{+86...}          → user_id 反查
    auth:email_cool:{email}                                          重发冷却（仅邮箱）
    auth:email_day:{YYYYMMDD}:{email}                                日发送量（仅邮箱）

⚠️ 频控只剩邮箱通道。短信通道**不做任何本地频率检测**（无 cooldown、无日限、无发送锁），
频率一律由下游发送通道的硬限流兜底；被限时下游返回 LimitExceeded.PhoneNumber* 业务码，
再由 notifier.sms_error_hint 翻成我们自己口径的中文。历史上短信侧存在过
auth:phone_cool / auth:phone_day / auth:sms_user_day / auth:phone_sending 四类键，
已随本次改动废弃 —— 线上残留的会自然过期（都带 TTL），无需清理脚本。

⚠️ token 前缀按通道隔离是**安全要求**而非洁癖：若两条通道共用命名空间，短信验证换来的
token 会落进 bind_email 能消费的池子里（目前只靠 `bound != email_in` 的值比对偶然挡住）。
"""

from __future__ import annotations

import json
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# ── 通道标识 ────────────────────────────────────────────────────────────────
CHANNEL_EMAIL = "email"
CHANNEL_PHONE = "phone"

# ── 键前缀 ──────────────────────────────────────────────────────────────────
# 模板化后 ch="email" 的产出与历史键完全一致，下面的具体常量保留给既有调用点引用。
_CODE_PREFIX_TMPL = "auth:{ch}_code:"
_COOL_PREFIX_TMPL = "auth:{ch}_cool:"
_DAILY_PREFIX_TMPL = "auth:{ch}_day:"

CODE_PREFIX = "auth:email_code:"
TOKEN_PREFIX = "auth:verify_token:"
COOL_PREFIX = "auth:email_cool:"
DAILY_PREFIX = "auth:email_day:"
EMAIL_INDEX_PREFIX = "email_index:"
PHONE_INDEX_PREFIX = "phone_index:"

# ── 邮件通道参数（保持历史值不变）────────────────────────────────────────────
CODE_TTL = 300            # 验证码 5 分钟
TOKEN_TTL = 600           # 验证通过后给前端的一次性 token，10 分钟内须完成注册
RESEND_COOLDOWN = 60      # 同邮箱 60s 内不能再次请求
DAILY_SEND_LIMIT = 10     # 同邮箱每日发送上限
MAX_ATTEMPTS = 5          # 验证码错误尝试上限（超过即作废重发）

# ── 短信通道参数 ────────────────────────────────────────────────────────────
# 注意：短信通道**不做本地频控**（无 cooldown / 无日限 / 无发送锁），
# 频率一律由下游发送通道的硬限流兜底（按号码 30s≤1 条 / 1h≤5 条 / 1d≤10 条）。
# 所以这里只剩验证码与 token 的存活时间。
SMS_CODE_TTL = 300
SMS_TOKEN_TTL = 600

# 前端"获取验证码"按钮倒计时的**提示值**，服务端不据此拦截任何请求。
# 取 30 与下游"同号码 30s 内 1 条"对齐 —— 按钮解禁时重发确实能成功。
SMS_RESEND_HINT_SEC = 30

# 中国大陆手机号：1 开头、第二位 3-9、共 11 位
_PHONE_CN_RE = re.compile(r"^1[3-9]\d{9}$")
_PHONE_JUNK_RE = re.compile(r"[\s\-()（）]")


def gen_code() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


def gen_token() -> str:
    return secrets.token_urlsafe(24)


def normalize_phone(raw: Any) -> Optional[str]:
    """把用户各种写法收敛成 E.164（发送通道要求这个格式）。

    接受 '13800138000' / '+8613800138000' / '8613800138000' / '138 0013-8000'，
    统一产出 '+8613800138000'。非中国大陆号或格式不对返回 None（调用方负责报 400）。

    **规范化后的值是唯一真相**：索引键、user 记录、实际发送的号码三处必须一致，
    否则会出现「绑了查不到 / 查到发不出」的错位。
    """
    if not raw or not isinstance(raw, str):
        return None
    s = _PHONE_JUNK_RE.sub("", raw)
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("0086"):
        s = s[4:]
    elif len(s) == 13 and s.startswith("86"):
        s = s[2:]
    if _PHONE_CN_RE.match(s):
        return "+86" + s
    return None


def _norm(value: str, ch: str = CHANNEL_EMAIL) -> str:
    """目标标识符规范化。email → 小写去空白（历史行为不变）；phone → E.164。"""
    if ch == CHANNEL_PHONE:
        return normalize_phone(value) or ""
    return (value or "").strip().lower()


# ── 通道参数查表 ────────────────────────────────────────────────────────────

def code_ttl(ch: str = CHANNEL_EMAIL) -> int:
    return SMS_CODE_TTL if ch == CHANNEL_PHONE else CODE_TTL


def token_ttl(ch: str = CHANNEL_EMAIL) -> int:
    return SMS_TOKEN_TTL if ch == CHANNEL_PHONE else TOKEN_TTL


def index_prefix(ch: str = CHANNEL_EMAIL) -> str:
    return PHONE_INDEX_PREFIX if ch == CHANNEL_PHONE else EMAIL_INDEX_PREFIX


def _token_prefix(ch: str = CHANNEL_EMAIL) -> str:
    # email 保持历史前缀；其余通道各自独立命名空间，禁止跨通道消费
    return TOKEN_PREFIX if ch == CHANNEL_EMAIL else f"auth:verify_token_{ch}:"


# ── 验证码 ──────────────────────────────────────────────────────────────────

def store_code(r: "SyncRedisLike", target: str, code: str, ch: str = CHANNEL_EMAIL) -> None:
    key = _CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch)
    payload = {"code": code, "attempts": 0, "created_at": time.time()}
    r.setex(key, code_ttl(ch), json.dumps(payload))


def get_code(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> Optional[Dict[str, Any]]:
    raw = r.get(_CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        return json.loads(raw)
    except Exception:
        return None


def bump_attempts(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> Optional[Dict[str, Any]]:
    key = _CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch)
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


def consume_code(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> None:
    r.delete(_CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch))


# ── 频控（**仅邮箱通道**）──────────────────────────────────────────────────
# 短信通道已移除全部本地频控，改由下游发送通道的硬限流兜底；下面三个函数
# 现在只服务 send_email_code / recovery_request。函数本身仍是通道无关的，
# 将来若有别的通道需要自管频率，直接传 ch 即可。

def cooldown_active(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> bool:
    return bool(r.exists(_COOL_PREFIX_TMPL.format(ch=ch) + _norm(target, ch)))


def set_cooldown(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> None:
    r.setex(_COOL_PREFIX_TMPL.format(ch=ch) + _norm(target, ch), RESEND_COOLDOWN, "1")


def incr_daily(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> int:
    today = time.strftime("%Y%m%d")
    key = _DAILY_PREFIX_TMPL.format(ch=ch) + today + ":" + _norm(target, ch)
    n = r.incr(key)
    if n == 1:
        r.expire(key, 86400)
    return int(n)


# ── 一次性 verify_token ─────────────────────────────────────────────────────

def store_token(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> str:
    token = gen_token()
    r.setex(_token_prefix(ch) + token, token_ttl(ch), _norm(target, ch))
    return token


def consume_token(
    r: "SyncRedisLike", token: str, ch: str = CHANNEL_EMAIL, *, atomic: bool = False,
) -> Optional[str]:
    """读取并删除；返回该 token 绑定的目标（email 或 E.164 手机号），无效返回 None。

    只在 `ch` 对应的命名空间里查——跨通道的 token 在这里天然查不到。
    """
    key = _token_prefix(ch) + (token or "")
    if atomic:
        with r.pipeline() as pipe:
            pipe.get(key)
            pipe.delete(key)
            val, _ = pipe.execute()
    else:
        val = r.get(key)
        if val is not None:
            r.delete(key)
    if val is None:
        return None
    if isinstance(val, bytes):
        val = val.decode("utf-8")
    return val


# ── 反查索引 ────────────────────────────────────────────────────────────────

def get_owner(r: "SyncRedisLike", target: str, ch: str = CHANNEL_EMAIL) -> Optional[str]:
    """target → user_id；未被占用返回 None。"""
    normalized = _norm(target, ch)
    if not normalized:
        return None
    raw = r.get(index_prefix(ch) + normalized)
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def email_taken(r: "SyncRedisLike", email: str) -> bool:
    return bool(r.exists(EMAIL_INDEX_PREFIX + _norm(email)))


def set_email_index(r: "SyncRedisLike", email: str, user_id: str) -> None:
    r.set(EMAIL_INDEX_PREFIX + _norm(email), user_id)


def phone_taken(r: "SyncRedisLike", phone: str) -> bool:
    normalized = _norm(phone, CHANNEL_PHONE)
    return bool(normalized) and bool(r.exists(PHONE_INDEX_PREFIX + normalized))


def get_phone_owner(r: "SyncRedisLike", phone: str) -> Optional[str]:
    return get_owner(r, phone, CHANNEL_PHONE)


def set_phone_index(r: "SyncRedisLike", phone: str, user_id: str) -> None:
    normalized = _norm(phone, CHANNEL_PHONE)
    if not normalized:
        raise ValueError("set_phone_index: 手机号无法规范化")
    r.set(PHONE_INDEX_PREFIX + normalized, user_id)
