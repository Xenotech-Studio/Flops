"""验证码 / verify_token / 邮箱·手机号索引 / 限速的 Redis 操作集合。

**通道化（channel）**：同一套逻辑服务 email 与 phone 两条发码通道，靠 `ch` 参数区分。
`ch` 默认 "email"，且 email 通道产出的键与通道化之前**逐字节相同**，所以老数据零迁移、
老调用点（routes.py 的邮箱端点）一行不用改。

键结构：
    auth:email_code:{email}          / auth:phone_code:{+86...}      验证码 + attempts
    auth:email_cool:{email}          / auth:phone_cool:{+86...}      重发冷却
    auth:email_day:{YYYYMMDD}:{tgt}  / auth:phone_day:{YYYYMMDD}:{tgt}  同目标日发送量
    auth:verify_token:{token}        / auth:verify_token_phone:{token}   一次性换绑 token
    email_index:{email}              / phone_index:{+86...}          → user_id 反查
    auth:sms_user_day:{YYYYMMDD}:{user_id}                           同账号日发送量（仅短信）

⚠️ token 前缀按通道隔离是**安全要求**而非洁癖：若两条通道共用命名空间，短信验证换来的
token 会落进 bind_email 能消费的池子里（目前只靠 `bound != email_in` 的值比对偶然挡住）。
"""

from __future__ import annotations

import json
import re
import secrets
import time

# ── 通道标识 ────────────────────────────────────────────────────────────────
CHANNEL_EMAIL = "email"
CHANNEL_PHONE = "phone"

# ── 键前缀 ──────────────────────────────────────────────────────────────────
# 模板化后 ch="email" 的产出与历史键完全一致，下面的具体常量保留给既有调用点引用。
_CODE_PREFIX_TMPL = "auth:{ch}_code:"
_COOL_PREFIX_TMPL = "auth:{ch}_cool:"
_DAILY_PREFIX_TMPL = "auth:{ch}_day:"
_SEND_LOCK_TMPL = "auth:{ch}_sending:"

CODE_PREFIX = "auth:email_code:"
TOKEN_PREFIX = "auth:verify_token:"
COOL_PREFIX = "auth:email_cool:"
DAILY_PREFIX = "auth:email_day:"
EMAIL_INDEX_PREFIX = "email_index:"
PHONE_INDEX_PREFIX = "phone_index:"
SMS_USER_DAILY_PREFIX = "auth:sms_user_day:"

# ── 邮件通道参数（保持历史值不变）────────────────────────────────────────────
CODE_TTL = 300            # 验证码 5 分钟
TOKEN_TTL = 600           # 验证通过后给前端的一次性 token，10 分钟内须完成注册
RESEND_COOLDOWN = 60      # 同邮箱 60s 内不能再次请求
DAILY_SEND_LIMIT = 10     # 同邮箱每日发送上限
MAX_ATTEMPTS = 5          # 验证码错误尝试上限（超过即作废重发）

# ── 短信通道参数（每条真金白银，收得比邮件紧）───────────────────────────────
# 冷却必须 ≥ 腾讯云侧默认的「同号码同内容 30s 内 1 条」，否则白白吃 API 报错。
# 日限压在腾讯云侧「同号码 10 条/自然日」硬顶之下，留 buffer 给重试。
SMS_CODE_TTL = 300
SMS_TOKEN_TTL = 600
SMS_RESEND_COOLDOWN = 60
SMS_DAILY_SEND_LIMIT = 5      # 同手机号每日上限
SMS_USER_DAILY_LIMIT = 10     # 同账号每日上限（挡"换着号码刷"的烧钱路径）

# 「正在发送」互斥锁的 TTL。取值只需覆盖一次 provider 调用的最坏耗时
# （SDK reqTimeout=10s），留足余量即可；它不是频控，频控是 cooldown。
SEND_LOCK_TTL = 30

# 中国大陆手机号：1 开头、第二位 3-9、共 11 位
_PHONE_CN_RE = re.compile(r"^1[3-9]\d{9}$")
_PHONE_JUNK_RE = re.compile(r"[\s\-()（）]")


def gen_code() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


def gen_token() -> str:
    return secrets.token_urlsafe(24)


def normalize_phone(raw: str) -> str | None:
    """把用户各种写法收敛成 E.164（腾讯云 SendSms 的 PhoneNumberSet 要求这个格式）。

    接受 '13800138000' / '+8613800138000' / '8613800138000' / '138 0013-8000'，
    统一产出 '+8613800138000'。非中国大陆号或格式不对返回 None（调用方负责报 400）。

    **规范化后的值是唯一真相**：索引键、user 记录、发送给腾讯云的号码三处必须一致，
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


def resend_cooldown(ch: str = CHANNEL_EMAIL) -> int:
    return SMS_RESEND_COOLDOWN if ch == CHANNEL_PHONE else RESEND_COOLDOWN


def daily_limit(ch: str = CHANNEL_EMAIL) -> int:
    return SMS_DAILY_SEND_LIMIT if ch == CHANNEL_PHONE else DAILY_SEND_LIMIT


def index_prefix(ch: str = CHANNEL_EMAIL) -> str:
    return PHONE_INDEX_PREFIX if ch == CHANNEL_PHONE else EMAIL_INDEX_PREFIX


def _token_prefix(ch: str = CHANNEL_EMAIL) -> str:
    # email 保持历史前缀；其余通道各自独立命名空间，禁止跨通道消费
    return TOKEN_PREFIX if ch == CHANNEL_EMAIL else f"auth:verify_token_{ch}:"


# ── 验证码 ──────────────────────────────────────────────────────────────────

def store_code(r, target: str, code: str, ch: str = CHANNEL_EMAIL) -> None:
    key = _CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch)
    payload = {"code": code, "attempts": 0, "created_at": time.time()}
    r.setex(key, code_ttl(ch), json.dumps(payload))


def get_code(r, target: str, ch: str = CHANNEL_EMAIL):
    raw = r.get(_CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        return json.loads(raw)
    except Exception:
        return None


def bump_attempts(r, target: str, ch: str = CHANNEL_EMAIL):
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


def consume_code(r, target: str, ch: str = CHANNEL_EMAIL) -> None:
    r.delete(_CODE_PREFIX_TMPL.format(ch=ch) + _norm(target, ch))


# ── 频控 ────────────────────────────────────────────────────────────────────

def cooldown_active(r, target: str, ch: str = CHANNEL_EMAIL) -> bool:
    return bool(r.exists(_COOL_PREFIX_TMPL.format(ch=ch) + _norm(target, ch)))


def set_cooldown(r, target: str, ch: str = CHANNEL_EMAIL) -> None:
    r.setex(_COOL_PREFIX_TMPL.format(ch=ch) + _norm(target, ch), resend_cooldown(ch), "1")


def acquire_send_lock(r, target: str, ch: str = CHANNEL_EMAIL, ttl_sec: int = SEND_LOCK_TTL) -> bool:
    """发送期间的短暂互斥锁（SET NX EX）。拿到返回 True，已被占用返回 False。

    为什么不直接用 cooldown 兼任：cooldown 只在**发送成功后**才设（失败不留状态，
    用户可立即重试），而并发重复下单的窗口恰恰在「正在发送」这几秒里。两者职责不同：
      - send_lock：秒级，防双击 / 并发，成功失败都释放
      - cooldown ：60s，防频繁重发，只有成功才设
    锁自带 TTL，进程崩在中间也会自动过期，不会把号码锁死。
    """
    key = _SEND_LOCK_TMPL.format(ch=ch) + _norm(target, ch)
    return bool(r.set(key, "1", nx=True, ex=ttl_sec))


def release_send_lock(r, target: str, ch: str = CHANNEL_EMAIL) -> None:
    r.delete(_SEND_LOCK_TMPL.format(ch=ch) + _norm(target, ch))


def incr_daily(r, target: str, ch: str = CHANNEL_EMAIL) -> int:
    today = time.strftime("%Y%m%d")
    key = _DAILY_PREFIX_TMPL.format(ch=ch) + today + ":" + _norm(target, ch)
    n = r.incr(key)
    if n == 1:
        r.expire(key, 86400)
    return int(n)


def get_daily(r, target: str, ch: str = CHANNEL_EMAIL) -> int:
    """只读日发送量。配额检查与计数分离：**检查在发送前，计数在发送成功后**，
    这样失败的请求不会烧掉用户的额度（原先 incr-then-check 会）。"""
    today = time.strftime("%Y%m%d")
    raw = r.get(_DAILY_PREFIX_TMPL.format(ch=ch) + today + ":" + _norm(target, ch))
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def incr_sms_user_daily(r, user_id: str) -> int:
    """同账号短信日发送量。挡住「一个账号换着手机号刷」——per-号码 日限拦不住这条路径。"""
    today = time.strftime("%Y%m%d")
    key = SMS_USER_DAILY_PREFIX + today + ":" + (user_id or "")
    n = r.incr(key)
    if n == 1:
        r.expire(key, 86400)
    return int(n)


def get_sms_user_daily(r, user_id: str) -> int:
    """只读同账号日发送量（配合 incr_sms_user_daily，检查/计数分离）。"""
    today = time.strftime("%Y%m%d")
    raw = r.get(SMS_USER_DAILY_PREFIX + today + ":" + (user_id or ""))
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


# ── 一次性 verify_token ─────────────────────────────────────────────────────

def store_token(r, target: str, ch: str = CHANNEL_EMAIL) -> str:
    token = gen_token()
    r.setex(_token_prefix(ch) + token, token_ttl(ch), _norm(target, ch))
    return token


def consume_token(r, token: str, ch: str = CHANNEL_EMAIL):
    """读取并删除；返回该 token 绑定的目标（email 或 E.164 手机号），无效返回 None。

    只在 `ch` 对应的命名空间里查——跨通道的 token 在这里天然查不到。
    """
    key = _token_prefix(ch) + (token or "")
    val = r.get(key)
    if val is None:
        return None
    r.delete(key)
    if isinstance(val, bytes):
        val = val.decode("utf-8")
    return val


# ── 反查索引 ────────────────────────────────────────────────────────────────

def get_owner(r, target: str, ch: str = CHANNEL_EMAIL):
    """target → user_id；未被占用返回 None。"""
    normalized = _norm(target, ch)
    if not normalized:
        return None
    raw = r.get(index_prefix(ch) + normalized)
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def email_taken(r, email: str) -> bool:
    return bool(r.exists(EMAIL_INDEX_PREFIX + _norm(email)))


def set_email_index(r, email: str, user_id: str) -> None:
    r.set(EMAIL_INDEX_PREFIX + _norm(email), user_id)


def phone_taken(r, phone: str) -> bool:
    normalized = _norm(phone, CHANNEL_PHONE)
    return bool(normalized) and bool(r.exists(PHONE_INDEX_PREFIX + normalized))


def get_phone_owner(r, phone: str):
    return get_owner(r, phone, CHANNEL_PHONE)


def set_phone_index(r, phone: str, user_id: str) -> None:
    normalized = _norm(phone, CHANNEL_PHONE)
    if not normalized:
        raise ValueError("set_phone_index: 手机号无法规范化")
    r.set(PHONE_INDEX_PREFIX + normalized, user_id)
