"""Tests for backend native SKILL.md YAML frontmatter description & body extraction."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

from agent.skill_system import native


def test_native_extract_description_all_yaml_scalar_styles():
    assert native._extract_description(
        "---\nname: s1\ndescription: >\n  Line one\n  line two\n---\n# Body\n"
    ) == "Line one line two"

    assert native._extract_description(
        "---\nname: s2\ndescription: |-\n  First\n  Second\n---\n# Body\n"
    ) == "First\nSecond"

    assert native._extract_description(
        "---\nname: s3\ndescription: Plain line one\n  plain line two\n---\n"
    ) == "Plain line one plain line two"

    assert native._extract_description(
        "---\ndescription: 'It''s single quoted'\n---\n"
    ) == "It's single quoted"

    assert native._extract_description(
        '---\ndescription: "Double \\"quoted\\" text"\n---\n'
    ) == 'Double "quoted" text'

    assert native._extract_description(
        "---\ndescription: 简单单行描述\n---\n"
    ) == "简单单行描述"

    body = native._strip_frontmatter(
        "---\ndescription: |\n  A\n  ---\n  B\n---\n# Real Body\n"
    )
    assert body.strip() == "# Real Body"


def test_builtin_native_skills_still_load_cleanly():
    count = native.load_native_skills()
    assert count >= 2
    slugs = {s["slug"]: s["description"] for s in native.list_native_skills()}
    assert "paper-digest" in slugs and slugs["paper-digest"]
    assert "writing-coach" in slugs and slugs["writing-coach"]
