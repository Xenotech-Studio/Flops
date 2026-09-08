"""agent 终端写入的**按键编码**（``keys`` 通道 + 字面量护栏），以及 agent 自建终端的登记与
写入审核。

**keys 通道解决的是一个编码契约 bug。** ``local_terminal_send`` 的 ``data`` 是 JSON 字符串，
而工具文档一度教模型「控制字符直接用转义写 ``\\x03``」—— **JSON 根本没有 ``\\x`` 转义**。
于是模型要么吐出非法 JSON（整个调用被判 malformed），要么被上游宽松解析器"修"成字面
``03`` 敲进用户的 shell；模型自己防御性地改写成 ``\\\\u0003`` 则原样变成 6 个字面字符
（实测 ``bytes_written: 6``）。唯一能用的写法是单反斜杠的 ``\\u0003`` —— 传输链路本身是通的
（真 0x03 走完两次 JSON 往返照样打断 sleep），坏就坏在那句假指引。

对 LLM 最可靠的通道是**根本不需要转义**：``keys=["ctrl_c"]``。所以这里把具名按键映射成真控
制字符，在服务端拼进 ``data`` 再下发 —— 执行端零改动（它本来就正确接受带控制字符的字符串）。

顺带留一道字面量护栏：整条 data 全是 ``\\x03`` / ``\\u0003`` 这类转义样式的字面量时，直接
结构化报错并指路 ``keys``，而不是把这堆字符敲进用户的 shell。模型写错时立刻拿到可操作的反
馈，比文档管用。

---

**agent 自建终端的登记，与对它们写入时的敏感命令审核。**

**为什么要单独记一笔。** ``local_terminal_send`` 至今不走敏感命令审核，这是有前提的：它只
能往**用户亲手打开**的终端里写 —— 用户在场、那个 shell 就在他屏幕上、每一个字符他都实时
看得见。``local_terminal_open`` 把这个前提拿掉了：agent 可以自己造一条通道，而且在无头
（CLI）环境里根本没有人在看屏幕。若不补一道，等于凭空多出一条绕过 ``local_exec_command``
审核的任意命令执行路径。

于是这里的策略是**只对 agent 自建的终端补扫**（规则表与 local_exec_command 共用一张），
用户手开的终端维持现状不变 —— 不然 REPL 里每敲一行都弹确认卡，交互体验直接归零。

标记存 Redis：server 是无状态的，而执行端不该管审核策略（策略在云端、执行在端上）。key 里
必须带 ``device_id`` —— 同一个 term_id 在不同执行端上是**不同的终端**。

失败一律 fail-open（Redis 挂了 / 键过期 → 当作用户终端，不扫）。这不是在降低安全水位：
改动前这条路本来就一次都不扫，fail-open 的最坏情况等于回到改动前，绝不会更差。
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple, cast

from agent.tool_system.sensitive.review import _scan_sensitive_local_exec_command  # pyright: ignore[reportPrivateUsage]

logger = logging.getLogger(__name__)

#: 具名按键 → 真实字节序列。取值口径对齐 xterm.js 在**普通（非 application cursor）模式**下
#: 送出的序列 —— 那正是用户自己在 Cocoder 终端里按这些键时走的字节，两条路保持一致。
#: 光标/编辑键用 CSI 形式（``\x1b[A``），readline/zle 都认；application 模式下的 SS3 变体
#: （``\x1bOA``）这里不做，需要那种的场景直接用 data 传原始序列。
TERMINAL_KEYS: Dict[str, str] = {
    # 控制字符（单字节）
    "ctrl_c": "\x03",       # SIGINT：打断当前前台进程
    "ctrl_d": "\x04",       # EOF：退 REPL / 结束 stdin
    "ctrl_z": "\x1a",       # SIGTSTP：挂起到后台
    "esc": "\x1b",
    "tab": "\t",
    "enter": "\r",          # 终端里回车是 CR，不是 LF（行规程负责转成换行）
    "backspace": "\x7f",    # xterm 默认送 DEL(0x7f) 而不是 BS(0x08)
    # 光标 / 编辑键（CSI 序列）
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "delete": "\x1b[3~",
    "page_up": "\x1b[5~",
    "page_down": "\x1b[6~",
    # 功能键：F1~F4 是 SS3，F5 起是 CSI（xterm 的历史包袱，不是笔误）
    "f1": "\x1bOP",
    "f2": "\x1bOQ",
    "f3": "\x1bOR",
    "f4": "\x1bOS",
    "f5": "\x1b[15~",
    "f6": "\x1b[17~",
    "f7": "\x1b[18~",
    "f8": "\x1b[19~",
    "f9": "\x1b[20~",
    "f10": "\x1b[21~",
    "f11": "\x1b[23~",
    "f12": "\x1b[24~",
}

#: 「整条 data 全是转义样式的字面量」——模型把 ``\x03`` / ``\u0003`` 当普通文本发过来了。
#: 只认整体匹配：``printf '\x41'`` 这类含其它文本的合法命令不会被误伤。
_ESCAPE_LITERAL_ONLY_RE = re.compile(r"^(?:\\x[0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}|\\[nrt])+$")

#: 标记的存活时长。比执行端那边 agent 会话的 detached TTL（2h）长得多 —— 用户可能把这个
#: 终端接管过去用上几天，那期间它仍然是「agent 造出来的通道」，该扫还得扫。
AGENT_TERMINAL_TTL_SECONDS = 7 * 24 * 3600

_KEY_PREFIX = "agent_terminal:"
_CONV_INDEX_PREFIX = "agent_terminals:"


def agent_terminal_key(user_id: str, device_id: str, term_id: str) -> str:
    return f"{_KEY_PREFIX}{user_id}:{device_id}:{term_id}"


def agent_terminal_conv_index_key(user_id: str, conversation_id: str) -> str:
    """按对话的倒排索引：``agent_terminals:{uid}:{cid}`` → set of ``{device_id}:{term_id}``。

    存在的理由是**归属**：执行端的 session 表不知道自己属于哪个对话（``term_open`` / 工具调用
    都没往里存），布局桶里那份归属信息又会随「关闭工作区」被整桶 pop 掉。于是「这个对话现在
    还有哪些 agent 终端活着」在服务端本来无从回答 —— 补同步（打开工作区时把还活着的终端接回
    UI）就无从谈起。这条索引就是那份缺失的归属。
    """
    return f"{_CONV_INDEX_PREFIX}{user_id}:{conversation_id}"


def agent_terminal_member(device_id: str, term_id: str) -> str:
    """索引成员编码。device_id 不含冒号（与 root id / term key 同款约定），按首个冒号切回。"""
    return f"{device_id}:{term_id}"


def parse_agent_terminal_member(raw: Any) -> Optional[Tuple[str, str]]:
    s = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    i = s.find(":")
    if i <= 0 or i == len(s) - 1:
        return None
    return s[:i], s[i + 1:]


def _usable(redis_client: Any, user_id: str, device_id: str, term_id: str) -> bool:
    return bool(redis_client is not None and user_id and device_id and term_id)


def mark_agent_terminal(
    redis_client: Any,
    user_id: str,
    device_id: str,
    term_id: str,
    conversation_id: str = "",
) -> bool:
    """登记「这个终端是 agent 自己开的」+ 记它属于哪个对话。``local_terminal_open`` 成功后调用。

    两处写入：标记本身（写入审核要用）与按对话的索引（补同步要用）。索引 key 也带 TTL 并在
    每次新增时续期 —— 它是缓存性质的派生数据，过期了顶多少接回一个终端，不该永久堆在 Redis 里。
    """
    if not _usable(redis_client, user_id, device_id, term_id):
        return False
    cid = str(conversation_id or "").strip()
    payload = json.dumps(
        {"conversation_id": cid, "device_id": device_id, "opened_at": int(time.time())},
        ensure_ascii=False,
    )
    try:
        redis_client.set(agent_terminal_key(user_id, device_id, term_id), payload, ex=AGENT_TERMINAL_TTL_SECONDS)
    except Exception as e:  # noqa: BLE001 — 登记失败不该让开终端本身失败
        logger.warning("mark agent terminal failed dev=%s term=%s: %s", device_id, term_id, e)
        return False
    if cid:
        try:
            idx = agent_terminal_conv_index_key(user_id, cid)
            redis_client.sadd(idx, agent_terminal_member(device_id, term_id))
            redis_client.expire(idx, AGENT_TERMINAL_TTL_SECONDS)
        except Exception as e:  # noqa: BLE001 — 索引写失败只丢补同步能力，不影响开终端
            logger.warning("index agent terminal failed conv=%s term=%s: %s", cid, term_id, e)
    return True


def read_agent_terminal(redis_client: Any, user_id: str, device_id: str, term_id: str) -> Optional[Dict[str, Any]]:
    """读标记内容。不存在 → None；**旧格式（值为 "1"）→ 空 dict**。

    旧格式必须当「存在但归属未知」处理，不能当不存在：本次改动之前开的终端标记里没有
    conversation_id，若据此判成「不是 agent 终端」，那些终端的写入审核会当场失效。
    """
    if not _usable(redis_client, user_id, device_id, term_id):
        return None
    try:
        raw = redis_client.get(agent_terminal_key(user_id, device_id, term_id))
    except Exception as e:  # noqa: BLE001
        logger.warning("read agent terminal mark failed dev=%s term=%s: %s", device_id, term_id, e)
        return None
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001 — 旧格式 "1"
        return {}
    return cast(Dict[str, Any], obj) if isinstance(obj, dict) else {}


def forget_agent_terminal(
    redis_client: Any,
    user_id: str,
    device_id: str,
    term_id: str,
    conversation_id: str = "",
) -> None:
    """终端关掉后清标记 + 从对话索引里摘掉（不清也无妨，TTL 会过期；清掉只是不留垃圾）。

    conversation_id 缺省时先读标记里的 —— 关终端的那次工具调用不一定发生在开它的那个对话里
    （agent 可以在别处按 term_id 关），拿当下对话去摘会摘错索引。
    """
    if not _usable(redis_client, user_id, device_id, term_id):
        return
    cid = str(conversation_id or "").strip()
    if not cid:
        rec = read_agent_terminal(redis_client, user_id, device_id, term_id) or {}
        cid = str(rec.get("conversation_id") or "").strip()
    try:
        redis_client.delete(agent_terminal_key(user_id, device_id, term_id))
    except Exception:  # noqa: BLE001
        pass
    if cid:
        try:
            redis_client.srem(agent_terminal_conv_index_key(user_id, cid), agent_terminal_member(device_id, term_id))
        except Exception:  # noqa: BLE001
            pass


def is_agent_terminal(redis_client: Any, user_id: str, device_id: str, term_id: str) -> bool:
    """这个 term_id 是不是 agent 自建的。读不到一律 False（fail-open，见模块头）。"""
    return read_agent_terminal(redis_client, user_id, device_id, term_id) is not None


def list_conversation_agent_terminals(
    redis_client: Any, user_id: str, conversation_id: str
) -> List[Dict[str, str]]:
    """本对话登记过的 agent 终端（``[{device_id, term_id}, ...]``，按 device 稳定排序）。

    **只是登记过，不代表还活着** —— 是否存活得问执行端（``local_terminal_list``）。畸形成员
    直接跳过，不让一条脏数据毁掉整次查询。
    """
    if redis_client is None or not user_id or not str(conversation_id or "").strip():
        return []
    try:
        members = redis_client.smembers(agent_terminal_conv_index_key(user_id, conversation_id))
    except Exception as e:  # noqa: BLE001
        logger.warning("read agent terminal index failed conv=%s: %s", conversation_id, e)
        return []
    out: List[Dict[str, str]] = []
    for m in cast(List[Any], members or []):
        parsed = parse_agent_terminal_member(m)
        if parsed is None:
            continue
        out.append({"device_id": parsed[0], "term_id": parsed[1]})
    out.sort(key=lambda x: (x["device_id"], x["term_id"]))
    return out


def reconcile_agent_terminals(
    registered: List[Dict[str, str]],
    listings: Dict[str, Optional[Dict[str, Any]]],
) -> Dict[str, Any]:
    """「登记过的」× 「执行端此刻的会话列表」→ 活着的 / 状态未知的 / 已死的。

    纯函数（无 IO），HTTP 端点只负责取数据和落 prune —— 这里是**策略**，值得单独测：
    - ``listings[device]`` 为 None / 非 ok：该机器状态**不可判定**，它名下的成员一个都不判死
      （一次网络抖动就把用户的终端从索引里抹掉，是这条链路上最贵的错误）；
    - 执行端明说 ``origin == "user"``：不接回（term_id 被复用的极端情况），但也不判死 ——
      索引里那条确实该留着还是该摘，这时说不准，宁可留；
    - 老执行端不上报 origin：按索引认（索引本来就是归属的事实源）。
    """
    by_device: Dict[str, List[str]] = {}
    for item in registered or []:
        d, t = str(item.get("device_id") or ""), str(item.get("term_id") or "")
        if d and t:
            by_device.setdefault(d, []).append(t)

    terminals: List[Dict[str, Any]] = []
    offline_devices: List[str] = []
    dead: List[Dict[str, str]] = []
    for device_id in sorted(by_device):
        res = listings.get(device_id)
        if not isinstance(res, dict) or not res.get("ok"):
            offline_devices.append(device_id)
            continue
        live: Dict[str, Dict[str, Any]] = {}
        for t_any in cast(List[Any], res.get("terminals") or []):
            if not isinstance(t_any, dict):
                continue
            t = cast(Dict[str, Any], t_any)
            if not t.get("alive"):
                continue
            live[str(t.get("term_id") or "")] = t
        for term_id in by_device[device_id]:
            sess = live.get(term_id)
            if sess is None:
                dead.append({"device_id": device_id, "term_id": term_id})
                continue
            if str(sess.get("origin") or "") == "user":
                continue
            terminals.append(
                {
                    "device_id": device_id,
                    "term_id": term_id,
                    "cwd": sess.get("cwd") or "",
                    "buffered_bytes": sess.get("buffered_bytes") or 0,
                    "total_lines": sess.get("total_lines") or 0,
                    "attached": bool(sess.get("attached")),
                    "alive": True,
                }
            )
    return {"terminals": terminals, "offline_devices": offline_devices, "dead": dead}


def prune_conversation_agent_terminals(
    redis_client: Any, user_id: str, conversation_id: str, members: List[Dict[str, str]]
) -> int:
    """把「已确认死了」的成员从索引里摘掉，返回摘掉的个数。

    调用方只在**真的从执行端拿到了会话列表**时才把成员判死 —— 执行端离线时一个都不能摘，
    否则一次网络抖动就把用户的终端从索引里永久抹掉。
    """
    if redis_client is None or not members:
        return 0
    try:
        return int(
            redis_client.srem(
                agent_terminal_conv_index_key(user_id, conversation_id),
                *[agent_terminal_member(m["device_id"], m["term_id"]) for m in members],
            )
            or 0
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("prune agent terminal index failed conv=%s: %s", conversation_id, e)
        return 0


def _normalized_keys(keys: Any) -> List[str]:
    """把 ``keys`` 参数归一成小写名字列表。模型偶尔会传字符串而不是数组，一并认了。"""
    if keys is None:
        return []
    keys_seq: List[Any]
    if isinstance(keys, str):
        keys_seq = [keys]
    elif isinstance(keys, (list, tuple)):
        keys_seq = list(cast(List[Any], keys))
    else:
        return []
    return [str(k).strip().lower() for k in keys_seq if str(k).strip()]


def unknown_terminal_keys(keys: Any) -> List[str]:
    """``keys`` 里不认识的名字（按原顺序）。静默忽略等于静默漏按，宁可报错让模型改。"""
    return [k for k in _normalized_keys(keys) if k not in TERMINAL_KEYS]


def combine_terminal_send_args(data: Any, keys: Any = None) -> str:
    """``data`` + ``keys`` → 真正要写进 PTY 的那一串。不认识的按键在这里被跳过
    （调用方应先用 :func:`unknown_terminal_keys` 拦下来报错）。

    **拼接顺序是 data 在前、keys 在后**，理由是按键的两类真实用法都指向这个方向：
    - 「按一下就完事」（``keys=["ctrl_c"]`` 打断、``keys=["up"]`` 翻历史）根本不带 data，顺序无关；
    - 「输入文本再按一下」（``data="git status"`` + ``keys=["enter"]`` 提交、
      ``data="cd /usr/lo"`` + ``keys=["tab"]`` 补全）只有 data 在前才成立。

    反过来的「先打断再输入」**刻意不支持一次调用完成**：那种场景该分两次发，中间读一眼确认
    打断真的落地了。盲拼成一串更危险 —— 万一 Ctrl+C 没打断（前台程序自己吃掉了 SIGINT），
    紧随其后的命令文本就直接喂给了那个还在跑的程序。
    """
    text = str(data or "")
    return text + "".join(TERMINAL_KEYS[k] for k in _normalized_keys(keys) if k in TERMINAL_KEYS)


# send 后终端仍停在「续行/等待输入」提示符（命令没提交）的特征行：
# PowerShell PSReadLine 的续行是 ``>> ``、Python REPL 的是 ``>>> ``——语义都是「这一行还没提交」。
# 只认行首这种形状 + 紧跟空白或行尾，避免把普通输出里恰好含 ``>>`` 的行误判。
_CONTINUATION_PROMPT_RE = re.compile(r"^>>>?(?:\s|$)")


def terminal_continuation_hint(read_after: Any) -> Optional[str]:
    """``read_after.lines`` 的**最后一条非空行**若是续行/等待输入提示符，返回一句可操作的 hint，否则 None。

    典型成因：Windows 下 send 的 data 用了裸 ``\\n``（PowerShell 回车是 CR/``\\r``），命令没提交、
    卡在 PSReadLine 续行 ``>>``。失败安全：``read_after`` 结构不符 / 没有可判定的末行 → 返回 None（不加 hint）。
    """
    if not isinstance(read_after, dict):
        return None
    read_after_d = cast(Dict[str, Any], read_after)
    lines = read_after_d.get("lines")
    if not isinstance(lines, list):
        return None
    lines_list = cast(List[Any], lines)
    last = None
    for ln in reversed(lines_list):
        if isinstance(ln, str) and ln.strip():
            last = ln.strip()
            break
    if last is None or not _CONTINUATION_PROMPT_RE.match(last):
        return None
    return (
        "命令似乎未提交：终端停在续行/等待输入提示符（如 PowerShell PSReadLine 的 >> ）。"
        "Windows 下回车是 CR、不是 \\n —— 改用 keys=[\"enter\"] 提交（或先按 keys=[\"esc\"] 清掉这行残留），"
        "或把执行端升级到 core>=0.2.27（届时 data 结尾的 \\n 会自动归一为回车）。"
    )


def is_escape_literal_only(data: Any) -> bool:
    """整条 data 是不是「只有转义样式的字面量」（模型把 ``\\x03`` 当普通文本发了）。

    只认整体匹配，不做子串扫描：``printf '\\x41'`` / ``sed 's/\\r//'`` 这类**合法**命令里也有
    这种片段，误伤它们等于把一个编码提示变成随机拒绝服务。
    """
    s = str(data or "").strip()
    return bool(s) and bool(_ESCAPE_LITERAL_ONLY_RE.match(s))


def escape_literal_refusal(data: str) -> Dict[str, Any]:
    """字面量护栏的结构化拒绝 —— 不写入，并直接告诉模型该改用什么。

    这条错误的价值在于**闭环**：模型写错编码时当场知道怎么改，而不是在用户的 shell 里
    留下一行 ``03`` 然后困惑为什么没打断。
    """
    return {
        "ok": False,
        "success": False,
        "term_id": "",
        "error": (
            f"data 看起来是转义序列的**字面文本**而不是控制字符本身（收到 {data!r}）："
            "JSON 没有 \\x 转义，写 \\x03 要么是非法 JSON、要么被上游修成字面 '03' 敲进用户的 shell。"
        ),
        "blocked_reason": "escape_literal_not_control_char",
        "policy_hint": (
            "改用 keys 参数（推荐，完全不需要转义）：打断进程 keys=[\"ctrl_c\"]，"
            "EOF keys=[\"ctrl_d\"]，Esc keys=[\"esc\"]，Tab 补全 keys=[\"tab\"]，回车 keys=[\"enter\"]。"
            "确实要在 data 里写控制字符时，只能用 JSON 标准转义（如 \\u0003），不能用 \\x03。"
        ),
        "supported_keys": sorted(TERMINAL_KEYS),
    }


def scan_terminal_input(data: str) -> List[Dict[str, str]]:
    """按 local_exec_command 那张规则表扫将要敲进终端的文本。

    直接扫原文：控制字符（``\\x03`` 等）都不是单词字符，不会破坏规则里的 ``\\b`` 边界。
    """
    return _scan_sensitive_local_exec_command(str(data or ""))


def build_terminal_send_review(data: str, matched_rules: List[Dict[str, str]]) -> Dict[str, Any]:
    """构造与 local_exec_command 同形的「要人工确认」结果。

    形态必须一致：runner 的安全链路认的是 ``requires_double_check`` + ``matched_rules``，
    确认卡展示的是 ``command`` / ``cwd``（见 tools.sensitive_decision.extract_command_and_cwd）。
    ``cwd`` 给空串 —— 终端起来之后 cd 到哪儿了服务端并不知道（要跟踪得解析提示符，不可靠），
    与其编一个可能是错的目录，不如不给。
    """
    high = any(str(x.get("risk")) == "high" for x in matched_rules)
    return {
        "ok": False,
        "requires_double_check": True,
        "decision": "need_confirm_after_warning",
        "reason": (
            "Server policy requires safety review before typing this into an agent-opened terminal."
        ),
        "advice": (
            "High-risk keystrokes detected in a terminal this agent opened itself. "
            "Verify target scope before approving."
            if high
            else "Potentially destructive keystrokes detected in a terminal this agent opened itself."
        ),
        "command": str(data or ""),
        "cwd": "",
        "matched_rules": matched_rules,
    }


__all__ = [
    "AGENT_TERMINAL_TTL_SECONDS",
    "TERMINAL_KEYS",
    "agent_terminal_conv_index_key",
    "agent_terminal_key",
    "agent_terminal_member",
    "build_terminal_send_review",
    "combine_terminal_send_args",
    "escape_literal_refusal",
    "forget_agent_terminal",
    "is_agent_terminal",
    "is_escape_literal_only",
    "list_conversation_agent_terminals",
    "mark_agent_terminal",
    "parse_agent_terminal_member",
    "terminal_continuation_hint",
    "prune_conversation_agent_terminals",
    "reconcile_agent_terminals",
    "read_agent_terminal",
    "scan_terminal_input",
    "unknown_terminal_keys",
]
