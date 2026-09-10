"""对话历史的读时投影裁剪 + 压缩（概括）机制。

与 :meth:`Runner.project_messages` 的关系：这里是该覆写点**该用什么机制**的框架默认
答案。两件事分开理解、分开实现：

- **读时投影**（:class:`ProjectionConfig` 的方法 + :func:`expand_canonical_to_llm_messages` /
  :func:`build_llm_messages_with_context_projection`）：纯函数、无 LLM 调用、无副作用，
  每次发请求前现算一遍，把 canonical 历史折成"这次要发出去的 wire"——tool 结果按新旧分级
  裁剪、user 文本/tool_call 参数软裁、图片只留最近几张、若有生效的压缩摘要则摘要+尾部逐条展开。
- **真的对历史做总结**（:class:`CompactionPolicy` 的 :meth:`~CompactionPolicy.plan` /
  质量门 / :func:`default_summarize`）：调 LLM、产生新的 :class:`~flops_agent.seams.
  compaction_store.CompactionRecord`、会持久化（经 :class:`~flops_agent.seams.
  compaction_store.CompactionStore`），不是每次请求都做，按阈值触发。

两者共享同一套字符/token 计量与分级原语（:class:`ProjectionConfig`）——压缩判定"现在
摘要注入+尾部合计多大"与读时投影"尾部实际要裁多少"必须用同一张尺子，否则判定说该压缩、
实际构造出来的 wire 却没那么大（或反之），会来回抖动甚至死锁。

产品可覆写 ``ProjectionConfig`` / ``CompactionPolicy`` 的构造参数（甚至整个替换算法），
但多数场景下框架默认值已经是生产验证过的实践——构造时只需把自己的阈值数字（配置项）填进去。

产品仍需自己提供的东西（这些天然是产品基建，不是机制）：
- 模型上下文窗口的解析（多级优先：运维参数表 → 资源节点上报 → 人工权威表 → provider 上报 →
  默认兜底）——本模块的函数只接受一个已解析好的 ``window_usable: int``（0 = 不可用）。
- 实际发起总结调用的 LLM 路由（多 provider / BYOK / 代理 env）——见 :func:`default_summarize`
  的 ``complete`` 回调参数；框架只管"拼 prompt、解析结果、质量门"，怎么真正调模型产品自己定。
- 压缩记录的持久化——见 :class:`~flops_agent.seams.compaction_store.CompactionStore`。
- tool 内容的产品专属清洗（如剥掉某种只给前端渲染用的 widget 代码）——经
  ``ProjectionConfig.sanitize_tool_content`` / ``sanitize_tool_text`` 钩子注入，默认恒等。
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, cast

from flops_agent.seams.compaction_store import CompactionRecord

logger = logging.getLogger(__name__)

FormatMetadata = Callable[[Dict[str, Any]], str]

# ---------------------------------------------------------------------------
# 内容解析原语（无需任何配置）
# ---------------------------------------------------------------------------


def is_image_block(b: Any) -> bool:
    if not isinstance(b, dict):
        return False
    b = cast(Dict[str, Any], b)
    return b.get("type") in ("image", "image_url") or "image_url" in b


def content_text_and_image_count(content: Any) -> Tuple[str, int]:
    """把 user/assistant 的 content 拆成 (拼接文本, 图片块数)。"""
    if content is None:
        return "", 0
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        imgs = 0
        for b in content:
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                if is_image_block(b):
                    imgs += 1
                else:
                    t = b.get("text")
                    if isinstance(t, str):
                        parts.append(t)
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts), imgs
    return str(content), 0


def text_from_content(content: Any, max_chars: int = 8000) -> str:
    """把 content（str 或 block list）拍扁成纯文本，供摘要 transcript 序列化用。"""
    if content is None:
        return ""
    if isinstance(content, str):
        s = content
    elif isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block = cast(Dict[str, Any], block)
            if block.get("type") == "text":
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
        s = "\n".join(parts)
    else:
        s = str(content)
    if len(s) > max_chars:
        return s[:max_chars] + f"\n...[truncated {len(s) - max_chars} chars]"
    return s


_MIDDLE_OMIT_MARKER = "\n...[middle omitted {n} chars · full content retained server-side]...\n"


def middle_omit_trim(s: str, max_chars: int) -> str:
    """通用"留头尾、中段省略"软裁——未超长原样返回；原文永远只在投影态裁，落库不变。"""
    if not s or max_chars <= 0 or len(s) <= max_chars:
        return s
    marker_room = len(_MIDDLE_OMIT_MARKER.format(n=len(s))) + 8
    budget = max_chars - marker_room
    if budget < 64:
        return s[:max_chars] + f"\n...[truncated {len(s) - max_chars} chars · full content retained server-side]"
    h = budget // 2
    t = budget - h
    omitted = len(s) - h - t
    return s[:h] + _MIDDLE_OMIT_MARKER.format(n=omitted) + s[len(s) - t:]


def adjust_tail_start_for_tool_protocol(messages: List[Dict[str, Any]], start_idx: int) -> int:
    """压缩/裁剪切分点落在"工具轮"中间时，尾部会从 role=tool 开始；OpenAI/Dashscope 等要求
    tool 必须紧跟在带 tool_calls 的 assistant 之后。检测到以 tool 开头则向前对齐到该轮
    assistant，否则丢弃首部孤立的 tool 块。"""
    n = len(messages)
    if start_idx <= 0 or start_idx >= n:
        return start_idx
    if messages[start_idx].get("role") != "tool":
        return start_idx
    j = start_idx - 1
    while j >= 0 and messages[j].get("role") == "tool":
        j -= 1
    if j >= 0 and messages[j].get("role") == "assistant" and messages[j].get("tool_calls"):
        return j
    k = start_idx
    while k < n and messages[k].get("role") == "tool":
        k += 1
    return k


# ---------------------------------------------------------------------------
# Token 计量：CJK 感知估算（中文 len/4 会低估近两倍，需单独按码段分流）
# ---------------------------------------------------------------------------

_CJK_RE = re.compile(
    r"[　-〿぀-ヿ㐀-䶿一-鿿"
    r"豈-﫿＀-￯가-힯]"
)


def _identity(x: Any) -> Any:
    return x


_TOOL_STUB_TEMPLATE = (
    "[old tool result elided · ~{n} chars · re-run the tool to retrieve the full output]"
)
_IMAGE_STUB_TEXT = (
    "[old image elided to save context · only the most recent images are kept inline]"
)
_METADATA_LINE_PREFIX = "Message metadata (not user speech): "


@dataclass
class ProjectionConfig:
    """读时投影 + 压缩判定共用的计量/裁剪原语，全部可配置，默认值=生产验证过的实践。

    一张尺子两处用：压缩判定"现在合计多大"与读时投影"尾部实际裁成什么样"必须同口径，
    否则两者各算各的，会出现"判定说该压缩、wire 却没那么大"的抖动或死锁——所有权重计算
    都应该走这个对象的方法，不要另起一套估算。
    """

    # token 估算（tokens ≈ ceil((CJK字符/cjk_ratio + 其余字符/latin_ratio) × 安全系数 × 全局校准)）
    cjk_chars_per_token: float = 1.7
    latin_chars_per_token: float = 4.0
    image_tokens: int = 1500
    safety_margin: float = 1.15
    global_calibration: float = 1.0

    # tool 结果标准档软裁（留头尾、中段省略）
    tool_soft_trim_enabled: bool = True
    tool_soft_trim_max_chars: int = 4000
    tool_soft_trim_head_chars: int = 1500
    tool_soft_trim_tail_chars: int = 1500
    #: 豁免集合里的工具结果不做软裁——典型"读文档再据原文定位编辑"的工具：中段被省略后
    #: 模型只能凭头尾脑补，给出的锚点文本会跟实际内容对不上。
    tool_soft_trim_exempt_names: FrozenSet[str] = frozenset()

    # tool 结果按新旧分级（读时投影专属；压缩判定里尾部 token 计重也要用同一张分级表）
    proj_recency_grading_enabled: bool = True
    proj_recent_tool_full_count: int = 3
    proj_recent_tool_full_max_chars: int = 16_000
    proj_tool_stub_after_count: int = 24
    proj_tool_stub_min_chars: int = 400
    #: 投影里保留为活图的最近图片张数；其余替换为文本占位。负值 = 不处理。
    proj_recent_image_keep: int = 2

    # user 文本 / tool_call 参数软裁
    user_msg_soft_trim_enabled: bool = True
    user_msg_soft_trim_max_chars: int = 600
    #: regime B：最新一条 user 消息无论剩余预算多紧也至少保留的字符数地板。
    user_latest_msg_min_chars: int = 4_000
    toolcall_args_soft_trim_enabled: bool = True
    toolcall_args_soft_trim_max_chars: int = 4_000

    #: tool content 的产品专属清洗钩子（如剥掉只给前端渲染用的 widget 代码）。必须在软裁剪
    #: 之前跑——一旦被裁成半截字符串就再也解析不出结构化形态来清洗了。默认恒等。
    sanitize_tool_content: Callable[[Any], Any] = _identity
    sanitize_tool_text: Callable[[str], str] = _identity

    # ── token 估算 ──────────────────────────────────────────────────────

    def estimate_tokens(self, text: str) -> int:
        if not text:
            return 0
        n = len(text)
        other = len(_CJK_RE.sub("", text))
        cjk = n - other
        raw = cjk / self.cjk_chars_per_token + other / self.latin_chars_per_token
        return int(math.ceil(raw * self.safety_margin * self.global_calibration))

    def weigh_text(self, s: str, unit: str) -> int:
        """unit='token' → estimate_tokens；否则字符数。"""
        if not s:
            return 0
        return self.estimate_tokens(s) if unit == "token" else len(s)

    def image_weight(self, img_count: int, unit: str) -> int:
        """图片块权重：token 口径按 flat 常数计；char 口径维持 0（不进字符预算）。"""
        if unit != "token" or img_count <= 0:
            return 0
        return img_count * self.image_tokens

    def approx_tokens_from_chars(self, chars: int) -> int:
        """**回退**口径：只拿得到字符数（无原文）时，把固定开销粗折成 token（纯 latin 折算，
        对 CJK-heavy 文本会低估）。只在没法对原文跑 :meth:`estimate_tokens` 时用。"""
        c = max(0, int(chars))
        if c == 0:
            return 0
        return int(math.ceil(c / self.latin_chars_per_token * self.safety_margin * self.global_calibration))

    # ── tool 内容：清洗 → 软裁 ──────────────────────────────────────────

    def tool_content_to_raw_str(self, content: Any) -> str:
        """把 tool 消息 content 规范成字符串（先清洗、不裁剪）。"""
        if content is None:
            return ""
        if isinstance(content, str):
            return self.sanitize_tool_text(content)
        try:
            return json.dumps(self.sanitize_tool_content(content), ensure_ascii=False)
        except (TypeError, ValueError):
            return str(content)

    def soft_trim_tool_text(
        self, s: str, *, tool_name: Optional[str] = None, max_chars_override: Optional[int] = None
    ) -> str:
        """超过预算时保留头、尾各一段，中间省略；豁免工具或未启用时原样返回。

        ``max_chars_override``：分级裁剪用——"最近 N 条"走更大预算，头/尾按预算自适应
        （而非固定 head/tail 配置），尽量多保留近端工具产物。
        """
        if tool_name and tool_name in self.tool_soft_trim_exempt_names:
            return s or ""
        if not self.tool_soft_trim_enabled or not s:
            return s
        if max_chars_override is not None and max_chars_override > 0:
            max_c = max_chars_override
            head_n = tail_n = max_c
        else:
            max_c = self.tool_soft_trim_max_chars
            head_n = self.tool_soft_trim_head_chars
            tail_n = self.tool_soft_trim_tail_chars
        if len(s) <= max_c:
            return s
        marker = "\n...[middle omitted {n} chars — re-run the tool for the full result]...\n"
        marker_room = len(marker.format(n=0)) + 32
        budget = max_c - marker_room
        if budget < 64:
            return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars — re-run the tool for full output]"
        h = min(head_n, budget // 2)
        t = min(tail_n, budget - h)
        if h + t == 0 or h + t >= len(s):
            return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars — re-run the tool for full output]"
        omitted = len(s) - h - t
        mid = marker.format(n=omitted)
        return s[:h] + mid + s[len(s) - t:]

    def tool_content_to_trimmed_str(self, content: Any, *, tool_name: Optional[str] = None) -> str:
        return self.soft_trim_tool_text(self.tool_content_to_raw_str(content), tool_name=tool_name)

    # ── tool 结果按新旧分级（读时投影 + 压缩判定共用同一张表）──────────────

    def compute_tool_tiers(self, messages: List[Dict[str, Any]]) -> Dict[int, str]:
        """从尾部往前数 tool 结果条数定档：full（近端，大预算）/ std（中段，标准预算）/
        stub（足够老，折成一行占位）。grading 关闭时返回空表（全部按 std 走）。"""
        if not self.proj_recency_grading_enabled:
            return {}
        full_n = self.proj_recent_tool_full_count
        stub_after = self.proj_tool_stub_after_count
        tiers: Dict[int, str] = {}
        seen = 0
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if not isinstance(m, dict) or m.get("role") != "tool":  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                continue
            if seen < full_n:
                tiers[i] = "full"
            elif stub_after > 0 and seen >= stub_after:
                tiers[i] = "stub"
            else:
                tiers[i] = "std"
            seen += 1
        return tiers

    def tool_text_for_tier(
        self, content: Any, tier: Optional[str], *, tool_name: Optional[str] = None
    ) -> str:
        """按档渲染 tool 结果文本。豁免工具永不 stub、永不裁。"""
        if tool_name and tool_name in self.tool_soft_trim_exempt_names:
            return self.tool_content_to_raw_str(content)
        if tier == "stub":
            raw = self.tool_content_to_raw_str(content)
            if len(raw) <= self.proj_tool_stub_min_chars:
                return self.tool_content_to_trimmed_str(content, tool_name=tool_name)
            return _TOOL_STUB_TEMPLATE.format(n=len(raw))
        if tier == "full":
            return self.soft_trim_tool_text(
                self.tool_content_to_raw_str(content),
                tool_name=tool_name,
                max_chars_override=self.proj_recent_tool_full_max_chars,
            )
        return self.tool_content_to_trimmed_str(content, tool_name=tool_name)

    # ── user 文本 / tool_call 参数软裁 ──────────────────────────────────

    def trim_user_content(self, content: Any, max_chars: int) -> Any:
        """str 直接裁；list 形态只裁 text 块、保留图片块（图片另有 apply_image_recency_policy）。"""
        if not self.user_msg_soft_trim_enabled or max_chars <= 0 or content is None:
            return content
        if isinstance(content, str):
            return middle_omit_trim(content, max_chars)
        if isinstance(content, list):
            content = cast(List[Any], content)
            out: List[Any] = []
            for b in content:
                if not isinstance(b, dict):
                    out.append(b)
                    continue
                b = cast(Dict[str, Any], b)
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    out.append({**b, "text": middle_omit_trim(b["text"], max_chars)})
                else:
                    out.append(b)
            return out
        return content

    def trim_tool_calls_args(self, tool_calls: Any, max_chars: int) -> Any:
        """对 assistant tool_calls 的 function.arguments 软裁；id/name/结构原样保留。"""
        if not self.toolcall_args_soft_trim_enabled or max_chars <= 0:
            return tool_calls
        if not isinstance(tool_calls, list):
            return tool_calls
        tool_calls = cast(List[Any], tool_calls)
        changed = False
        out: List[Any] = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                out.append(tc)
                continue
            tc = cast(Dict[str, Any], tc)
            fn = tc.get("function")
            if not isinstance(fn, dict):
                out.append(tc)
                continue
            fn = cast(Dict[str, Any], fn)
            args = fn.get("arguments")
            if isinstance(args, str) and len(args) > max_chars:
                new_fn = {**fn, "arguments": middle_omit_trim(args, max_chars)}
                out.append({**tc, "function": new_fn})
                changed = True
            else:
                out.append(tc)
        return out if changed else tool_calls

    # ── 图片读时策略 ─────────────────────────────────────────────────────

    def apply_image_recency_policy(
        self, llm_msgs: List[Dict[str, Any]], keep: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """只保留最近 keep 张图为活图，更早的 image 块替换成文本占位。keep<0 关闭。"""
        k = self.proj_recent_image_keep if keep is None else keep
        if k < 0:
            return llm_msgs
        positions: List[Tuple[int, int]] = []
        for mi, m in enumerate(llm_msgs):
            c = m.get("content")
            if isinstance(c, list):
                c = cast(List[Any], c)
                for bj, b in enumerate(c):
                    if is_image_block(b):
                        positions.append((mi, bj))
        if len(positions) <= k:
            return llm_msgs
        drop = set(positions[: len(positions) - k] if k > 0 else positions)
        out: List[Dict[str, Any]] = []
        for mi, m in enumerate(llm_msgs):
            c = m.get("content")
            if not isinstance(c, list):
                out.append(m)
                continue
            c = cast(List[Any], c)
            touched = False
            new_c: List[Any] = []
            for bj, b in enumerate(c):
                if (mi, bj) in drop:
                    new_c.append({"type": "text", "text": _IMAGE_STUB_TEXT})
                    touched = True
                else:
                    new_c.append(b)
            out.append({**m, "content": new_c} if touched else m)
        return out

    # ── 单条消息 / 区间权重（压缩判定与 builder 的共同尺子）────────────────

    def assistant_projection_char_weight(self, m: Dict[str, Any], *, unit: str = "char") -> int:
        """正文 + tool_calls 参数（软裁后）。"""
        text, imgs = content_text_and_image_count(m.get("content"))
        w = self.weigh_text(text, unit) + self.image_weight(imgs, unit)
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            return w
        tcs = cast(List[Any], tcs)
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tc = cast(Dict[str, Any], tc)
            fn_raw = tc.get("function")
            fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
            args = fn.get("arguments")
            arg_s = args if isinstance(args, str) else (json.dumps(args, ensure_ascii=False) if args is not None else "")
            if self.toolcall_args_soft_trim_enabled:
                arg_s = middle_omit_trim(arg_s, self.toolcall_args_soft_trim_max_chars)
            w += self.weigh_text(arg_s, unit)
        return w

    def projection_char_weight(
        self,
        msg: Dict[str, Any],
        format_metadata: FormatMetadata,
        *,
        tier: Optional[str] = None,
        unit: str = "char",
        user_max_chars: Optional[int] = None,
    ) -> int:
        """单条 canonical 消息在"进主模型"口径下的权重。user 含 metadata 前置 system 等价
        长度；assistant 含 tool_calls 参数；tool 用分级后文本。"""
        if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
            return 0
        role = msg.get("role") or ""
        if role == "user":
            content = msg.get("content")
            if self.user_msg_soft_trim_enabled:
                budget = user_max_chars if user_max_chars is not None else self.user_msg_soft_trim_max_chars
                content = self.trim_user_content(content, budget)
            text, imgs = content_text_and_image_count(content)
            w = self.weigh_text(text, unit) + self.image_weight(imgs, unit)
            meta = msg.get("metadata")
            if isinstance(meta, dict):
                meta = cast(Dict[str, Any], meta)
                ms = format_metadata(meta).strip()
                if ms:
                    w += self.weigh_text(_METADATA_LINE_PREFIX + ms, unit)
            return w
        if role == "assistant":
            return self.assistant_projection_char_weight(msg, unit=unit)
        if role == "tool":
            return self.weigh_text(self.tool_text_for_tier(msg.get("content"), tier), unit)
        text, imgs = content_text_and_image_count(msg.get("content"))
        return self.weigh_text(text, unit) + self.image_weight(imgs, unit)

    def suffix_l1_totals(
        self,
        messages: List[Dict[str, Any]],
        format_metadata: FormatMetadata,
        *,
        tool_tiers: Optional[Dict[int, str]] = None,
        unit: str = "char",
    ) -> List[int]:
        """suffix[i] = messages[i:] 的累计权重；suffix[len]=0。"""
        if tool_tiers is None:
            tool_tiers = self.compute_tool_tiers(messages)
        L = len(messages)
        suffix = [0] * (L + 1)
        for i in range(L - 1, -1, -1):
            m = messages[i]
            w = (
                self.projection_char_weight(m, format_metadata, tier=tool_tiers.get(i), unit=unit)
                if isinstance(m, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                else 0
            )
            suffix[i] = suffix[i + 1] + w
        return suffix

    def verbatim_slice_char_count(
        self,
        messages: List[Dict[str, Any]],
        start: int,
        end: int,
        format_metadata: FormatMetadata,
        *,
        tool_tiers: Optional[Dict[int, str]] = None,
        unit: str = "char",
    ) -> int:
        """messages[start:end) 在进主模型口径下的累计权重。"""
        if tool_tiers is None:
            tool_tiers = self.compute_tool_tiers(messages)
        total = 0
        for i in range(max(0, start), min(end, len(messages))):
            m = messages[i]
            if isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                total += self.projection_char_weight(m, format_metadata, tier=tool_tiers.get(i), unit=unit)
        return total

    def latest_user_regime_b_override(
        self,
        messages: List[Dict[str, Any]],
        tail_start: int,
        end: int,
        format_metadata: FormatMetadata,
        *,
        tool_tiers: Optional[Dict[int, str]] = None,
        inj_chars: int = 0,
        overhead_chars: int = 0,
        hard_max_chars: int = 0,
        safety_chars: int = 4_000,
    ) -> Optional[Tuple[int, int]]:
        """regime B：最新一条 user 消息默认保全，仅当它把尾部顶过 hard 才按剩余字符预算削
        中段。返回 (latest_user_idx, max_chars)；无 user / 未启用 → None。统一走 char 域，
        保证判定（token 计重）与 builder（char 软裁）取到同一裁剪点。

        ``hard_max_chars``：char 域的硬上限预算（产品传入，通常是 verbatim_hard_max_chars）。
        """
        if not self.user_msg_soft_trim_enabled:
            return None
        n = len(messages)
        lo = max(0, tail_start)
        hi = min(end, n)
        latest: Optional[int] = None
        for i in range(hi - 1, lo - 1, -1):
            m = messages[i]
            if isinstance(m, dict) and m.get("role") == "user":  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                latest = i
                break
        if latest is None:
            return None
        others_c = 0
        for i in range(lo, hi):
            if i == latest:
                continue
            m = messages[i]
            if isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                tier = tool_tiers.get(i) if tool_tiers else None
                others_c += self.projection_char_weight(m, format_metadata, tier=tier, unit="char")
        budget = hard_max_chars - max(0, int(inj_chars)) - max(0, int(overhead_chars)) - others_c - safety_chars
        return (latest, max(self.user_latest_msg_min_chars, budget))

    def tail_verbatim_constraints_met(
        self,
        messages: List[Dict[str, Any]],
        tail_start: int,
        format_metadata: FormatMetadata,
        *,
        min_tail_count: int,
        min_tail_messages: int,
        suffix: Optional[List[int]] = None,
        tool_tiers: Optional[Dict[int, str]] = None,
        unit: str = "char",
    ) -> bool:
        """tool 对齐后的尾起点是否满足 MIN_TAIL（量 + 条数）。会话不足时按"能保留的全文"放宽。"""
        L = len(messages)
        if tail_start < 0 or tail_start > L:
            return False
        if min_tail_count <= 0 and min_tail_messages <= 0:
            return True
        suf = suffix if suffix is not None else self.suffix_l1_totals(messages, format_metadata, tool_tiers=tool_tiers, unit=unit)
        tail_msgs = L - tail_start
        if min_tail_messages > 0:
            need_m = min(min_tail_messages, L)
            if tail_msgs < need_m:
                return False
        if min_tail_count > 0:
            whole = suf[0]
            need_c = min(min_tail_count, whole)
            if suf[tail_start] < need_c:
                return False
        return True

    # ── 读时投影：canonical → wire ───────────────────────────────────────

    def expand_canonical_to_llm_messages(
        self,
        messages: List[Dict[str, Any]],
        *,
        start_idx: int = 0,
        end_idx: Optional[int] = None,
        format_metadata: FormatMetadata,
        tool_tiers: Optional[Dict[int, str]] = None,
        grade: bool = True,
        user_trim_overrides: Optional[Dict[int, int]] = None,
    ) -> List[Dict[str, Any]]:
        """canonical messages[start_idx:end_idx) → 发给 LLM 的 wire 形态：user metadata 前置
        为一条 system；tool 结果按分级裁剪；user 文本 / tool_call 参数读时软裁；最后对整段
        应用图片读时策略。

        ``user_trim_overrides``：{msg_idx: max_chars} 覆盖某条 user 的软裁预算（regime B 用
        最新一条的剩余预算）；未命中的 user 走 regime A 默认。

        ``grade=False``：关闭分级、软裁与图片策略——用于"最大保真、不做投影压缩"的全量导出口径。
        """
        fmt = format_metadata
        if not grade:
            tool_tiers = {}
        elif tool_tiers is None:
            tool_tiers = self.compute_tool_tiers(messages)

        def _user_budget(i: int) -> Optional[int]:
            if not grade or not self.user_msg_soft_trim_enabled:
                return None
            if user_trim_overrides and i in user_trim_overrides:
                return user_trim_overrides[i]
            return self.user_msg_soft_trim_max_chars

        end = len(messages) if end_idx is None else min(end_idx, len(messages))
        # tool_call_id → tool name 索引：必须扫全 messages（本轮 tool 结果可能引用更早的
        # assistant tool_call），不能只扫窗口。
        tc_id_to_name: Dict[str, str] = {}
        for _m in messages:
            if not isinstance(_m, dict) or _m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                continue
            _tcs = _m.get("tool_calls")
            if not isinstance(_tcs, list):
                continue
            _tcs = cast(List[Any], _tcs)
            for _tc in _tcs:
                if not isinstance(_tc, dict):
                    continue
                _tc = cast(Dict[str, Any], _tc)
                _tcid = _tc.get("id")
                _fn_raw = _tc.get("function")
                _fn: Dict[str, Any] = cast(Dict[str, Any], _fn_raw) if isinstance(_fn_raw, dict) else {}
                _name = _fn.get("name")
                if isinstance(_tcid, str) and isinstance(_name, str):
                    tc_id_to_name[_tcid] = _name

        out: List[Dict[str, Any]] = []
        for idx in range(max(0, start_idx), end):
            msg = messages[idx]
            if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
                continue
            meta_val = msg.get("metadata")
            if msg.get("role") == "user" and isinstance(meta_val, dict):
                meta_val = cast(Dict[str, Any], meta_val)
                meta_str = fmt(meta_val)
                if meta_str:
                    out.append({"role": "system", "content": _METADATA_LINE_PREFIX + meta_str})
                ub = _user_budget(idx)
                uc = msg.get("content")
                out.append({"role": "user", "content": self.trim_user_content(uc, ub) if ub is not None else uc})
            else:
                role = msg.get("role")
                content: Any = msg.get("content")
                if role == "tool":
                    tcid = msg.get("tool_call_id")
                    tname = tc_id_to_name.get(tcid) if isinstance(tcid, str) else None
                    content = self.tool_text_for_tier(content, tool_tiers.get(idx), tool_name=tname)
                elif role == "user":
                    ub = _user_budget(idx)
                    if ub is not None:
                        content = self.trim_user_content(content, ub)
                out.append({"role": role, "content": content})
                llm_msg = out[-1]
                if "tool_calls" in msg:
                    llm_msg["tool_calls"] = (
                        self.trim_tool_calls_args(msg["tool_calls"], self.toolcall_args_soft_trim_max_chars)
                        if grade
                        else msg["tool_calls"]
                    )
                if "tool_call_id" in msg:
                    llm_msg["tool_call_id"] = msg["tool_call_id"]
        if not grade:
            return out
        return self.apply_image_recency_policy(out)


# ---------------------------------------------------------------------------
# 压缩摘要的重新注入（已压缩区里最近几条 tool 结果原样补回）
# ---------------------------------------------------------------------------

REINJECT_SYSTEM_TAG = (
    "Restored context — these tool-call outputs from earlier in this conversation are "
    "reproduced verbatim (after L1 soft-trim) for continuity. Their surrounding turns are "
    "compressed into the summary above; this block keeps the actual results addressable.\n\n"
)

SUMMARY_SYSTEM_TAG = (
    "Prior conversation (compressed checkpoint). "
    "The UI and database retain full verbatim messages; only this summary is injected for context economy.\n\n"
)


def gather_recent_tool_results_for_reinject(
    config: ProjectionConfig,
    messages: List[Dict[str, Any]],
    covers_exclusive_end: int,
    *,
    k: int,
    budget_chars: int,
) -> List[Tuple[int, str, str]]:
    """从"已压缩区"（messages[0:covers_exclusive_end)）反向扫，挑最近 k 条 role=tool 的
    工具结果，配以其 parent assistant 的 tool_call 名称/参数作 label，按原会话时序升序返回。
    摘要会把工具调用产物压成抽象 bullet，对话延续往往需要那些产物的实际内容。"""
    if k <= 0 or budget_chars <= 0 or covers_exclusive_end <= 0:
        return []
    upper = min(int(covers_exclusive_end), len(messages))
    tc_lookup: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    for i in range(upper):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        tcs = cast(List[Any], tcs)
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tc = cast(Dict[str, Any], tc)
            tcid = tc.get("id")
            if isinstance(tcid, str) and tcid:
                tc_lookup[tcid] = (i, tc)

    picked: List[Tuple[int, str, str]] = []
    used = 0
    for i in range(upper - 1, -1, -1):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "tool":  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
            continue
        text = config.tool_content_to_trimmed_str(m.get("content"))
        if len(text.strip()) < 200:
            continue
        tcid = m.get("tool_call_id")
        tc_info = tc_lookup.get(tcid) if isinstance(tcid, str) else None
        if tc_info is not None:
            _, tc = tc_info
            fn_raw = tc.get("function")
            fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
            name = fn.get("name") or "?"
            args_raw = fn.get("arguments") or ""
            if not isinstance(args_raw, str):
                try:
                    args_raw = json.dumps(args_raw, ensure_ascii=False)
                except (TypeError, ValueError):
                    args_raw = str(args_raw)
            if len(args_raw) > 240:
                args_raw = args_raw[:240] + "..."
            label = f"{name}({args_raw})"
        else:
            label = f"tool_call_id={tcid or '?'}"

        item_size = len(label) + len(text) + 64
        if used + item_size > budget_chars:
            break
        picked.append((i, label, text))
        used += item_size
        if len(picked) >= k:
            break

    picked.sort(key=lambda t: t[0])
    return picked


def format_reinject_system_content(items: List[Tuple[int, str, str]]) -> Optional[str]:
    if not items:
        return None
    parts: List[str] = [REINJECT_SYSTEM_TAG]
    for idx, label, text in items:
        parts.append(f"## [msg #{idx}] {label}")
        parts.append(text)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def build_llm_messages_with_context_projection(
    config: ProjectionConfig,
    messages: List[Dict[str, Any]],
    active: Optional[CompactionRecord],
    *,
    format_metadata: FormatMetadata,
    reinject_tool_results_count: int = 0,
    reinject_budget_chars: int = 0,
    hard_max_chars: int = 0,
) -> List[Dict[str, Any]]:
    """根据生效的压缩记录构造发给 LLM 的 messages：1 条 system（摘要）+ 可选 1 条 system
    （重新注入最近几条已压缩区的 tool 结果）+ 尾部逐条展开。无 active 或记录已失效时
    与全量展开等价。

    不做 repair——这是纯函数；"active 是否还在合法区间、要不要从归档重选"是
    :func:`repair_active` 的事，调用方应在此之前先跑一遍 repair 并把结果落库/更新 active。
    """
    tool_tiers = config.compute_tool_tiers(messages)

    def _regime_b_overrides(t_start: int, inj_chars: int) -> Optional[Dict[int, int]]:
        ov = config.latest_user_regime_b_override(
            messages, t_start, len(messages), format_metadata,
            tool_tiers=tool_tiers, inj_chars=inj_chars, overhead_chars=0,
            hard_max_chars=hard_max_chars,
        )
        return {ov[0]: ov[1]} if ov is not None else None

    if (
        active is None
        or not active.summary_text.strip()
        or active.covers_exclusive_end < 0
        or active.covers_exclusive_end > len(messages)
    ):
        return config.expand_canonical_to_llm_messages(
            messages, format_metadata=format_metadata, tool_tiers=tool_tiers,
            user_trim_overrides=_regime_b_overrides(0, 0),
        )

    summary_text = active.summary_text.strip()
    tail_start = adjust_tail_start_for_tool_protocol(messages, active.covers_exclusive_end)
    tail = config.expand_canonical_to_llm_messages(
        messages,
        start_idx=tail_start,
        format_metadata=format_metadata,
        tool_tiers=tool_tiers,
        user_trim_overrides=_regime_b_overrides(tail_start, len(SUMMARY_SYSTEM_TAG + summary_text)),
    )
    prefix_msgs: List[Dict[str, Any]] = [{"role": "system", "content": SUMMARY_SYSTEM_TAG + summary_text}]

    if reinject_tool_results_count > 0 and reinject_budget_chars > 0:
        picks = gather_recent_tool_results_for_reinject(
            config, messages, active.covers_exclusive_end,
            k=reinject_tool_results_count, budget_chars=reinject_budget_chars,
        )
        content = format_reinject_system_content(picks)
        if content:
            prefix_msgs.append({"role": "system", "content": content})

    return prefix_msgs + tail


# ---------------------------------------------------------------------------
# 摘要质量门：检测压缩模型是否犯了"切到别的语言 / 复读机 / 敷衍过短"三类退化
# ---------------------------------------------------------------------------


def cjk_char_ratio(s: str) -> float:
    """CJK 统一汉字 + 平假 + 片假占比，用于检测压缩模型是否擅自把语言切走。"""
    if not s:
        return 0.0
    total = len(s)
    cnt = 0
    for ch in s:
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF or 0x3040 <= cp <= 0x309F or 0x30A0 <= cp <= 0x30FF:
            cnt += 1
    return cnt / max(1, total)


def detect_repeated_lines(s: str, *, threshold: int = 3, min_line_len: int = 30) -> Optional[str]:
    """返回首条出现 ≥threshold 次的"非短"行（去除两端空白后），表征生成时陷入了复读机。
    无重复则返回 None。"""
    if not s:
        return None
    counts: Dict[str, int] = {}
    for line in s.split("\n"):
        l = line.strip()
        if len(l) < min_line_len:
            continue
        counts[l] = counts.get(l, 0) + 1
        if counts[l] >= threshold:
            return l
    return None


def quality_gate_check(
    summary_text: str, transcript: str, *, prev_text: str = "", enabled: bool = True
) -> Optional[str]:
    """返回 None 表示通过；否则返回失败原因字符串。检测：
    1) 长度地板：summary < max(800, 0.4 × prev_text 长度)
    2) 语言突变：transcript CJK 占比 > 30% 但 summary CJK 占比掉 25+ 点
    3) 复读机：≥3 次重复的长行
    """
    if not enabled:
        return None
    if not summary_text:
        return "empty_summary"

    floor = 800
    if prev_text:
        floor = max(floor, int(0.4 * len(prev_text)))
    if len(summary_text) < floor:
        return f"too_short(len={len(summary_text)}, floor={floor})"

    tr_cjk = cjk_char_ratio(transcript)
    sm_cjk = cjk_char_ratio(summary_text)
    if tr_cjk > 0.30 and sm_cjk + 0.25 < tr_cjk:
        return f"language_shift(transcript_cjk={tr_cjk:.2f}, summary_cjk={sm_cjk:.2f})"

    rep = detect_repeated_lines(summary_text)
    if rep is not None:
        rep_preview = rep[:80] + ("..." if len(rep) > 80 else "")
        return f"repetition_detected: {rep_preview!r}"

    return None


# ---------------------------------------------------------------------------
# 摘要 prompt + transcript 序列化 + 默认总结 agent
# ---------------------------------------------------------------------------

#: 单一 prompt：每次都从 messages[0..new_until) 的完整 transcript 重新生成，不喂上一代摘要
#: 做 merge —— 因此不会发生"上一代跳针/退化被 merge 进下一代"的代际衰减。
FROM_SCRATCH_SUMMARY_PROMPT = """You compress a conversation transcript so another assistant can continue working seamlessly from this checkpoint.

LANGUAGE: Write the summary in the SAME LANGUAGE as the bulk of the transcript. If the transcript is predominantly Chinese (Han characters), the summary MUST be in Chinese — do NOT switch to English bullet style. If mixed, follow the primary language; only use the other language inside verbatim quotes.

LENGTH: Aim for a substantial summary — typically 4000–10000 characters for a long transcript. Do not abbreviate aggressively; preserve specificity over brevity. The downstream assistant relies entirely on this summary for everything older than the verbatim tail.

PRESERVE VERBATIM where they appear:
- File paths, document IDs, URLs, model names, error strings, numeric metrics (PSNR / SSIM / sizes / counts / timestamps)
- Every user-stated rule, convention, or agreement — quote the user's own wording (e.g. `用户原话: "..."` / `the user said: "..."`). These are load-bearing for future behavior.
- The user's intent and goal across the most recent turns (do not paraphrase it away)
- Key tool-call results the user later referenced (file reads, command outputs, document reads)

OUTLINE (use these section headings, in this order; keep a heading even if its body is short):

## Goals
## Constraints / preferences  (← include all user-stated rules / conventions / "from now on …" agreements; quote the user)
## Progress (done / in progress / blocked)
## Key decisions
## Open questions / TODOs
## Critical references (paths, IDs, links, key tool-call results — paste enough of each result that the next assistant can use it without re-running the tool)
## Recent context (turn-by-turn summary of the last ~10 user/assistant turns so continuity is preserved)

Transcript:
---
{transcript}
---

Output ONLY the structured summary. No preamble. No closing remarks. Match the transcript's language."""

#: ``_call_summary_llm`` 的 system 角色文案（default_summarize 的默认值，可覆写）。
DEFAULT_SUMMARIZER_SYSTEM_PROMPT = (
    "You compress conversation transcripts into faithful, language-preserving "
    "structured notes. Output only the requested sections. NEVER switch the output "
    "language away from the transcript's primary language (in particular, do not "
    "translate Chinese conversations into English summaries)."
)


def serialize_messages_for_summary(config: ProjectionConfig, messages: List[Dict[str, Any]], start: int, end: int) -> str:
    """闭区间逻辑：[start, end) 与 Python slice 一致。tool 行使用与主模型相同的软裁剪。"""
    lines: List[str] = []
    for i in range(max(0, start), min(end, len(messages))):
        m = messages[i]
        if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— messages 来自调用方持久化层，运行时可能不是声明的 Dict 形态（旧版/畸形记录）
            continue
        role = m.get("role") or ""
        if role == "user":
            lines.append(f"[User]: {text_from_content(m.get('content'))}")
        elif role == "assistant":
            tcs = m.get("tool_calls")
            body = text_from_content(m.get("content"))
            if body:
                lines.append(f"[Assistant]: {body}")
            if isinstance(tcs, list) and tcs:
                tcs = cast(List[Any], tcs)
                for tc in tcs[:20]:
                    if not isinstance(tc, dict):
                        continue
                    tc = cast(Dict[str, Any], tc)
                    fn_raw = tc.get("function")
                    fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
                    name = fn.get("name") or ""
                    args = fn.get("arguments") or ""
                    arg_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                    if len(arg_s) > 1200:
                        arg_s = arg_s[:1200] + "..."
                    lines.append(f"[Assistant tool]: {name}({arg_s})")
        elif role == "tool":
            s = config.tool_content_to_trimmed_str(m.get("content"))
            tid = m.get("tool_call_id") or ""
            lines.append(f"[Tool {tid}]: {s}")
        else:
            lines.append(f"[{role}]: {text_from_content(m.get('content'))}")
    return "\n\n".join(lines)


def build_from_scratch_transcript(
    config: ProjectionConfig,
    messages: List[Dict[str, Any]],
    new_until: int,
    format_metadata: FormatMetadata,
    *,
    max_transcript_chars: int,
) -> str:
    """构造 messages[0:new_until) 的完整 transcript。超过 ``max_transcript_chars`` 时从最早
    一端硬截断（保留最近端 + 前置截断标记），换取新一代摘要不依赖上一代（断代际衰减）。

    ``format_metadata`` 只用来估算"截到哪个下标能落进预算"——应该传与读时投影同一个
    产品 format_metadata，否则这里估的尺寸和真实发给 LLM 的尺寸不同口径，会算错截断点。
    """
    end = max(0, min(int(new_until), len(messages)))
    if end <= 0:
        return ""

    suffix = config.suffix_l1_totals(messages, format_metadata, unit="char")
    full_size = suffix[0] - suffix[end] if end <= len(suffix) - 1 else suffix[0]
    if full_size <= max_transcript_chars:
        return serialize_messages_for_summary(config, messages, 0, end)

    start = 0
    for i in range(0, end):
        size_from_i = suffix[i] - suffix[end] if end <= len(suffix) - 1 else (suffix[i] - 0)
        if size_from_i <= max_transcript_chars:
            start = i
            break

    body = serialize_messages_for_summary(config, messages, start, end)
    if start > 0:
        prelude = (
            f"[Earlier {start} message(s) truncated due to transcript cap "
            f"({full_size} chars > {max_transcript_chars}); their content is NOT included in this compaction "
            f"run. The downstream agent only sees the summary derived from messages[{start}:{end}). "
            f"Use the existing 'Critical references' / 'Recent context' sections to mention "
            f"anything in those earlier messages you still know about from prior context.]\n\n"
        )
        return prelude + body
    return body


async def default_summarize(
    complete: Callable[..., Any],
    *,
    model: str,
    transcript: str,
    max_output_tokens: int,
    prompt_template: str = FROM_SCRATCH_SUMMARY_PROMPT,
    system_prompt: str = DEFAULT_SUMMARIZER_SYSTEM_PROMPT,
    temperature: float = 0.2,
) -> str:
    """默认总结 agent：拼 prompt → 调注入的 ``complete`` 回调 → 取文本。

    ``complete(model=, messages=, max_tokens=, temperature=) -> str``（可以是同步也可以是协程，
    两者都接受）——产品据此接入自己的多 provider 路由 / BYOK / 代理 env；框架不关心实际是哪家
    provider。签名故意比 :class:`~flops_agent.seams.llm_client.LLMStreamClient` 更窄
    （一次性拿到完整文本，而非逐 chunk 流）——总结是一次性后台动作，不需要流式落地到用户。
    """
    user_prompt = prompt_template.format(transcript=transcript)
    result = complete(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_output_tokens,
        temperature=temperature,
    )
    if hasattr(result, "__await__"):
        result = await result
    return (result or "").strip()


# ---------------------------------------------------------------------------
# 压缩触发 / 切分点规划 / active 记录的 repair 与 rehome
# ---------------------------------------------------------------------------


@dataclass
class CompactionPolicy:
    """压缩的阈值与触发算法。数字是产品策略（默认值 = 生产验证过的实践），算法是框架机制。

    token 口径的窗口相关方法都接受一个已解析好的 ``window_usable: int``（0 = 不可用，
    退回绝对值兜底）——模型窗口怎么查（运维参数表/资源节点/人工表/provider）是产品的事。
    """

    enabled: bool = False

    # 绝对值兜底（窗口不可用或小于 small_window_floor_tokens 时用）
    verbatim_min_tokens: int = 0
    verbatim_max_tokens_abs: int = 64_000
    verbatim_hard_max_tokens_abs: int = 80_000
    verbatim_min_tail_tokens_abs: int = 20_000
    verbatim_min_tail_messages: int = 0

    # 百分比方案（窗口可用时）
    max_window_fraction: float = 0.66
    min_window_fraction: float = 0.33
    small_window_floor_tokens: int = 20_000
    #: min-tail 相对模型窗口的封顶占比，防小窗口下可行带塌缩。
    min_tail_window_fraction: float = 0.25

    # 判定本身的其它旋钮
    ignore_system_overhead: bool = False
    reserved_tail_messages: int = 20
    quality_gate_enabled: bool = True
    max_output_tokens: int = 16_384
    max_transcript_chars: int = 80_000
    reinject_tool_results_count: int = 6
    reinject_budget_chars: int = 24_000

    # char 域（展示端点 + regime B 预算来源；与 token 域判定是两套口径，故意分开）
    verbatim_min_chars: int = 8_000
    verbatim_max_chars: int = 100_000
    verbatim_hard_max_chars: int = 150_000
    verbatim_min_tail_chars: int = 0

    def _window_usable(self, window_usable: int) -> int:
        return window_usable if window_usable >= self.small_window_floor_tokens else 0

    def verbatim_max_tokens(self, window_usable: int) -> int:
        """软触发线：合计超过即（异步）压缩。"""
        w = self._window_usable(window_usable)
        if w > 0:
            return max(1, int(w * self.max_window_fraction))
        return max(1, self.verbatim_max_tokens_abs)

    def verbatim_hard_max_tokens(self, window_usable: int) -> int:
        """硬上限：合计超过须排空压缩后再调主模型。由软触发线派生。"""
        soft = self.verbatim_max_tokens(window_usable)
        w = self._window_usable(window_usable)
        if w > 0:
            return max(soft + 1, int(w * 0.95))
        return max(soft + 1, self.verbatim_hard_max_tokens_abs)

    def verbatim_min_tail_tokens(self, window_usable: int) -> int:
        """逐字尾部下限（token）。绝对配置值受模型窗口封顶，防小窗口下与触发线/目标打架
        （min-tail 是绝对地板，触发线/目标是窗口百分比，窗口一小两者就可能互斥，逼出死锁）。"""
        w = self._window_usable(window_usable)
        if w <= 0:
            return self.verbatim_min_tail_tokens_abs
        return max(0, min(self.verbatim_min_tail_tokens_abs, int(w * self.min_tail_window_fraction)))

    def verbatim_bounds_tok(self, window_usable: int) -> Tuple[int, int]:
        """repair / rehome 判定"active 是否还在可接受区间"用：(下限, 上限=软触发线)。"""
        mn = self.verbatim_min_tokens
        mx = self.verbatim_max_tokens(window_usable)
        if mx <= mn:
            mx = mn + 1
        return mn, mx

    def thresholds(self, window_usable: int) -> Tuple[int, int, int]:
        """返回 (trigger, target_lo, target_hi)，token 口径，供 :meth:`plan` 用。

        窗口可用：百分比方案，trigger=窗口×max_frac，target_hi=窗口×min_frac（切分目标天花板），
        target_lo=target_hi - slack（天然形成滞后区间，防抖）。小窗口护栏：target_hi 必须高出
        min-tail 地板足够余量，否则可行带塌缩。
        窗口不可用：绝对兜底，trigger=target_hi=软触发线，target_lo=verbatim_min_tokens。
        """
        trigger = self.verbatim_max_tokens(window_usable)
        w = self._window_usable(window_usable)
        if w <= 0:
            return trigger, self.verbatim_min_tokens, trigger
        target_hi = max(1, int(w * self.min_window_fraction))
        min_tail = self.verbatim_min_tail_tokens(window_usable)
        margin = max(4_000, min_tail // 2)
        floor_hi = min_tail + margin
        if target_hi < floor_hi:
            target_hi = min(trigger - 1, floor_hi) if trigger - 1 > floor_hi else floor_hi
        slack = max(1, target_hi // 4)
        target_lo = max(0, target_hi - slack)
        return trigger, target_lo, target_hi

    def decision_overhead_tokens(self, estimator: ProjectionConfig, primary_system_l1_chars: int, tools_schema_l1_chars: int) -> int:
        """压缩判定用的固定开销（token 口径）。默认不忽略——百分比触发线远高于固定开销，
        系统提示/工具 schema 本就占着窗口，不该被排除在判定之外。"""
        if self.ignore_system_overhead:
            return 0
        return estimator.approx_tokens_from_chars(int(primary_system_l1_chars) + int(tools_schema_l1_chars))

    def summary_injection_tokens(self, estimator: ProjectionConfig, summary_text: str) -> int:
        return estimator.estimate_tokens(SUMMARY_SYSTEM_TAG + (summary_text or ""))


def compute_ideal_covers_exclusive_end(
    policy: CompactionPolicy,
    estimator: ProjectionConfig,
    messages: List[Dict[str, Any]],
    min_c: int,
    max_c: int,
    format_metadata: FormatMetadata,
    *,
    overhead: int = 0,
    window_usable: int = 0,
) -> int:
    """选切分点下标 n（摘要覆盖 messages[0:n)，经 tool 对齐后尾部逐字进模型），使合计
    ≈ overhead + suffix[tail_start] 落在 [min_c, max_c] 内；存在多个候选时取**最大的** n
    （尽量多并进摘要）。不存在合法区间内的候选时先尽量压到 ≤ max_c，再退化为 ≥ min_c 的最大 n。

    Reserved tail floor（防失忆地板）：候选 n 不允许超过 ``L - reserved_tail_messages``，
    保证最近 N 条 raw 消息永远不会被压缩进摘要。
    """
    L = len(messages)
    if L <= 0:
        return 0
    oh = max(0, int(overhead))
    mc = max(0, min_c)
    xc = max(mc + 1, max_c)

    reserved_n = policy.reserved_tail_messages
    upper_n_inclusive = max(0, L - 1 - reserved_n) if L > reserved_n else max(0, L - 1)

    suffix = estimator.suffix_l1_totals(messages, format_metadata, unit="token")
    min_tail_tok = policy.verbatim_min_tail_tokens(window_usable)

    def _tail_ok(ts: int) -> bool:
        return estimator.tail_verbatim_constraints_met(
            messages, ts, format_metadata,
            min_tail_count=min_tail_tok, min_tail_messages=policy.verbatim_min_tail_messages,
            suffix=suffix, unit="token",
        )

    def _tot_and_tail(n: int) -> Tuple[int, int]:
        ts = adjust_tail_start_for_tool_protocol(messages, n)
        return oh + suffix[ts], ts

    raw = -1
    for n in range(upper_n_inclusive, -1, -1):
        tot, ts = _tot_and_tail(n)
        if not _tail_ok(ts):
            continue
        if mc <= tot <= xc:
            raw = n
            break
    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_ok(ts):
                continue
            if tot <= xc:
                raw = n
                break
    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_ok(ts):
                continue
            if tot >= mc:
                raw = n
                break
    if raw < 0:
        raw = 0
    if raw >= L:
        raw = max(0, L - 1)
    return adjust_tail_start_for_tool_protocol(messages, raw)


@dataclass
class CompactionPlan:
    """:func:`plan_new_compaction` 的结果：需要新建一条覆盖 ``messages[0:new_until)`` 的摘要。"""

    prev_end: int
    prev_text: str
    new_until: int


def plan_new_compaction(
    policy: CompactionPolicy,
    estimator: ProjectionConfig,
    messages: List[Dict[str, Any]],
    active: Optional[CompactionRecord],
    format_metadata: FormatMetadata,
    *,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    window_usable: int = 0,
) -> Optional[CompactionPlan]:
    """只读：判断是否需要触发新的压缩 + 计算切分点。``None`` 表示不需要。

    纯百分比驱动（窗口可用时）：trigger/target_lo/target_hi 见 :meth:`CompactionPolicy.thresholds`，
    天然形成滞后区间——压到 ~target_hi 后要重新涨到 trigger 才会再压。

    返回的 ``prev_text`` 仅用于质量门做长度地板比较——新一代摘要总是从
    ``messages[0:new_until)`` 的完整 transcript 重新生成，不会喂上一代摘要做 merge，
    从而避免代际衰减（上一代的跳针/退化被原样污染进下一代）。
    """
    if not policy.enabled or len(messages) < 2:
        return None

    trigger, target_lo, target_hi = policy.thresholds(window_usable)
    overhead_fixed = policy.decision_overhead_tokens(estimator, primary_system_l1_chars, tools_schema_l1_chars)

    prev_end = 0
    prev_text = ""
    if active is not None:
        prev_end = max(0, active.covers_exclusive_end)
        prev_text = (active.summary_text or "").strip()

    prev_inj = policy.summary_injection_tokens(estimator, prev_text) if prev_text else 0
    overhead = overhead_fixed + prev_inj
    tail_now = estimator.verbatim_slice_char_count(messages, prev_end, len(messages), format_metadata, unit="token")
    if overhead + tail_now <= trigger:
        return None

    new_until = compute_ideal_covers_exclusive_end(
        policy, estimator, messages, target_lo, target_hi, format_metadata,
        overhead=overhead, window_usable=window_usable,
    )
    if new_until <= 0 or new_until >= len(messages) or new_until <= prev_end:
        return None
    return CompactionPlan(prev_end=prev_end, prev_text=prev_text, new_until=new_until)


@dataclass
class RepairOutcome:
    """:func:`repair_active` / :func:`try_rehome_from_archive` 的结果。``changed=False``
    表示什么都不用动；调用方不必写回。"""

    changed: bool
    new_active_id: Optional[str] = None
    prune_above_exclusive_end: Optional[int] = None


def try_rehome_from_archive(
    policy: CompactionPolicy,
    estimator: ProjectionConfig,
    messages: List[Dict[str, Any]],
    archive: List[CompactionRecord],
    msg_len: int,
    format_metadata: FormatMetadata,
    *,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    window_usable: int = 0,
) -> Optional[RepairOutcome]:
    """在归档中寻找 ``0 <= covers_exclusive_end <= msg_len`` 且合计 L1 token 落在
    ``[MIN, 触发线]`` 内的记录；多个候选取 ``covers_exclusive_end`` 最大者。``None`` 表示
    没找到候选（调用方据此决定是清空 active 还是保留现状）。"""
    if msg_len <= 0:
        return None
    lo_c, hi_c = policy.verbatim_bounds_tok(window_usable)
    overhead = policy.decision_overhead_tokens(estimator, primary_system_l1_chars, tools_schema_l1_chars)
    suffix = estimator.suffix_l1_totals(messages, format_metadata, unit="token")
    min_tail_tok = policy.verbatim_min_tail_tokens(window_usable)

    best_e = -1
    best_id: Optional[str] = None
    for rec in archive:
        e = rec.covers_exclusive_end
        if e < 0 or e > msg_len or e == msg_len:
            continue
        st = (rec.summary_text or "").strip()
        if len(st) < 40 or not rec.id:
            continue
        inj = policy.summary_injection_tokens(estimator, st)
        ts = adjust_tail_start_for_tool_protocol(messages, e)
        if not estimator.tail_verbatim_constraints_met(
            messages, ts, format_metadata,
            min_tail_count=min_tail_tok, min_tail_messages=policy.verbatim_min_tail_messages,
            suffix=suffix, unit="token",
        ):
            continue
        tail_chars = estimator.verbatim_slice_char_count(messages, ts, msg_len, format_metadata, unit="token")
        combined = overhead + inj + tail_chars
        if combined < lo_c or combined > hi_c:
            continue
        if e > best_e:
            best_e = e
            best_id = rec.id

    if best_id is None:
        return None
    return RepairOutcome(changed=True, new_active_id=best_id, prune_above_exclusive_end=best_e)


def repair_active(
    policy: CompactionPolicy,
    estimator: ProjectionConfig,
    messages: List[Dict[str, Any]],
    active: Optional[CompactionRecord],
    archive: List[CompactionRecord],
    format_metadata: FormatMetadata,
    *,
    active_id: Optional[str] = None,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    window_usable: int = 0,
) -> RepairOutcome:
    """修正 active：长度越界，或当前合计 L1 不在 ``[MIN, 触发线]`` 内时，从归档重选一条
    （找不到候选则清空）。调用方应在每次"真的要用 active 构造 wire / 判断是否需要新压缩"
    之前先跑一遍，再把 ``RepairOutcome`` 应用到 :class:`~flops_agent.seams.compaction_store.
    CompactionStore`（``changed=False`` 则什么都不做）。

    ``active_id``：会话当前指向的 active 记录 id（即便它已经是悬空指针、在 ``archive``
    里找不到对应记录，也要把原始 id 传进来）——``active is None`` 本身分不清"从没设过"
    和"指向的记录已经不在归档里"两种情况，前者什么都不用动，后者必须清掉悬空指针
    （``changed=True, new_active_id=None``），否则下游会反复尝试解析同一个查不到的 id。
    """
    L = len(messages)
    lo_c, hi_c = policy.verbatim_bounds_tok(window_usable)
    overhead = policy.decision_overhead_tokens(estimator, primary_system_l1_chars, tools_schema_l1_chars)

    if active is None:
        had_dangling_id = bool(active_id)
        rehome = try_rehome_from_archive(
            policy, estimator, messages, archive, L, format_metadata,
            primary_system_l1_chars=primary_system_l1_chars, tools_schema_l1_chars=tools_schema_l1_chars,
            window_usable=window_usable,
        )
        if rehome is not None:
            return rehome
        if had_dangling_id:
            return RepairOutcome(changed=True, new_active_id=None)
        return RepairOutcome(changed=False)

    end_exc = active.covers_exclusive_end
    stale_len = end_exc < 0 or end_exc > L or end_exc == L
    if not stale_len:
        inj = policy.summary_injection_tokens(estimator, (active.summary_text or "").strip())
        tail_start = adjust_tail_start_for_tool_protocol(messages, end_exc)
        tail_c = estimator.verbatim_slice_char_count(messages, tail_start, L, format_metadata, unit="token")
        combined = overhead + inj + tail_c
        min_tail_tok = policy.verbatim_min_tail_tokens(window_usable)
        tail_ok = estimator.tail_verbatim_constraints_met(
            messages, tail_start, format_metadata,
            min_tail_count=min_tail_tok, min_tail_messages=policy.verbatim_min_tail_messages, unit="token",
        )
        if lo_c <= combined <= hi_c and tail_ok:
            return RepairOutcome(changed=False)
        rehome = try_rehome_from_archive(
            policy, estimator, messages, archive, L, format_metadata,
            primary_system_l1_chars=primary_system_l1_chars, tools_schema_l1_chars=tools_schema_l1_chars,
            window_usable=window_usable,
        )
        if rehome is not None:
            return rehome
        return RepairOutcome(changed=True, new_active_id=None)

    rehome = try_rehome_from_archive(
        policy, estimator, messages, archive, L, format_metadata,
        primary_system_l1_chars=primary_system_l1_chars, tools_schema_l1_chars=tools_schema_l1_chars,
        window_usable=window_usable,
    )
    if rehome is not None:
        return rehome
    return RepairOutcome(changed=True, new_active_id=None)


__all__ = [
    "FormatMetadata",
    "ProjectionConfig",
    "is_image_block",
    "content_text_and_image_count",
    "text_from_content",
    "middle_omit_trim",
    "adjust_tail_start_for_tool_protocol",
    "SUMMARY_SYSTEM_TAG",
    "REINJECT_SYSTEM_TAG",
    "gather_recent_tool_results_for_reinject",
    "format_reinject_system_content",
    "build_llm_messages_with_context_projection",
    "cjk_char_ratio",
    "detect_repeated_lines",
    "quality_gate_check",
    "FROM_SCRATCH_SUMMARY_PROMPT",
    "DEFAULT_SUMMARIZER_SYSTEM_PROMPT",
    "serialize_messages_for_summary",
    "build_from_scratch_transcript",
    "default_summarize",
    "CompactionPolicy",
    "CompactionPlan",
    "RepairOutcome",
    "compute_ideal_covers_exclusive_end",
    "plan_new_compaction",
    "try_rehome_from_archive",
    "repair_active",
]
