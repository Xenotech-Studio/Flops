"""
Native 技能加载器

server 启动时扫 native_skills/ 目录，把每个技能（SKILL.md）加载到内存 map。
所有用户共享同一份内容，不存 Redis。

Native skills 优先级规则（server 端）：
- 全局安装（user global）时，slug 与任何 native skill 同名则硬拒绝。
- 本地 executor 安装不受此限制。
- invoke_skill 工具优先查 native，再查 user global。
"""

from __future__ import annotations

import logging
import os
import re
import textwrap
from typing import Any, Dict, List, Optional, Set, Tuple, cast

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover
    _yaml = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# 内存缓存：slug → {slug, skill_md_body, description, is_native, is_pure_prompt}
_native_skills: Dict[str, Dict[str, Any]] = {}

# native_skills/ 目录默认与本文件同级
_DEFAULT_SKILLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native_skills")


# ── 加载 ────────────────────────────────────────────────────────────────────

def load_native_skills(skills_dir: Optional[str] = None) -> int:
    """
    扫描指定目录（默认 native_skills/）并加载到内存。
    在 server startup_event 中调用。返回加载数量。
    """
    global _native_skills
    d = str(skills_dir or _DEFAULT_SKILLS_DIR)
    if not os.path.isdir(d):
        logger.info("native_skills dir not found, skipping: %s", d)
        return 0

    loaded: Dict[str, Dict[str, Any]] = {}
    for name in sorted(os.listdir(d)):
        if name.startswith("."):
            continue
        skill_dir = os.path.join(d, name)
        if not os.path.isdir(skill_dir):
            continue
        md_path = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isfile(md_path):
            logger.debug("native_skill dir %s has no SKILL.md, skipping", name)
            continue
        try:
            with open(md_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError as e:
            logger.warning("native_skill load failed slug=%s err=%s", name, e)
            continue

        slug = name.strip()
        description = _extract_description(content)
        body = _strip_frontmatter(content)

        loaded[slug] = {
            "slug": slug,
            "skill_md_raw": content,       # 含 frontmatter 的原始内容
            "skill_md_body": body,          # 去掉 frontmatter 的正文（供 invoke 注入）
            "description": description,
            "is_native": True,
            "is_pure_prompt": True,         # native skill 必须为纯提示词
            "skills_dir": d,
        }
        logger.info("native_skill loaded slug=%s desc_preview=%s", slug, description[:60])

    _native_skills = loaded
    logger.info("native_skills loaded total=%d from %s", len(loaded), d)
    return len(loaded)


# ── 内部工具函数 ─────────────────────────────────────────────────────────────

_FM_OPEN_RE = re.compile(r"^---[ \t]*(?:\r?\n)")
_FM_CLOSE_RE = re.compile(r"^(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", re.MULTILINE)
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^([>|])([+-]?\d*|\d*[+-]?)(?:[ \t]+#.*)?$")
_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)[ \t]*:(.*)$")


def _split_frontmatter(raw: str) -> Tuple[Optional[str], str]:
    text = (raw or "").lstrip("\ufeff")
    m_open = _FM_OPEN_RE.match(text)
    if not m_open:
        return None, text
    rest = text[m_open.end():]
    m_close = _FM_CLOSE_RE.search(rest)
    if not m_close:
        return None, text
    return rest[:m_close.start()], rest[m_close.end():]


def _extract_description_from_mapping(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    mapping = cast(Dict[Any, Any], data)
    if "description" in mapping:
        val: Any = mapping["description"]
    else:
        val = None
        for k, v in mapping.items():
            if isinstance(k, str) and k.strip().lower() == "description":
                val = v
                break
        else:
            return None
    return val.strip() if isinstance(val, str) else ""


def _isolate_description_snippet(fm_block: str) -> Optional[str]:
    lines = fm_block.splitlines()
    for idx, line in enumerate(lines):
        if line != line.lstrip(" \t"):
            continue
        m = _TOP_LEVEL_KEY_RE.match(line)
        if not m or m.group(1).lower() != "description":
            continue
        collected = [line]
        for nxt in lines[idx + 1:]:
            if nxt.strip() == "" or nxt[0] in (" ", "\t"):
                collected.append(nxt)
            else:
                break
        return "\n".join(collected)
    return None


def _extract_description(raw: str) -> str:
    """从 SKILL.md frontmatter 使用标准安全 YAML 解析（yaml.safe_load）提取 description 字段。"""
    fm_block, _ = _split_frontmatter(raw)
    if fm_block is None:
        return ""
    if _yaml is not None:
        try:
            desc = _extract_description_from_mapping(_yaml.safe_load(fm_block))
            if desc is not None:
                return desc
        except Exception:
            pass
    snippet = _isolate_description_snippet(fm_block)
    if snippet is None:
        return ""
    if _yaml is not None:
        try:
            desc_one = _extract_description_from_mapping(_yaml.safe_load(snippet))
            if desc_one is not None:
                return desc_one
        except Exception:
            pass
    lines = snippet.splitlines()
    _, _, rhs_raw = lines[0].partition(":")
    rhs = rhs_raw.strip()
    cont = lines[1:]
    m_block = _BLOCK_SCALAR_HEADER_RE.match(rhs)
    if m_block:
        style = m_block.group(1)
        body_lines = textwrap.dedent("\n".join(cont)).splitlines()
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        if style == "|":
            return "\n".join(body_lines).strip()
        paragraphs: List[str] = []
        buf: List[str] = []
        for ln in body_lines:
            if not ln.strip():
                if buf:
                    paragraphs.append(" ".join(buf))
                    buf = []
            else:
                buf.append(ln.strip())
        if buf:
            paragraphs.append(" ".join(buf))
        return "\n".join(paragraphs).strip()
    val = " ".join(([rhs] if rhs else []) + [ln.strip() for ln in cont if ln.strip()]).strip() if cont else rhs
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        inner = val[1:-1]
        return (inner.replace("''", "'") if val[0] == "'" else inner).strip()
    return val.strip()


def _strip_frontmatter(raw: str) -> str:
    """去掉 --- frontmatter ---，返回正文。"""
    fm_block, body = _split_frontmatter(raw)
    if fm_block is None:
        return body
    return body.lstrip("\r\n")


# ── 查询接口 ─────────────────────────────────────────────────────────────────

def get_native_skill(slug: str) -> Optional[Dict[str, Any]]:
    """返回完整 native skill 记录，不存在返回 None。"""
    return _native_skills.get(str(slug or "").strip())


def get_native_skill_body(slug: str) -> Optional[str]:
    """只取 skill_md_body（去掉 frontmatter 的正文）。"""
    rec = get_native_skill(slug)
    return rec["skill_md_body"] if rec else None


def list_native_skills() -> List[Dict[str, Any]]:
    """列出所有 native skill 摘要（不含正文）。"""
    return [
        {
            "slug": v["slug"],
            "description": v.get("description", ""),
            "is_native": True,
            "is_pure_prompt": True,
        }
        for v in _native_skills.values()
    ]


def is_native_slug(slug: str) -> bool:
    """判断 slug 是否为 native skill（用于冲突检查）。"""
    return str(slug or "").strip() in _native_skills


def get_all_native_slugs() -> Set[str]:
    """返回全部 native slug 集合。"""
    return set(_native_skills.keys())
