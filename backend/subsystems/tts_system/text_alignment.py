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


def _extract_subtitle_time_ms(payload: Dict[str, Any], duration_ms: int) -> Optional[Tuple[int, int]]:
    """Extract (start_ms, end_ms) from a Doubao TTS 2.0 event=364 TTSSubtitle payload."""
    raw_words = payload.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        return None
    words = cast(List[Any], raw_words)
    starts: List[float] = []
    ends: List[float] = []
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
                starts.append(float(st))
                ends.append(float(et))
    if not starts or not ends:
        return None
    # Doubao 2.0 TTSSubtitle uses seconds (float). Guard in case an upstream variant uses ms.
    raw_start = min(starts)
    raw_end = max(ends)
    if duration_ms > 0 and raw_end > (duration_ms / 1000.0) * 10.0 and raw_end <= duration_ms * 1.5:
        s_ms = int(round(raw_start))
        e_ms = int(round(raw_end))
    else:
        s_ms = int(round(raw_start * 1000.0))
        e_ms = int(round(raw_end * 1000.0))
    if duration_ms > 0:
        s_ms = max(0, min(s_ms, duration_ms))
        e_ms = max(s_ms, min(e_ms, duration_ms))
    if e_ms <= s_ms:
        return None
    return s_ms, e_ms


@dataclass
class _SubtitleRecord:
    text: str
    start_ms: int
    end_ms: int


@dataclass
class _SentencePcmRecord:
    text: str
    start_ms: int
    end_ms: int


class SessionAlignmentTracker:
    """Tracks one TTS session (one burst / MP3 segment) and builds aligned units.

    Supports both:
    - Incremental live cue generation (emitting sync units as `TTSSubtitle` / `TTSSentenceEnd` arrive)
    - Finalization at session end with graceful fallback (`subtitle` -> `sentence_pcm` -> `burst_approx`)
    """

    def __init__(self, seg_idx: int, sample_rate: int = 24000) -> None:
        self.seg_idx = seg_idx
        self.sample_rate = max(1, int(sample_rate))
        self.pcm_bytes = 0
        self.fed_segments: List[SpeakableSegment] = []
        self._cur_sentence_start_ms: Optional[int] = None
        self._subtitles: List[_SubtitleRecord] = []
        self._sentence_pcms: List[_SentencePcmRecord] = []
        self._live_cursor = 0
        self._next_unit_idx = 0

    @property
    def pcm_ms(self) -> int:
        return int(round(self.pcm_bytes / (self.sample_rate * 2) * 1000.0))

    def record_fed(self, seg: SpeakableSegment) -> None:
        self.fed_segments.append(seg)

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
        span = _extract_subtitle_time_ms(payload, max(self.pcm_ms, 1))
        if span is None:
            return []
        s_ms, e_ms = span
        self._subtitles.append(_SubtitleRecord(text=text or "", start_ms=s_ms, end_ms=e_ms))
        return self._match_live_subtitle(text or "", s_ms, e_ms)

    def _match_live_subtitle(self, sub_text: str, start_ms: int, end_ms: int) -> List[AlignmentUnit]:
        """Best-effort incremental match for streaming `speak_sync` frames."""
        if not self.fed_segments or self._live_cursor >= len(self.fed_segments):
            return []
        norm_sub = _norm_for_match(sub_text)
        if not norm_sub:
            return []

        # Try matching 1..N consecutive fed segments starting near _live_cursor.
        matched_indices: List[int] = []
        acc = ""
        search_start = self._live_cursor
        # Small lookahead (up to 3 segments) in case a tiny punctuation/symbol segment was skipped by TTS.
        for probe in range(search_start, min(len(self.fed_segments), search_start + 4)):
            cand = _norm_for_match(self.fed_segments[probe].spoken_text)
            if not cand:
                continue
            if cand in norm_sub or norm_sub in cand or (len(cand) >= 2 and norm_sub.startswith(cand[:2])):
                search_start = probe
                break

        for idx in range(search_start, len(self.fed_segments)):
            cand = _norm_for_match(self.fed_segments[idx].spoken_text)
            if not cand:
                continue
            if not matched_indices:
                matched_indices.append(idx)
                acc = cand
                if len(acc) >= len(norm_sub) * 0.85:
                    break
            else:
                if len(acc) + len(cand) <= len(norm_sub) * 1.25 and (cand in norm_sub or norm_sub.endswith(cand[-2:])):
                    matched_indices.append(idx)
                    acc += cand
                    if len(acc) >= len(norm_sub) * 0.9:
                        break
                else:
                    break

        if not matched_indices:
            return []
        self._live_cursor = matched_indices[-1] + 1
        return self._distribute_interval(matched_indices, start_ms, end_ms, precision="subtitle")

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

        # Level 1: Doubao TTS 2.0 TTSSubtitle (event=364)
        if self._subtitles:
            units = self._align_records_to_segments(self._subtitles, precision="subtitle", duration_ms=duration_ms)
            if units:
                return units, "subtitle"

        # Level 2: TTSSentenceStart(350) / TTSSentenceEnd(351) + PCM byte clock
        if self._sentence_pcms:
            units = self._align_records_to_segments(self._sentence_pcms, precision="sentence_pcm", duration_ms=duration_ms)
            if units:
                return units, "sentence_pcm"

        # Level 3: Whole-burst character-proportional fallback
        all_indices = list(range(len(self.fed_segments)))
        units = self._distribute_interval(all_indices, 0, duration_ms, precision="burst_approx")
        return units, "burst_approx"

    def _align_records_to_segments(
        self,
        records: Sequence[Any],
        *,
        precision: str,
        duration_ms: int,
    ) -> List[AlignmentUnit]:
        """Align a chronological sequence of timed text records onto `self.fed_segments`."""
        n_segs = len(self.fed_segments)
        if n_segs == 0 or not records:
            return []

        # Build cumulative character positions for fed segments (normalized)
        seg_norms = [_norm_for_match(s.spoken_text) for s in self.fed_segments]
        seg_lens = [max(1, len(x)) for x in seg_norms]
        total_seg_chars = sum(seg_lens)
        if total_seg_chars <= 0:
            return []

        # Build timed anchor intervals along normalized spoken character axis
        rec_norms = [_norm_for_match(getattr(r, "text", "")) for r in records]
        rec_lens = [len(x) for x in rec_norms]
        total_rec_chars = sum(rec_lens)

        # If record texts are mostly empty or severely mismatched in count, map proportionally by record count/time.
        units: List[AlignmentUnit] = []
        if total_rec_chars == 0:
            t0 = max(0, min(int(records[0].start_ms), duration_ms))
            t1 = max(t0, min(int(records[-1].end_ms), duration_ms))
            if t1 <= t0:
                return []
            return self._distribute_interval(list(range(n_segs)), t0, t1, precision=precision)

        # Sequential greedy alignment: partition fed_segments across records using cumulative normalized length ratio.
        seg_cursor = 0
        rec_char_acc = 0
        seg_char_acc = 0
        for r_idx, rec in enumerate(records):
            r_start = max(0, min(int(rec.start_ms), duration_ms))
            r_end = max(r_start, min(int(rec.end_ms), duration_ms))
            rec_char_acc += max(1, rec_lens[r_idx])
            if seg_cursor >= n_segs:
                # Extra subtitle split within the last segment: expand last unit's end_ms cleanly.
                if units and r_end > units[-1].end_ms:
                    units[-1].end_ms = r_end
                continue

            if r_idx == len(records) - 1:
                assigned = list(range(seg_cursor, n_segs))
                seg_cursor = n_segs
            else:
                target_ratio = rec_char_acc / max(1, total_rec_chars)
                target_seg_chars = target_ratio * total_seg_chars
                assigned: List[int] = []
                while seg_cursor < n_segs:
                    next_acc = seg_char_acc + seg_lens[seg_cursor]
                    if not assigned:
                        # Always check if this record is a sub-part of a longer fed segment
                        if next_acc > target_seg_chars * 1.45 and r_idx + 1 < len(records):
                            break
                        assigned.append(seg_cursor)
                        seg_char_acc = next_acc
                        seg_cursor += 1
                    else:
                        if abs(next_acc - target_seg_chars) < abs(seg_char_acc - target_seg_chars):
                            assigned.append(seg_cursor)
                            seg_char_acc = next_acc
                            seg_cursor += 1
                        else:
                            break
                if not assigned:
                    # Multiple subtitles inside one fed_segment: attach to current segment and extend on next record
                    seg = self.fed_segments[seg_cursor]
                    if units and units[-1].block_idx == seg.block_idx and units[-1].raw_start == seg.raw_start and units[-1].raw_end == seg.raw_end:
                        units[-1].end_ms = max(units[-1].end_ms, r_end)
                    else:
                        units.append(
                            AlignmentUnit(
                                unit_idx=self._next_unit_idx,
                                seg_idx=self.seg_idx,
                                block_idx=seg.block_idx,
                                para_idx=seg.para_idx,
                                raw_start=seg.raw_start,
                                raw_end=seg.raw_end,
                                start_ms=r_start,
                                end_ms=max(r_start + 1, r_end),
                                precision=precision,
                            )
                        )
                        self._next_unit_idx += 1
                    continue

            units.extend(self._distribute_interval(assigned, r_start, r_end, precision=precision))

        # Ensure monotonic non-overlapping times within this segment
        prev_end = 0
        for u in units:
            if u.start_ms < prev_end:
                u.start_ms = prev_end
            if u.end_ms < u.start_ms:
                u.end_ms = u.start_ms
            prev_end = u.end_ms
        return units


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
