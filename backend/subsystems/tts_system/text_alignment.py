"""Markdown-to-speech deterministic normalizer and audio-text alignment builder.

Produces one unified alignment manifest shared by:
- Real-time streaming highlight (`speak_sync` frames)
- Cached playback sentence/paragraph highlight
- Partial selection approximate audio slicing

Design invariants:
- Offsets (`raw_start`, `raw_end`) are UTF-16 code-unit indices matching JavaScript
  `String.prototype.slice` and DOM text positions (even in the presence of emojis).
- No plaintext is required inside persisted alignment units; for encrypted
  conversations the entire alignment JSON is still AES-GCM encrypted with K_conv.
- Honest precision & degradation:
  1. `subtitle`: derived from Doubao TTS 2.0 `TTSSubtitle` (event=364) word/sentence
     timestamps (which arrive after `TTSSentenceEnd`). Never claims frame-exact
     word accuracy when TN / language drift occurs.
  2. `sentence_pcm`: fallback when `TTSSubtitle` is absent or empty (e.g. unsupported
     language), using `TTSSentenceStart(350)`/`TTSSentenceEnd(351)` + PCM byte clock.
  3. `burst_approx`: last-resort fallback when neither subtitle nor sentence text
     metadata is available; marked lower precision so callers can avoid bad slices.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast


def _empty_int_list() -> List[int]:
    return []

ALIGNMENT_VERSION = 2
NORMALIZER_VERSION = 1

# Sentence boundary punctuation used for readable speech & highlight units.
_HARD_SENTENCE_END = frozenset("。！？!?；;\n")
_SOFT_CLAUSE_END = frozenset("，,、：:—…")
_MAX_UNIT_CHARS = 72
_SOFT_SPLIT_THRESHOLD = 42

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_PREFIX_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"^(?:[ ]{0,3}>[ \t]?)+")
_LIST_PREFIX_RE = re.compile(r"^[ ]{0,3}(?:[-*+][ \t]+(?:\[[ xX]\][ \t]+)?|\d{1,3}[.)][ \t]+)")
_HR_RE = re.compile(r"^[ ]{0,3}(?:[-*_][ \t]*){3,}$")
_TABLE_SEP_RE = re.compile(r"^[ ]{0,3}\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$")

# Inline tokens stripped or simplified while preserving raw source offsets.
_INLINE_SKIP_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"<flops_ref\b[^>]*/>"),
    re.compile(r"\[\[ref:[^\]]+\]\]"),
    re.compile(r"!\[[^\]]*\]\([^)]*\)"),
    re.compile(r"\$\$[\s\S]+?\$\$"),
    re.compile(r"\\\[[\s\S]+?\\\]"),
    re.compile(r"\\\([\s\S]+?\\\)"),
    re.compile(r"(?<!\\)\$[^$\n]+\$"),
    re.compile(r"https?://[^\s)\]>\"'`]+"),
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:[^()\s]+|\([^)]*\))*\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_EMPHASIS_TOKEN_RE = re.compile(r"(\*{1,3}|_{1,3}|~~)")
_NORM_COMPARE_RE = re.compile(r"[\s\u3000,.!?;:，。！？；：、\"'“”‘’()（）\[\]【】<>《》—\-…·]+")


def _utf16_index_table(text: str) -> List[int]:
    """Return table mapping Python char index `i` -> UTF-16 code unit offset."""
    table: List[int] = [0] * (len(text) + 1)
    acc = 0
    for idx, ch in enumerate(text):
        acc += 2 if ord(ch) > 0xFFFF else 1
        table[idx + 1] = acc
    return table


def compute_text_sha256(blocks: Sequence[str]) -> str:
    h = hashlib.sha256()
    for i, b in enumerate(blocks):
        if i > 0:
            h.update(b"\x1e")
        h.update((b or "").encode("utf-8"))
    return h.hexdigest()


@dataclass
class SpeakableSegment:
    """One cleaned, speakable sentence/clause with exact UTF-16 span in its raw block."""

    block_idx: int
    para_idx: int
    raw_start: int
    raw_end: int
    spoken_text: str
    char_map: List[int] = field(default_factory=_empty_int_list)


@dataclass
class AlignmentUnit:
    """One persisted/streamed alignment unit binding audio interval to source span."""

    unit_idx: int
    seg_idx: int
    block_idx: int
    para_idx: int
    raw_start: int
    raw_end: int
    start_ms: int
    end_ms: int
    precision: str  # "subtitle" | "sentence_pcm" | "burst_approx"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "u": self.unit_idx,
            "seg": self.seg_idx,
            "block_idx": self.block_idx,
            "para_idx": self.para_idx,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "precision": self.precision,
        }


def _has_speakable_chars(text: str) -> bool:
    for ch in text:
        if ch.isalnum() or ("\u4e00" <= ch <= "\u9fff") or ("\u3040" <= ch <= "\u30ff") or ("\uac00" <= ch <= "\ud7af"):
            return True
    return False


def _clean_inline_with_map(
    raw_block: str,
    base_py_offset: int,
    utf16_table: List[int],
) -> Tuple[str, List[int]]:
    """Strip inline Markdown markers while preserving exact UTF-16 offset per spoken char."""
    n = len(raw_block)
    skip_mask = [False] * n
    for pat in _INLINE_SKIP_PATTERNS:
        for m in pat.finditer(raw_block):
            for k in range(m.start(), m.end()):
                skip_mask[k] = True

    # Build character list (char, utf16_offset), handling links & inline code.
    # For `[label](url)`, keep `label` chars and skip `[` and `](url)`.
    for m in _MD_LINK_RE.finditer(raw_block):
        if any(skip_mask[k] for k in range(m.start(), m.end())):
            continue
        label_start = m.start(1)
        label_end = m.end(1)
        for k in range(m.start(), label_start):
            skip_mask[k] = True
        for k in range(label_end, m.end()):
            skip_mask[k] = True

    for m in _INLINE_CODE_RE.finditer(raw_block):
        if any(skip_mask[k] for k in range(m.start(), m.end())):
            continue
        inner = m.group(1)
        # Skip long code/path tokens inside backticks so TTS stays readable.
        if len(inner) > 48 or ("/" in inner and len(inner) > 16):
            for k in range(m.start(), m.end()):
                skip_mask[k] = True
        else:
            skip_mask[m.start()] = True
            skip_mask[m.end() - 1] = True

    for m in _EMPHASIS_TOKEN_RE.finditer(raw_block):
        if any(skip_mask[k] for k in range(m.start(), m.end())):
            continue
        # Preserve single underscores inside snake_case identifiers.
        tok = m.group(0)
        if tok == "_" and m.start() > 0 and m.end() < n:
            if raw_block[m.start() - 1].isalnum() and raw_block[m.end()].isalnum():
                continue
        for k in range(m.start(), m.end()):
            skip_mask[k] = True

    chars: List[str] = []
    offsets: List[int] = []
    last_space = True
    i = 0
    while i < n:
        if skip_mask[i]:
            i += 1
            continue
        ch = raw_block[i]
        # Strip leading block markers on each line inside multi-line blocks.
        if i == 0 or raw_block[i - 1] == "\n":
            rest = raw_block[i:]
            m_pre = (
                _HEADING_PREFIX_RE.match(rest)
                or _BLOCKQUOTE_PREFIX_RE.match(rest)
                or _LIST_PREFIX_RE.match(rest)
            )
            if m_pre:
                i += m_pre.end()
                continue
        if ch in (" ", "\t", "\r", "\n"):
            if not last_space:
                chars.append(" ")
                offsets.append(utf16_table[base_py_offset + i])
                last_space = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n and raw_block[i + 1] in "*_`[]()#+-.!|":
            i += 1
            ch = raw_block[i]
        chars.append(ch)
        offsets.append(utf16_table[base_py_offset + i])
        last_space = False
        i += 1

    # Trim trailing space
    while chars and chars[-1] == " ":
        chars.pop()
        offsets.pop()
    return "".join(chars), offsets


def _split_block_into_sentences(
    spoken: str,
    char_map: List[int],
    *,
    block_idx: int,
    para_idx: int,
    raw_block_end_u16: int,
) -> List[SpeakableSegment]:
    if not spoken or not _has_speakable_chars(spoken):
        return []
    segments: List[SpeakableSegment] = []
    start = 0
    n = len(spoken)
    i = 0
    while i < n:
        ch = spoken[i]
        cur_len = i - start + 1
        should_split = False
        if ch in _HARD_SENTENCE_END:
            # Consume consecutive closing quotes / punctuation
            while i + 1 < n and spoken[i + 1] in "”’\"')）】》.!?。！？":
                i += 1
            should_split = True
        elif ch in _SOFT_CLAUSE_END and cur_len >= _SOFT_SPLIT_THRESHOLD:
            should_split = True
        elif cur_len >= _MAX_UNIT_CHARS and ch == " ":
            should_split = True

        if should_split:
            piece = spoken[start : i + 1].strip()
            if piece and _has_speakable_chars(piece):
                # Find trimmed boundaries inside [start, i]
                s_idx = start
                while s_idx <= i and spoken[s_idx].isspace():
                    s_idx += 1
                e_idx = i
                while e_idx >= s_idx and spoken[e_idx].isspace():
                    e_idx -= 1
                raw_s = char_map[s_idx]
                raw_e = char_map[e_idx + 1] if (e_idx + 1) < len(char_map) else raw_block_end_u16
                if raw_e <= raw_s:
                    raw_e = raw_s + 1
                segments.append(
                    SpeakableSegment(
                        block_idx=block_idx,
                        para_idx=para_idx,
                        raw_start=raw_s,
                        raw_end=raw_e,
                        spoken_text=spoken[s_idx : e_idx + 1],
                        char_map=char_map[s_idx : e_idx + 1],
                    )
                )
            start = i + 1
        i += 1

    if start < n:
        s_idx = start
        while s_idx < n and spoken[s_idx].isspace():
            s_idx += 1
        e_idx = n - 1
        while e_idx >= s_idx and spoken[e_idx].isspace():
            e_idx -= 1
        if s_idx <= e_idx:
            piece = spoken[s_idx : e_idx + 1]
            if _has_speakable_chars(piece):
                raw_s = char_map[s_idx]
                raw_e = raw_block_end_u16
                if raw_e <= raw_s:
                    raw_e = raw_s + 1
                segments.append(
                    SpeakableSegment(
                        block_idx=block_idx,
                        para_idx=para_idx,
                        raw_start=raw_s,
                        raw_end=raw_e,
                        spoken_text=piece,
                        char_map=char_map[s_idx : e_idx + 1],
                    )
                )
    return segments


def extract_speakable_segments(
    raw_md: str,
    *,
    block_idx: int = 0,
) -> List[SpeakableSegment]:
    """Parse a Markdown text block into ordered speakable sentence segments with UTF-16 spans."""
    if not raw_md or not raw_md.strip():
        return []
    utf16_table = _utf16_index_table(raw_md)
    lines = raw_md.splitlines(keepends=True)

    # First group lines into logical blocks (fenced code, tables, math blocks, headings, list items, paragraphs).
    blocks: List[Tuple[int, int, str, bool]] = []  # (py_start, py_end, kind, speakable)
    pos = 0
    i = 0
    num_lines = len(lines)
    while i < num_lines:
        line = lines[i]
        stripped = line.strip()
        line_start = pos
        line_end = pos + len(line)

        if not stripped:
            pos = line_end
            i += 1
            continue

        # 1) Fenced code block
        fence_m = _FENCE_RE.match(stripped)
        if fence_m:
            f_char = fence_m.group(1)[0]
            f_len = len(fence_m.group(1))
            pos = line_end
            i += 1
            while i < num_lines:
                cur = lines[i]
                pos += len(cur)
                m_close = _FENCE_RE.match(cur.strip())
                i += 1
                if m_close and m_close.group(1)[0] == f_char and len(m_close.group(1)) >= f_len and not m_close.group(2).strip():
                    break
            blocks.append((line_start, pos, "code", False))
            continue

        # 2) Display math block $$...$$
        if stripped.startswith("$$") and (stripped == "$$" or not stripped.endswith("$$") or len(stripped) == 2):
            pos = line_end
            i += 1
            while i < num_lines:
                cur = lines[i]
                pos += len(cur)
                i += 1
                if cur.strip().endswith("$$"):
                    break
            blocks.append((line_start, pos, "math", False))
            continue

        # 3) Horizontal rule
        if _HR_RE.match(stripped):
            pos = line_end
            i += 1
            blocks.append((line_start, pos, "hr", False))
            continue

        # 4) GFM table (header line with | + separator line)
        if "|" in line and i + 1 < num_lines and _TABLE_SEP_RE.match(lines[i + 1].strip()):
            pos = line_end + len(lines[i + 1])
            i += 2
            while i < num_lines and lines[i].strip() and "|" in lines[i]:
                pos += len(lines[i])
                i += 1
            blocks.append((line_start, pos, "table", False))
            continue

        # 5) ATX heading (single line)
        if _HEADING_PREFIX_RE.match(line):
            pos = line_end
            i += 1
            blocks.append((line_start, pos, "heading", True))
            continue

        # 6) List item (each item is its own paragraph unit so list highlighting is accurate)
        if _LIST_PREFIX_RE.match(line):
            pos = line_end
            i += 1
            while i < num_lines:
                nxt = lines[i]
                ns = nxt.strip()
                if not ns:
                    break
                if _FENCE_RE.match(ns) or _HEADING_PREFIX_RE.match(nxt) or _LIST_PREFIX_RE.match(nxt) or _HR_RE.match(ns):
                    break
                # Indented continuation line belongs to this list item
                if nxt.startswith("  ") or nxt.startswith("\t"):
                    pos += len(nxt)
                    i += 1
                else:
                    break
            blocks.append((line_start, pos, "list_item", True))
            continue

        # 7) Blockquote
        if _BLOCKQUOTE_PREFIX_RE.match(line):
            pos = line_end
            i += 1
            while i < num_lines and _BLOCKQUOTE_PREFIX_RE.match(lines[i]):
                pos += len(lines[i])
                i += 1
            blocks.append((line_start, pos, "blockquote", True))
            continue

        # 8) Normal paragraph
        pos = line_end
        i += 1
        while i < num_lines:
            nxt = lines[i]
            ns = nxt.strip()
            if not ns:
                break
            if (
                _FENCE_RE.match(ns)
                or _HEADING_PREFIX_RE.match(nxt)
                or _LIST_PREFIX_RE.match(nxt)
                or _BLOCKQUOTE_PREFIX_RE.match(nxt)
                or _HR_RE.match(ns)
                or ("|" in nxt and i + 1 < num_lines and _TABLE_SEP_RE.match(lines[i + 1].strip()))
            ):
                break
            pos += len(nxt)
            i += 1
        blocks.append((line_start, pos, "paragraph", True))

    result: List[SpeakableSegment] = []
    para_idx = 0
    for py_s, py_e, _kind, speakable in blocks:
        if not speakable:
            continue
        raw_slice = raw_md[py_s:py_e]
        spoken, char_map = _clean_inline_with_map(raw_slice, py_s, utf16_table)
        # Trim trailing newline from block end offset
        trimmed_e = py_e
        while trimmed_e > py_s and raw_md[trimmed_e - 1] in ("\r", "\n"):
            trimmed_e -= 1
        segs = _split_block_into_sentences(
            spoken,
            char_map,
            block_idx=block_idx,
            para_idx=para_idx,
            raw_block_end_u16=utf16_table[trimmed_e],
        )
        result.extend(segs)
        para_idx += 1

    return result


def extract_turn_speakable_segments(blocks: Sequence[str]) -> List[SpeakableSegment]:
    """Extract ordered speakable segments across all text blocks in an assistant turn."""
    all_segs: List[SpeakableSegment] = []
    for b_idx, text in enumerate(blocks):
        if not text:
            continue
        all_segs.extend(extract_speakable_segments(text, block_idx=b_idx))
    return all_segs


def is_speakable_text(text: str) -> bool:
    """True if the Markdown text yields at least one speakable character after normalization."""
    return len(extract_speakable_segments(text)) > 0


def _norm_for_match(text: str) -> str:
    return _NORM_COMPARE_RE.sub("", (text or "").lower())


@dataclass
class _WordTiming:
    text: str
    norm: str
    start_ms: int
    end_ms: int


def _extract_subtitle_words(
    payload: Dict[str, Any],
    duration_ms: int,
) -> Tuple[Optional[Tuple[int, int]], List[_WordTiming]]:
    """Extract overall (start_ms, end_ms) AND per-word timings from Doubao TTS 2.0 event=364."""
    raw_words = payload.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        return None, []
    words = cast(List[Any], raw_words)
    parsed_raw: List[Tuple[str, float, float]] = []
    for raw_w in words:
        if not isinstance(raw_w, dict):
            continue
        w = cast(Dict[str, Any], raw_w)
        st: Any = w.get("startTime")
        if st is None:
            st = w.get("start_time")
        et: Any = w.get("endTime")
        if et is None:
            et = w.get("end_time")
        if isinstance(st, (int, float)) and isinstance(et, (int, float)):
            if st >= 0 and et >= st:
                w_text = str(w.get("word") or w.get("text") or "")
                parsed_raw.append((w_text, float(st), float(et)))
    if not parsed_raw:
        return None, []

    raw_start = min(item[1] for item in parsed_raw)
    raw_end = max(item[2] for item in parsed_raw)
    # Doubao 2.0 TTSSubtitle uses seconds (float). Guard in case an upstream variant uses ms.
    use_ms_directly = bool(
        duration_ms > 0 and raw_end > (duration_ms / 1000.0) * 10.0 and raw_end <= duration_ms * 1.5
    )
    scale = 1.0 if use_ms_directly else 1000.0
    max_cap = max(duration_ms, int(round(raw_end * scale))) if duration_ms > 0 else int(round(raw_end * scale))

    word_timings: List[_WordTiming] = []
    for w_text, st_f, et_f in parsed_raw:
        ws = max(0, min(max_cap, int(round(st_f * scale))))
        we = max(ws, min(max_cap, int(round(et_f * scale))))
        word_timings.append(
            _WordTiming(
                text=w_text,
                norm=_norm_for_match(w_text),
                start_ms=ws,
                end_ms=we,
            )
        )

    s_ms = max(0, min(max_cap, int(round(raw_start * scale))))
    e_ms = max(s_ms, min(max_cap, int(round(raw_end * scale))))
    if e_ms <= s_ms:
        return None, []
    return (s_ms, e_ms), word_timings


def _empty_word_list() -> List[_WordTiming]:
    return []


@dataclass
class _FedChar:
    ch: str
    seg_pos: int
    block_idx: int
    para_idx: int
    raw_start: int
    raw_end: int


@dataclass
class _SubtitleRecord:
    text: str
    start_ms: int
    end_ms: int
    words: List[_WordTiming] = field(default_factory=_empty_word_list)


@dataclass
class _SentencePcmRecord:
    text: str
    start_ms: int
    end_ms: int


class SessionAlignmentTracker:
    """Tracks one TTS session (one burst / MP3 segment) and builds aligned units.

    Uses monotonic character/word-level alignment against the exact UTF-16 `char_map`
    of fed `SpeakableSegment`s so:
    - Long sentences split by Volcengine at commas map each clause accurately without
      ever shifting subsequent sentences/headings ahead.
    - Short headings/list items merged by Volcengine into a single subtitle use the
      real per-word `startTime`/`endTime` timestamps at the exact boundary instead of
      character-ratio guesses.
    - Unmatched/corrupted subtitles are skipped rather than fabricating false positions.
    - Both live streaming (`on_subtitle`) and cached persistence (`finalize`) share the
      exact same monotonic aligner.
    """

    def __init__(self, seg_idx: int, sample_rate: int = 24000) -> None:
        self.seg_idx = seg_idx
        self.sample_rate = max(1, int(sample_rate))
        self.pcm_bytes = 0
        self.fed_segments: List[SpeakableSegment] = []
        self._fed_chars: List[_FedChar] = []
        self._fed_norm_chars: List[str] = []
        self._seg_first_char_idx: List[int] = []
        self._seg_last_char_idx: List[int] = []
        self._cur_sentence_start_ms: Optional[int] = None
        self._subtitles: List[_SubtitleRecord] = []
        self._sentence_pcms: List[_SentencePcmRecord] = []
        self._live_char_cursor = 0
        self._live_prev_end_ms = 0
        self._next_unit_idx = 0

    @property
    def pcm_ms(self) -> int:
        return int(round(self.pcm_bytes / (self.sample_rate * 2) * 1000.0))

    def record_fed(self, seg: SpeakableSegment) -> None:
        seg_pos = len(self.fed_segments)
        self.fed_segments.append(seg)
        first_idx = -1
        last_idx = -1
        spoken = seg.spoken_text or ""
        n_spoken = len(spoken)
        has_exact_map = len(seg.char_map) == n_spoken and n_spoken > 0
        span_u16 = max(1, seg.raw_end - seg.raw_start)
        for j, ch in enumerate(spoken):
            if _NORM_COMPARE_RE.match(ch):
                continue
            if has_exact_map:
                c_start = seg.char_map[j]
            else:
                c_start = seg.raw_start + int(round((j / max(1, n_spoken)) * span_u16))
            u16_w = 2 if ord(ch) > 0xFFFF else 1
            c_end = min(seg.raw_end, c_start + u16_w)
            if c_end <= c_start:
                c_end = c_start + 1
            idx = len(self._fed_chars)
            if first_idx < 0:
                first_idx = idx
            last_idx = idx
            self._fed_chars.append(
                _FedChar(
                    ch=ch.lower(),
                    seg_pos=seg_pos,
                    block_idx=seg.block_idx,
                    para_idx=seg.para_idx,
                    raw_start=c_start,
                    raw_end=c_end,
                )
            )
            self._fed_norm_chars.append(ch.lower())
        self._seg_first_char_idx.append(first_idx)
        self._seg_last_char_idx.append(last_idx)

    def on_audio_bytes(self, nbytes: int) -> None:
        if nbytes > 0:
            self.pcm_bytes += nbytes

    def on_sentence_start(self) -> None:
        self._cur_sentence_start_ms = self.pcm_ms

    def on_sentence_end(self, text: str) -> List[AlignmentUnit]:
        start_ms = self._cur_sentence_start_ms if self._cur_sentence_start_ms is not None else 0
        end_ms = self.pcm_ms
        self._cur_sentence_start_ms = None
        if end_ms > start_ms:
            self._sentence_pcms.append(_SentencePcmRecord(text=text or "", start_ms=start_ms, end_ms=end_ms))
        return []

    def on_subtitle(self, text: str, payload: Dict[str, Any]) -> List[AlignmentUnit]:
        """Consume a Doubao TTS 2.0 event=364 subtitle frame; return newly mapped live units."""
        span, words = _extract_subtitle_words(payload, max(self.pcm_ms, 1))
        if span is None:
            return []
        s_ms, e_ms = span
        rec = _SubtitleRecord(text=text or "", start_ms=s_ms, end_ms=e_ms, words=words)
        self._subtitles.append(rec)
        units, next_cursor, next_end = self._align_record_monotonic(
            rec.text,
            rec.start_ms,
            rec.end_ms,
            rec.words,
            cursor=self._live_char_cursor,
            prev_end_ms=self._live_prev_end_ms,
            precision="subtitle",
        )
        self._live_char_cursor = next_cursor
        self._live_prev_end_ms = next_end
        return units

    def _locate_span_in_fed(self, norm_text: str, cursor: int) -> Optional[Tuple[int, int]]:
        """Find monotonic [match_start, match_end) in `self._fed_norm_chars[cursor:]`."""
        total = len(self._fed_norm_chars)
        if not norm_text or cursor >= total:
            return None

        sub_len = len(norm_text)
        exact_win_end = min(total, cursor + max(sub_len * 3, 120))
        fed_window = "".join(self._fed_norm_chars[cursor:exact_win_end])

        # 1) Fast exact substring match (earliest occurrence at or after cursor)
        rel = fed_window.find(norm_text)
        if rel >= 0 and rel <= max(48, sub_len):
            m_start = cursor + rel
            return m_start, m_start + sub_len

        # 2) Anchored SequenceMatcher for TN drift (e.g. `2026` vs `二零二六`) or minor drops
        fuzzy_len = min(len(fed_window), max(int(sub_len * 2.2) + 28, 72))
        fuzzy_window = fed_window[:fuzzy_len]
        sm = difflib.SequenceMatcher(None, norm_text, fuzzy_window, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size > 0]
        if not blocks:
            return None

        matched_chars = sum(b.size for b in blocks)
        longest = max(b.size for b in blocks)
        coverage = matched_chars / max(1, sub_len)
        if sub_len <= 3:
            if coverage < 0.65:
                return None
        else:
            if coverage < 0.45 or (longest < 2 and coverage < 0.65):
                return None

        first = blocks[0]
        last = blocks[-1]
        # Avoid false jumps way ahead in the window on tiny partial matches
        est_rel_start = max(0, first.b - first.a)
        if est_rel_start > max(48, sub_len * 2):
            return None
        trailing = sub_len - (last.a + last.size)
        est_rel_end = min(len(fuzzy_window), last.b + last.size + max(0, trailing))
        m_start = cursor + est_rel_start
        m_end = cursor + est_rel_end
        if m_end <= m_start:
            return None
        return m_start, m_end

    def _assign_char_timings(
        self,
        words: Sequence[_WordTiming],
        start_ms: int,
        end_ms: int,
        match_start: int,
        match_end: int,
    ) -> Optional[Tuple[List[int], List[int]]]:
        """Map per-word timings onto every fed char in `[match_start, match_end)`.

        Returns `(char_starts, char_ends)` when real dense word timings cover the span,
        or `None` if word timings are absent/sparse.
        """
        span_len = match_end - match_start
        if span_len <= 0 or not words:
            return None

        w_chars: List[str] = []
        w_starts: List[int] = []
        w_ends: List[int] = []
        for w in words:
            if not w.norm:
                continue
            for ch in w.norm:
                w_chars.append(ch)
                w_starts.append(w.start_ms)
                w_ends.append(w.end_ms)

        if not w_chars or len(w_chars) < span_len * 0.6:
            return None

        word_str = "".join(w_chars)
        fed_slice = "".join(self._fed_norm_chars[match_start:match_end])
        sm = difflib.SequenceMatcher(None, word_str, fed_slice, autojunk=False)
        c_starts: List[int] = [-1] * span_len
        c_ends: List[int] = [-1] * span_len

        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if j1 >= j2:
                continue
            if tag == "equal":
                for offset in range(j2 - j1):
                    c_starts[j1 + offset] = w_starts[i1 + offset]
                    c_ends[j1 + offset] = w_ends[i1 + offset]
            elif tag == "replace" and i1 < i2:
                blk_s = w_starts[i1]
                blk_e = w_ends[i2 - 1]
                for j in range(j1, j2):
                    c_starts[j] = blk_s
                    c_ends[j] = blk_e

        # Fill any unmatched ("insert") fed chars from adjacent measured timings (monotonic)
        for j in range(span_len):
            if c_starts[j] >= 0:
                continue
            prev_e = start_ms
            for k in range(j - 1, -1, -1):
                if c_ends[k] >= 0:
                    prev_e = c_ends[k]
                    break
            next_s = end_ms
            for k in range(j + 1, span_len):
                if c_starts[k] >= 0:
                    next_s = c_starts[k]
                    break
            c_starts[j] = min(prev_e, next_s)
            c_ends[j] = max(prev_e, next_s)

        return c_starts, c_ends

    def _align_record_monotonic(
        self,
        rec_text: str,
        start_ms: int,
        end_ms: int,
        words: Sequence[_WordTiming],
        *,
        cursor: int,
        prev_end_ms: int,
        precision: str,
    ) -> Tuple[List[AlignmentUnit], int, int]:
        if end_ms <= start_ms or not self._fed_chars:
            return [], cursor, prev_end_ms
        norm_sub = _norm_for_match(rec_text)
        if not norm_sub and words:
            norm_sub = "".join(w.norm for w in words)
        if not norm_sub:
            return [], cursor, prev_end_ms

        span = self._locate_span_in_fed(norm_sub, cursor)
        if span is None:
            return [], cursor, prev_end_ms
        match_start, match_end = span

        # Group matched fed chars into contiguous runs per SpeakableSegment (never merges
        # heading + paragraph or two list items into a single highlight unit).
        runs: List[Tuple[int, int, int]] = []  # (seg_pos, r0, r1_inclusive)
        run_seg = self._fed_chars[match_start].seg_pos
        run_start = match_start
        for k in range(match_start + 1, match_end):
            sp = self._fed_chars[k].seg_pos
            if sp != run_seg:
                runs.append((run_seg, run_start, k - 1))
                run_seg = sp
                run_start = k
        runs.append((run_seg, run_start, match_end - 1))

        word_char_timings = self._assign_char_timings(words, start_ms, end_ms, match_start, match_end)

        units: List[AlignmentUnit] = []
        cur_prev_end = prev_end_ms
        if word_char_timings is not None:
            c_starts, c_ends = word_char_timings
            for seg_pos, r0, r1 in runs:
                seg = self.fed_segments[seg_pos]
                raw_s, raw_e = self._compute_run_raw_span(seg_pos, r0, r1)
                u_s = max(cur_prev_end, c_starts[r0 - match_start])
                u_e = max(u_s + 1, c_ends[r1 - match_start])
                cur_prev_end = u_e
                units.append(
                    AlignmentUnit(
                        unit_idx=self._next_unit_idx,
                        seg_idx=self.seg_idx,
                        block_idx=seg.block_idx,
                        para_idx=seg.para_idx,
                        raw_start=raw_s,
                        raw_end=raw_e,
                        start_ms=u_s,
                        end_ms=u_e,
                        precision=precision,
                    )
                )
                self._next_unit_idx += 1
        else:
            # Sparse/sentence-level timing fallback (no dense word timestamps)
            weights = [max(1, r1 - r0 + 1) for _, r0, r1 in runs]
            total_w = sum(weights)
            eff_start = max(cur_prev_end, start_ms)
            eff_end = max(eff_start + 1, end_ms)
            dur = eff_end - eff_start
            t_cur = float(eff_start)
            for idx_run, ((seg_pos, r0, r1), w) in enumerate(zip(runs, weights)):
                seg = self.fed_segments[seg_pos]
                raw_s, raw_e = self._compute_run_raw_span(seg_pos, r0, r1)
                u_s = max(cur_prev_end, int(round(t_cur)))
                u_e = eff_end if idx_run == len(runs) - 1 else int(round(t_cur + dur * (w / total_w)))
                u_e = max(u_s + 1, min(eff_end, u_e))
                t_cur += dur * (w / total_w)
                cur_prev_end = u_e
                units.append(
                    AlignmentUnit(
                        unit_idx=self._next_unit_idx,
                        seg_idx=self.seg_idx,
                        block_idx=seg.block_idx,
                        para_idx=seg.para_idx,
                        raw_start=raw_s,
                        raw_end=raw_e,
                        start_ms=u_s,
                        end_ms=u_e,
                        precision=precision,
                    )
                )
                self._next_unit_idx += 1

        return units, match_end, cur_prev_end

    def _compute_run_raw_span(self, seg_pos: int, r0: int, r1: int) -> Tuple[int, int]:
        seg = self.fed_segments[seg_pos]
        first_c = self._seg_first_char_idx[seg_pos]
        last_c = self._seg_last_char_idx[seg_pos]
        raw_s = seg.raw_start if r0 == first_c else self._fed_chars[r0].raw_start
        if r1 == last_c:
            raw_e = seg.raw_end
        elif r1 + 1 < len(self._fed_chars) and self._fed_chars[r1 + 1].seg_pos == seg_pos:
            # Include trailing punctuation between clause r1 and next clause r1+1 cleanly
            nxt_s = self._fed_chars[r1 + 1].raw_start
            raw_e = nxt_s if nxt_s > self._fed_chars[r1].raw_end else self._fed_chars[r1].raw_end
        else:
            raw_e = self._fed_chars[r1].raw_end
        if raw_e <= raw_s:
            raw_e = raw_s + 1
        return raw_s, raw_e

    def _distribute_interval(
        self,
        seg_indices: List[int],
        start_ms: int,
        end_ms: int,
        *,
        precision: str,
    ) -> List[AlignmentUnit]:
        if not seg_indices or end_ms <= start_ms:
            return []
        weights = [max(1, len(_norm_for_match(self.fed_segments[i].spoken_text))) for i in seg_indices]
        total_w = sum(weights)
        dur = end_ms - start_ms
        units: List[AlignmentUnit] = []
        cursor_ms = float(start_ms)
        for pos, (s_idx, w) in enumerate(zip(seg_indices, weights)):
            seg = self.fed_segments[s_idx]
            u_start = int(round(cursor_ms))
            u_end = end_ms if pos == len(seg_indices) - 1 else int(round(cursor_ms + dur * (w / total_w)))
            u_end = max(u_start + 1, min(end_ms, u_end)) if end_ms > u_start else u_start
            cursor_ms += dur * (w / total_w)
            units.append(
                AlignmentUnit(
                    unit_idx=self._next_unit_idx,
                    seg_idx=self.seg_idx,
                    block_idx=seg.block_idx,
                    para_idx=seg.para_idx,
                    raw_start=seg.raw_start,
                    raw_end=seg.raw_end,
                    start_ms=u_start,
                    end_ms=u_end,
                    precision=precision,
                )
            )
            self._next_unit_idx += 1
        return units

    def finalize(self, *, unit_idx_offset: int = 0) -> Tuple[List[AlignmentUnit], str]:
        """Build final ordered AlignmentUnits for this session and return (units, precision)."""
        duration_ms = self.pcm_ms
        if not self.fed_segments or duration_ms <= 0:
            return [], "none"

        self._next_unit_idx = unit_idx_offset

        # Level 1: Doubao TTS 2.0 TTSSubtitle (event=364) with word-level monotonic aligner
        if self._subtitles:
            units: List[AlignmentUnit] = []
            cursor = 0
            prev_end = 0
            for rec in self._subtitles:
                r_units, cursor, prev_end = self._align_record_monotonic(
                    rec.text,
                    rec.start_ms,
                    rec.end_ms,
                    rec.words,
                    cursor=cursor,
                    prev_end_ms=prev_end,
                    precision="subtitle",
                )
                units.extend(r_units)
            if units:
                return units, "subtitle"

        # Level 2: TTSSentenceStart(350) / TTSSentenceEnd(351) + PCM byte clock
        if self._sentence_pcms:
            units_pcm: List[AlignmentUnit] = []
            cursor = 0
            prev_end = 0
            has_text = any(_norm_for_match(r.text) for r in self._sentence_pcms)
            if has_text:
                for rec in self._sentence_pcms:
                    r_units, cursor, prev_end = self._align_record_monotonic(
                        rec.text,
                        rec.start_ms,
                        rec.end_ms,
                        [],
                        cursor=cursor,
                        prev_end_ms=prev_end,
                        precision="sentence_pcm",
                    )
                    units_pcm.extend(r_units)
            if not units_pcm:
                t0 = max(0, min(self._sentence_pcms[0].start_ms, duration_ms))
                t1 = max(t0, min(self._sentence_pcms[-1].end_ms, duration_ms))
                if t1 > t0:
                    units_pcm = self._distribute_interval(
                        list(range(len(self.fed_segments))), t0, t1, precision="sentence_pcm",
                    )
            if units_pcm:
                return units_pcm, "sentence_pcm"

        # Level 3: Whole-burst character-proportional fallback
        all_indices = list(range(len(self.fed_segments)))
        units_approx = self._distribute_interval(all_indices, 0, duration_ms, precision="burst_approx")
        return units_approx, "burst_approx"


def build_alignment_manifest(
    *,
    blocks: Sequence[str],
    speaker: str,
    speech_rate: int,
    segment_durations_ms: Sequence[int],
    units: Sequence[AlignmentUnit],
    precision: str,
) -> Dict[str, Any]:
    """Assemble the canonical JSON alignment manifest shared across all clients."""
    return {
        "v": ALIGNMENT_VERSION,
        "normalizer_v": NORMALIZER_VERSION,
        "text_sha256": compute_text_sha256(blocks),
        "speaker": speaker,
        "speech_rate": int(speech_rate),
        "precision": precision,
        "total_duration_ms": int(sum(max(0, int(d)) for d in segment_durations_ms)),
        "segments": [
            {"idx": idx, "duration_ms": max(0, int(dur))}
            for idx, dur in enumerate(segment_durations_ms)
        ],
        "units": [u.to_dict() for u in units],
    }


def merge_precisions(precisions: Sequence[str]) -> str:
    """Summarize overall precision across multiple bursts/sessions honestly."""
    valid = [p for p in precisions if p and p != "none"]
    if not valid:
        return "none"
    if all(p == "subtitle" for p in valid):
        return "subtitle"
    if any(p in ("subtitle", "sentence_pcm") for p in valid) and all(p != "burst_approx" for p in valid):
        return "sentence_pcm"
    return "burst_approx"
