"""Bounded final-answer projection. Pure data in/out: no keys, IO or model calls."""
from __future__ import annotations

import re
from typing import Any, cast

MAX_RESULT_CHARS = 4000
_MARKER = '\n\n[excerpt：中间或超长段落已省略；按 run_id 读取完整结果]\n\n'
_DEFINITION = re.compile(r'^\s*\[([^\]]+)\]:\s*\S+.*$', re.MULTILINE)
_REFERENCE = re.compile(r'\[([^\]]+)\](?!\()')


def project_completed_result(messages: list[dict[str, Any]], *, status: str,
                             max_chars: int = MAX_RESULT_CHARS) -> dict[str, Any]:
    """Select the terminal assistant, never a tool/reasoning/log or earlier turn.

    Rich paragraphs and reference definitions are indivisible. This intentionally
    omits an oversized paragraph instead of severing a claim from its citation.
    Offsets are Python Unicode codepoints in the selected message's text.
    """
    assistants = [m for m in messages if m.get('role') == 'assistant' and not m.get('isMeta')]
    final = assistants[-1] if assistants else {}
    text = ''
    if final and not final.get('tool_calls') and final.get('phase') != 'commentary':
        content = final.get('content')
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = '\n'.join(str(cast(dict[str, Any], b).get('text') or '') for b in cast(list[Any], content)
                             if isinstance(b, dict) and cast(dict[str, Any], b).get('type') in ('text', 'output_text'))
    result: dict[str, Any] = {'state': 'no_final', 'text': '', 'original_chars': len(text),
        'returned_chars': 0, 'spans': [], 'message_id': final.get('_msg_id'), 'omitted_chars': len(text)}
    if not text.strip():
        return result
    if len(text) <= max_chars:
        result.update(state='full' if status == 'completed' else 'partial', text=text,
                      returned_chars=len(text), spans=[[0, len(text)]], omitted_chars=0)
        return result
    definitions = {m.group(1): m.group(0) for m in _DEFINITION.finditer(text)}
    # Keep fences/table rows together by using blank-line paragraphs, and skip
    # unbalanced fenced fragments rather than publishing a broken code block.
    units: list[tuple[int, int, str]] = []
    for m in re.finditer(r'\S[\s\S]*?(?=\n\s*\n|\Z)', text):
        paragraph = m.group()
        if len(paragraph) > max_chars and not re.search(r'https?://|[\[\]`|~]', paragraph):
            # Plain oversized prose still yields a useful bounded excerpt. Rich
            # paragraphs remain atomic so claims never lose adjacent citations.
            width = max(1, (max_chars - len(_MARKER)) // 2 - 4)
            for offset in range(0, len(paragraph), width):
                piece = paragraph[offset:offset+width]
                units.append((m.start()+offset, m.start()+offset+len(piece), piece))
        else:
            units.append((m.start(), m.end(), paragraph))
    selected: list[tuple[int, int, str]] = []
    used_defs: dict[str, str] = {}
    available = max(0, max_chars - len(_MARKER))
    order = [i for pair in zip(range(len(units)), reversed(range(len(units)))) for i in pair]
    for i in dict.fromkeys(order):
        if len(selected) >= 32:  # Bound span metadata as well as answer characters.
            break
        start, end, paragraph = units[i]
        if paragraph.count('```') % 2 or paragraph.count('~~~') % 2:
            continue
        refs = {ref for ref in _REFERENCE.findall(paragraph) if ref in definitions}
        required = {**used_defs, **{ref: definitions[ref] for ref in refs}}
        candidate = sorted([*selected, (start, end, paragraph)])
        body = '\n\n'.join(u[2] for u in candidate)
        appendix = '\n'.join(v for v in required.values() if v not in body)
        if len(body) + (len(appendix) + 2 if appendix else 0) <= available:
            selected, used_defs = candidate, required
    body = '\n\n'.join(u[2] for u in selected)
    appendix = '\n'.join(v for v in used_defs.values() if v not in body)
    projected = body + _MARKER + (appendix if appendix else '')
    spans = [[a, b] for a, b, _ in selected]
    for definition in used_defs.values():
        if definition not in body:
            start = text.index(definition)
            spans.append([start, start + len(definition)])
    result.update(state='excerpt' if status == 'completed' else 'partial', text=projected,
                  returned_chars=len(projected), spans=spans,
                  omitted_chars=len(text) - sum(b-a for a, b in spans))
    return result
