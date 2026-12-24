"""Unit & integration tests for structured slash-skill selection, encryption, admission,
and deterministic pre-LLM invocation in FlopsRunner."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

from agent.conversation_system.message_crypto import (
    SLASH_SKILL,
    SLASH_SKILL_CIPHERTEXT,
    SLASH_SKILL_DECRYPTION_ERROR,
    decrypt_message_for_use,
    encrypt_message_for_storage,
    merge_preexisting_ciphertext,
)
from agent.tools.slash_skill import (
    SLASH_SKILL_METADATA_KEY,
    build_slash_skill_programmatic_tool_calls,
    extract_slash_skill_args_from_content,
    extract_trailing_unanswered_slash_skill,
    normalize_slash_skill_payload,
    skill_dir_relative_from_md_path,
)


def test_normalize_slash_skill_payload_valid_and_invalid():
    spec, err = normalize_slash_skill_payload({
        "slug": "mineru",
        "source": "local",
        "device_id": "dev_mac_1",
        "device_name_snapshot": "Steven Mac",
        "skill_md_relative": ".flops/skills/mineru/SKILL.md",
    })
    assert err is None
    assert spec == {
        "version": 1,
        "slug": "mineru",
        "source": "local",
        "device_id": "dev_mac_1",
        "device_name_snapshot": "Steven Mac",
        "skill_md_relative": ".flops/skills/mineru/SKILL.md",
    }

    cloud, err = normalize_slash_skill_payload({
        "slug": "weather",
        "source": "global",
        "device_id": "should_be_stripped",
    })
    assert err is None
    assert cloud == {"version": 1, "slug": "weather", "source": "global"}

    native, err = normalize_slash_skill_payload({"slug": "paper-digest", "source": "native"})
    assert err is None
    assert native == {"version": 1, "slug": "paper-digest", "source": "native"}

    assert normalize_slash_skill_payload(None) == (None, None)
    assert normalize_slash_skill_payload({"slug": "mineru", "source": "local"})[1] is not None
    assert normalize_slash_skill_payload({"slug": "../evil", "source": "local", "device_id": "d1"})[1] is not None
    assert normalize_slash_skill_payload({"slug": "ok", "source": "unknown"})[1] is not None


def test_skill_dir_relative_from_md_path():
    assert skill_dir_relative_from_md_path(".flops/skills/mineru/SKILL.md") == ".flops/skills/mineru"
    assert skill_dir_relative_from_md_path("skills/weather/SKILL.md") == "skills/weather"
    assert skill_dir_relative_from_md_path(".flops/skills/spotkit") == ".flops/skills/spotkit"
    assert skill_dir_relative_from_md_path("../.flops/skills/evil/SKILL.md") == ""
    assert skill_dir_relative_from_md_path("other/mineru/SKILL.md") == ""


def test_extract_args_and_trailing_unanswered_slash_skill():
    assert extract_slash_skill_args_from_content("/mineru\n解析这份 PDF", "mineru") == "解析这份 PDF"
    assert extract_slash_skill_args_from_content(
        [{"type": "text", "text": "/mineru 重点抽表格"}], "mineru"
    ) == "重点抽表格"

    messages: List[Dict[str, Any]] = [
        {"role": "user", "content": "/old\nhello", "metadata": {SLASH_SKILL_METADATA_KEY: {"slug": "old", "source": "local", "device_id": "d0"}}},
        {"role": "assistant", "content": "done"},
        {
            "role": "user",
            "_msg_id": "m_latest",
            "content": "/mineru\n请解析这个文档",
            "metadata": {
                SLASH_SKILL_METADATA_KEY: {
                    "version": 1,
                    "slug": "mineru",
                    "source": "local",
                    "device_id": "dev_mac_1",
                    "skill_md_relative": ".flops/skills/mineru/SKILL.md",
                }
            },
        },
        {"role": "user", "isMeta": True, "content": "meta context"},
    ]
    spec, anchor, args_text = extract_trailing_unanswered_slash_skill(messages)
    assert spec is not None
    assert spec["slug"] == "mineru"
    assert spec["device_id"] == "dev_mac_1"
    assert anchor == "m_latest"
    assert args_text == "请解析这个文档"

    # Once an assistant turn exists after it, extraction stops (idempotent!)
    messages.append({"role": "assistant", "content": None, "tool_calls": []})
    assert extract_trailing_unanswered_slash_skill(messages) == (None, None, "")

    # Legacy plain /slug without metadata.slash_skill yields None (no behavior change)
    legacy = [{"role": "user", "content": "/paper-digest\nhello", "metadata": {}}]
    assert extract_trailing_unanswered_slash_skill(legacy) == (None, None, "")

    # Undecrypted encrypted message with only ciphertext yields None safely
    encrypted_only = [{"role": "user", "content": "[encrypted]", "metadata": {SLASH_SKILL_CIPHERTEXT: "abc"}}]
    assert extract_trailing_unanswered_slash_skill(encrypted_only) == (None, None, "")


def test_build_programmatic_tool_calls_local_vs_cloud_and_duplicate_slug():
    # Multi-device same-name skill: picks exact device_id and opens required packages
    tcs_mac = build_slash_skill_programmatic_tool_calls(
        {
            "slug": "mineru",
            "source": "local",
            "device_id": "dev_mac_1",
            "skill_md_relative": ".flops/skills/mineru/SKILL.md",
        },
        args_text="转 markdown",
        opened_packages=[],
        extra_open_packages=["/tools/flowdoc"],
    )
    assert [tc["function"]["name"] for tc in tcs_mac] == [
        "open_tool_packages",
        "invoke_skill_on_executor",
        "open_tool_packages",
    ]
    assert json.loads(tcs_mac[0]["function"]["arguments"]) == {
        "package_paths": ["/tools/skills", "/tools/flowdoc"]
    }
    assert json.loads(tcs_mac[1]["function"]["arguments"]) == {
        "skill_slug": "mineru",
        "device_id": "dev_mac_1",
        "skills_relative_path": ".flops/skills/mineru",
        "args": "转 markdown",
    }
    assert json.loads(tcs_mac[2]["function"]["arguments"]) == {
        "package_paths": ["/tools/on_executor/basic"]
    }

    # Same slug on Windows device routes strictly to dev_win_2
    tcs_win = build_slash_skill_programmatic_tool_calls(
        {"slug": "mineru", "source": "local", "device_id": "dev_win_2"},
        opened_packages=["/tools/skills", "/tools/on_executor/basic"],
    )
    assert len(tcs_win) == 1
    assert tcs_win[0]["function"]["name"] == "invoke_skill_on_executor"
    assert json.loads(tcs_win[0]["function"]["arguments"]) == {
        "skill_slug": "mineru",
        "device_id": "dev_win_2",
    }

    # Same slug as cloud/global skill routes strictly to invoke_skill (NOT executor!)
    tcs_cloud = build_slash_skill_programmatic_tool_calls(
        {"slug": "weather", "source": "global"},
        args_text="深圳天气",
        opened_packages=["/tools/skills"],
    )
    assert len(tcs_cloud) == 1
    assert tcs_cloud[0]["function"]["name"] == "invoke_skill"
    assert json.loads(tcs_cloud[0]["function"]["arguments"]) == {
        "skill_slug": "weather",
        "args": "深圳天气",
    }


def test_slash_skill_message_crypto_roundtrip_fail_closed_and_ratchet():
    key = bytes(range(32))
    wrong_key = bytes(range(32, 64))
    spec = {
        "version": 1,
        "slug": "mineru",
        "source": "local",
        "device_id": "dev_mac_1",
        "device_name_snapshot": "Steven的主MacBookPro",
    }
    msg = {
        "role": "user",
        "content": "/mineru\n帮我解析",
        "metadata": {SLASH_SKILL: spec},
    }

    # Fail-closed: plaintext slash_skill without k_conv must raise
    with pytest.raises(ValueError, match="K_conv is required"):
        encrypt_message_for_storage(msg, None)

    stored = encrypt_message_for_storage(msg, key)
    assert SLASH_SKILL not in stored["metadata"]
    assert SLASH_SKILL_CIPHERTEXT in stored["metadata"]
    assert "Steven的主MacBookPro" not in json.dumps(stored, ensure_ascii=False)

    # Decrypt with right key restores exact payload
    plain = decrypt_message_for_use(stored, key)
    assert plain["metadata"][SLASH_SKILL] == spec
    assert SLASH_SKILL_CIPHERTEXT not in plain["metadata"]
    assert SLASH_SKILL_DECRYPTION_ERROR not in plain["metadata"]

    # Wrong key fails closed & preserves ciphertext
    bad = decrypt_message_for_use(stored, wrong_key)
    assert SLASH_SKILL not in bad["metadata"]
    assert bad["metadata"][SLASH_SKILL_DECRYPTION_ERROR] == "decrypt_failed"
    assert bad["metadata"][SLASH_SKILL_CIPHERTEXT] == stored["metadata"][SLASH_SKILL_CIPHERTEXT]

    # Ratchet protection preserves existing ciphertext when save omits slash_skill
    merged = merge_preexisting_ciphertext({"role": "user", "metadata": {}}, stored)
    assert merged["metadata"][SLASH_SKILL_CIPHERTEXT] == stored["metadata"][SLASH_SKILL_CIPHERTEXT]


def test_runner_plan_slash_skill_step_dispatches_and_is_idempotent():
    from agent.conversation_system.flops_runner import FlopsRunner

    runner = FlopsRunner.__new__(FlopsRunner)
    runner.resume_user_interaction = False
    runner.chat_run_id = "run_test_1"
    runner.request_id = "req_1"
    runner.request_start_time = 0.0
    runner.step = 0
    runner.llm_call_identity = None
    runner.last_call_meta = None
    runner.assistant_msg = None
    runner.tool_message_content = ""
    runner.resume_dispatch_only_this_step = False
    runner._slash_skill_step_active = False
    runner._slash_skill_started_at = None
    runner._slash_skill_attempted_anchors = set()
    runner._ref_auto_open_attempted_anchors = set()
    runner.session = SimpleNamespace(opened_packages=[], overlay_packages=[])
    runner.chat_messages = [
        {
            "role": "user",
            "_msg_id": "u1",
            "content": "/mineru\n解析 PDF",
            "metadata": {
                SLASH_SKILL_METADATA_KEY: {
                    "version": 1,
                    "slug": "mineru",
                    "source": "local",
                    "device_id": "dev_92e580e3ec0c4ea7aefb2e0fed8e31e4",
                    "device_name_snapshot": "Steven的主MacBookPro",
                    "skill_md_relative": ".flops/skills/mineru/SKILL.md",
                }
            },
        }
    ]

    plan = runner._plan_slash_skill_step()
    assert plan is not None
    assert runner._slash_skill_step_active is True
    assert runner.resume_dispatch_only_this_step is True
    assert len(runner.chat_messages) == 2
    asst = runner.chat_messages[-1]
    assert asst["role"] == "assistant"
    fn_names = [tc["function"]["name"] for tc in asst["tool_calls"]]
    assert fn_names == ["open_tool_packages", "invoke_skill_on_executor", "open_tool_packages"]
    invoke_args = json.loads(asst["tool_calls"][1]["function"]["arguments"])
    assert invoke_args["skill_slug"] == "mineru"
    assert invoke_args["device_id"] == "dev_92e580e3ec0c4ea7aefb2e0fed8e31e4"
    assert invoke_args["skills_relative_path"] == ".flops/skills/mineru"
    assert invoke_args["args"] == "解析 PDF"

    # Next step after synthetic assistant turn must NOT loop -> returns None so LLM runs
    assert runner._plan_slash_skill_step() is None


def test_server_admission_online_offline_unauthorized_and_idempotent_replay(monkeypatch):
    import server
    from fastapi import HTTPException

    devices_map = {
        "dev_mac": {
            "device_id": "dev_mac",
            "device_name": "Steven的主MacBookPro",
            "online": True,
            "workspace_skills": [
                {"skill_slug": "mineru", "skill_md_relative": ".flops/skills/mineru/SKILL.md"},
            ],
        },
        "dev_win": {
            "device_id": "dev_win",
            "device_name": "Windows-XENO-PC",
            "online": True,
            "workspace_skills": [
                {"skill_slug": "mineru", "skill_md_relative": "skills/mineru/SKILL.md"},
            ],
        },
        "dev_offline": {
            "device_id": "dev_offline",
            "device_name": "Windows-STEVEN-PC",
            "online": False,
            "workspace_skills": [
                {"skill_slug": "nuwa-skill", "skill_md_relative": ".flops/skills/nuwa-skill/SKILL.md"},
            ],
        },
    }
    monkeypatch.setattr(server, "_load_accessible_device_record", lambda uid, did: devices_map.get(did))

    # 1. Online device with multi-device duplicate slug picks exact device & backfills skill_md_relative
    spec_win = server._resolve_slash_skill_at_admission(
        {"slash_skill": {"slug": "mineru", "source": "local", "device_id": "dev_win"}},
        "steven",
    )
    assert spec_win is not None
    assert spec_win["device_id"] == "dev_win"
    assert spec_win["device_name_snapshot"] == "Windows-XENO-PC"
    assert spec_win["skill_md_relative"] == "skills/mineru/SKILL.md"

    # 2. Offline device fails fast with HTTP 409 + machine code header
    with pytest.raises(HTTPException) as exc_off:
        server._resolve_slash_skill_at_admission(
            {"slash_skill": {"slug": "nuwa-skill", "source": "local", "device_id": "dev_offline"}},
            "steven",
        )
    assert exc_off.value.status_code == 409
    assert exc_off.value.headers["X-Flops-Error-Code"] == "slash_skill_device_offline"
    assert "离线" in str(exc_off.value.detail)

    # 3. Unauthorized / missing device fails fast with HTTP 403
    with pytest.raises(HTTPException) as exc_unauth:
        server._resolve_slash_skill_at_admission(
            {"slash_skill": {"slug": "mineru", "source": "local", "device_id": "dev_stranger"}},
            "steven",
        )
    assert exc_unauth.value.status_code == 403
    assert exc_unauth.value.headers["X-Flops-Error-Code"] == "slash_skill_device_unauthorized"

    # 4. Idempotent replay skips mutable live online check
    spec_replay = server._resolve_slash_skill_at_admission(
        {"slash_skill": {"slug": "nuwa-skill", "source": "local", "device_id": "dev_offline"}},
        "steven",
        check_live_online=False,
    )
    assert spec_replay is not None and spec_replay["device_id"] == "dev_offline"

    # 5. Cloud skill succeeds regardless of devices
    spec_cloud = server._resolve_slash_skill_at_admission(
        {"slash_skill": {"slug": "paper-digest", "source": "native"}},
        "steven",
    )
    assert spec_cloud == {"version": 1, "slug": "paper-digest", "source": "native"}
