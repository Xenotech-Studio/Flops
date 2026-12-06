"""火山引擎豆包语音合成（TTS）音色目录与用户音色偏好解析。

产品仅向所有用户开放两个固定选项：
- 音色 A：`zh_female_cancan_uranus_bigtts`（知性灿灿 2.0，默认回退音色）
- 音色 B：`zh_male_m191_uranus_bigtts`（云舟 2.0）

偏好存储范围：账号级 `/api/user/layout-preferences`（Redis 键 `user_layout_preferences:{user_id}`，
字段 `tts_speaker`，与 `tts_mixing_mode` 共用同一份跨端用户偏好）。

一致性约束：
- 空偏好与任意历史/未知音色（包括旧 1.0 音色或曾配置的其它 2.0 音色）一律确定回退到音色 A，
  绝不无声保留隐藏音色，保证设置界面展示与实际合成 100% 一致。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple, cast

from infra import redis_clients
from subsystems.tts_system.volc_client import VolcTTSSettings

TTS_SPEECH_RATE_PREF_KEY = "tts_speech_rate"
TTS_SPEAKER_PREF_KEY = "tts_speaker"
_USER_LAYOUT_PREFS_KEY_PREFIX = "user_layout_preferences:"
V2_RESOURCE_ID = "seed-tts-2.0"

VOICE_A_SPEAKER_ID = "zh_female_cancan_uranus_bigtts"  # 知性灿灿 2.0
VOICE_B_SPEAKER_ID = "zh_male_m191_uranus_bigtts"  # 云舟 2.0
DEFAULT_TTS_SPEAKER = VOICE_A_SPEAKER_ID

VOICE_PREVIEW_TEXTS: Dict[str, str] = {
    VOICE_A_SPEAKER_ID: "你好，这是音色 A 的朗读试听效果，切换后下一次朗读会自动生效。",
    VOICE_B_SPEAKER_ID: "你好，这是音色 B 的朗读试听效果，切换后下一次朗读会自动生效。",
}


def get_voice_preview_text(speaker_id: str) -> str:
    """返回指定音色（A 或 B）对应的固定短试听文案。"""
    return VOICE_PREVIEW_TEXTS.get(speaker_id, VOICE_PREVIEW_TEXTS[VOICE_A_SPEAKER_ID])


@dataclass(frozen=True)
class TTSVoice:
    """一条可选的豆包 TTS 音色元信息。"""

    id: str
    name: str
    gender: str  # "female" | "male" | "other"
    language: str
    style: str
    description: str
    resource_id: str = V2_RESOURCE_ID

    def to_dict(self, *, is_default: bool = False) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "gender": self.gender,
            "language": self.language,
            "style": self.style,
            "description": self.description,
            "resource_id": self.resource_id,
            "is_default": is_default,
            "preview_text": get_voice_preview_text(self.id),
        }


SUPPORTED_TTS_VOICES: Tuple[TTSVoice, ...] = (
    TTSVoice(
        id=VOICE_A_SPEAKER_ID,
        name="音色 A",
        gender="female",
        language="zh/en",
        style="",
        description="",
        resource_id=V2_RESOURCE_ID,
    ),
    TTSVoice(
        id=VOICE_B_SPEAKER_ID,
        name="音色 B",
        gender="male",
        language="zh/en",
        style="",
        description="",
        resource_id=V2_RESOURCE_ID,
    ),
)

OFFICIAL_DOUBAO_VOICES: Tuple[TTSVoice, ...] = SUPPORTED_TTS_VOICES

_VALID_SPEAKER_IDS = frozenset(v.id for v in SUPPORTED_TTS_VOICES)


def _resolve_resource_id(base: VolcTTSSettings) -> str:
    """两个开放音色均为豆包 2.0（*_uranus_bigtts），确保实际请求使用 2.0 resource_id。"""
    rid = (base.resource_id or "").strip()
    if "2.0" in rid.lower():
        return rid
    return V2_RESOURCE_ID


def get_available_voices(
    settings: Optional[VolcTTSSettings] = None,
) -> List[TTSVoice]:
    """返回对外开放的唯二朗读音色（音色 A / 音色 B），不注入隐藏音色。"""
    cfg = settings or VolcTTSSettings.from_config()
    resource_id = _resolve_resource_id(cfg)
    return [
        replace(voice, resource_id=resource_id) if voice.resource_id != resource_id else voice
        for voice in SUPPORTED_TTS_VOICES
    ]


def normalize_speaker(raw: Any) -> Optional[str]:
    """校验并归一化音色 ID；仅接受音色 A / B，其余空值或历史/未知音色一律返回 None（回退至音色 A）。"""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or candidate.lower() == "default":
        return None
    return candidate if candidate in _VALID_SPEAKER_IDS else None


def normalize_speech_rate(raw: Any) -> Optional[int]:
    if type(raw) is int and -50 <= raw <= 100:
        return raw
    return None


def _read_user_tts_preferences(user_id: str, redis_client: Any = None) -> Dict[str, Any]:
    uid = str(user_id or "").strip()
    if not uid:
        return {}
    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    if r is None:
        return {}
    try:
        raw = r.get(f"{_USER_LAYOUT_PREFS_KEY_PREFIX}{uid}")
    except Exception:
        return {}
    if not raw:
        return {}
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        loaded = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return cast(Dict[str, Any], loaded)


def read_user_preferred_speaker(
    user_id: str, *, redis_client: Any = None,
) -> Optional[str]:
    prefs = _read_user_tts_preferences(user_id, redis_client)
    return normalize_speaker(prefs.get(TTS_SPEAKER_PREF_KEY))


def resolve_user_tts_settings(
    user_id: str,
    *,
    override_speaker: Any = None,
    override_speech_rate: Optional[int] = None,
    redis_client: Any = None,
    base_settings: Optional[VolcTTSSettings] = None,
) -> VolcTTSSettings:
    """解析一次合成实际应传给火山引擎的 `VolcTTSSettings`。

    优先级：合法请求级 `override_speaker`（仅 A/B）> 用户已保存的合法 `tts_speaker`（仅 A/B）> 音色 A（知性灿灿 2.0）。
    绝不静默沿用 `config.py` 中 A/B 之外的隐藏音色。
    """
    base = base_settings or VolcTTSSettings.from_config()
    resource_id = _resolve_resource_id(base)

    prefs = _read_user_tts_preferences(user_id, redis_client)
    speaker = (
        normalize_speaker(override_speaker)
        or normalize_speaker(prefs.get(TTS_SPEAKER_PREF_KEY))
        or DEFAULT_TTS_SPEAKER
    )
    rate = normalize_speech_rate(override_speech_rate)
    if rate is None:
        rate = normalize_speech_rate(prefs.get(TTS_SPEECH_RATE_PREF_KEY))
    return replace(base, speaker=speaker, resource_id=resource_id, speech_rate=rate or 0)


def build_voices_payload(
    user_id: str,
    *,
    redis_client: Any = None,
    base_settings: Optional[VolcTTSSettings] = None,
) -> Dict[str, Any]:
    """构建 `GET /api/tts/voices` 响应，供 Web / Desktop / Mobile 设置页统一消费。"""
    base = base_settings or VolcTTSSettings.from_config()
    resource_id = _resolve_resource_id(base)
    voices = get_available_voices(base)
    prefs = _read_user_tts_preferences(user_id, redis_client)
    selected = normalize_speaker(prefs.get(TTS_SPEAKER_PREF_KEY))
    rate = normalize_speech_rate(prefs.get(TTS_SPEECH_RATE_PREF_KEY))
    default_speaker = DEFAULT_TTS_SPEAKER
    effective_speaker = selected or default_speaker
    return {
        "engine": "volcengine_doubao",
        "resource_id": resource_id,
        "configured": base.configured,
        "preference_key": TTS_SPEAKER_PREF_KEY,
        "preference_scope": "account",
        "default_speaker": default_speaker,
        "selected_speaker": selected,
        "effective_speaker": effective_speaker,
        "effective_speech_rate": rate or 0,
        "voices": [v.to_dict(is_default=(v.id == default_speaker)) for v in voices],
    }
