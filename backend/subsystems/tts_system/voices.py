"""火山引擎豆包语音合成（TTS）官方音色目录与用户音色偏好解析。

偏好存储范围：账号级 `/api/user/layout-preferences`（Redis 键 `user_layout_preferences:{user_id}`，
字段 `tts_speaker`，与 `tts_mixing_mode` 共用同一份跨端用户偏好）。原因：
- 实时朗读合成由服务端 `RunTtsSynthesizer` 按 `(user_id, conversation_id, run_id)` 驱动并落库单份音频，
  服务端需要直接按 `user_id` 决定送往火山引擎的 `req_params.speaker`；
- 与设备级开关（每台设备决定本机是否播报）正交，复用现有账号偏好无需新增存储表或键空间。

目录说明：
- 火山引擎豆包语音合成大模型 1.0（双向流式，`volc.service_type.10029`）未提供运行时音色枚举接口，
  官方音色列表以火山文档（volcengine.com/docs/6561/1257544）为准，且各音色需在火山控制台开通。
- 如部署在 `config.py` / 环境变量中配置了 `VOLC_TTS_ALLOWED_SPEAKERS`（列表或逗号分隔字符串），
  目录会限定为其中已开通的音色；同时始终保留当前服务端默认 `VOLC_TTS_SPEAKER`。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from infra import redis_clients
from subsystems.tts_system.volc_client import DEFAULT_RESOURCE_ID, VolcTTSSettings

TTS_SPEAKER_PREF_KEY = "tts_speaker"
_USER_LAYOUT_PREFS_KEY_PREFIX = "user_layout_preferences:"


@dataclass(frozen=True)
class TTSVoice:
    """一条可选的豆包 TTS 音色元信息。"""

    id: str
    name: str
    gender: str  # "female" | "male" | "other"
    language: str
    style: str
    description: str
    resource_id: str = DEFAULT_RESOURCE_ID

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
        }


# 火山引擎豆包语音合成大模型 1.0（volc.service_type.10029 / *_bigtts）官方常用音色目录。
# 首项与 VolcTTSSettings.DEFAULT_SPEAKER 保持一致。
OFFICIAL_DOUBAO_VOICES: Tuple[TTSVoice, ...] = (
    TTSVoice(
        id="zh_female_wanwanxiaohe_moon_bigtts",
        name="弯弯小何",
        gender="female",
        language="zh",
        style="台湾腔 · 温柔自然",
        description="自然亲切，带轻微台湾腔（默认音色）",
    ),
    TTSVoice(
        id="zh_female_shuangkuaisisi_moon_bigtts",
        name="爽快思思",
        gender="female",
        language="zh/en",
        style="中英双语 · 爽朗自然",
        description="明快干脆，适合日常问答与双语朗读",
    ),
    TTSVoice(
        id="zh_female_cancan_mars_bigtts",
        name="灿灿",
        gender="female",
        language="zh/en",
        style="中英双语 · 清晰通用",
        description="清晰平稳，适合长文本与信息播报",
    ),
    TTSVoice(
        id="zh_female_tianmeixiaoyuan_moon_bigtts",
        name="甜美小源",
        gender="female",
        language="zh",
        style="清甜亲切",
        description="语调柔和甜美，适合轻松对话",
    ),
    TTSVoice(
        id="zh_female_linjianvhai_moon_bigtts",
        name="邻家女孩",
        gender="female",
        language="zh",
        style="温和随和",
        description="亲和自然，接近日常交谈语气",
    ),
    TTSVoice(
        id="zh_female_gaolengyujie_moon_bigtts",
        name="高冷御姐",
        gender="female",
        language="zh",
        style="沉稳干练",
        description="声线克制清晰，偏成熟知性",
    ),
    TTSVoice(
        id="zh_female_qingxinnvsheng_mars_bigtts",
        name="清新女声",
        gender="female",
        language="zh",
        style="轻快清新",
        description="干净轻盈，语速听感利落",
    ),
    TTSVoice(
        id="zh_male_wennuanahu_moon_bigtts",
        name="温暖阿虎",
        gender="male",
        language="zh/en",
        style="中英双语 · 温和沉稳",
        description="厚实温和，适合长段讲解与陪伴朗读",
    ),
    TTSVoice(
        id="zh_male_yangguangqingnian_moon_bigtts",
        name="阳光青年",
        gender="male",
        language="zh",
        style="明亮自然",
        description="年轻有朝气，吐字清晰",
    ),
    TTSVoice(
        id="zh_male_shaonianzixin_moon_bigtts",
        name="少年梓辛",
        gender="male",
        language="zh",
        style="清澈年轻",
        description="轻快干净的少年声线",
    ),
    TTSVoice(
        id="zh_male_aojiaobazong_moon_bigtts",
        name="傲娇霸总",
        gender="male",
        language="zh",
        style="低沉磁性",
        description="低沉果断，语气带角色辨识度",
    ),
    TTSVoice(
        id="zh_male_jingqiangkanye_moon_bigtts",
        name="京腔侃爷",
        gender="male",
        language="zh",
        style="北京腔 · 轻松健谈",
        description="带京味儿口语感，闲聊更生动",
    ),
)

_VOICES_BY_ID: Dict[str, TTSVoice] = {v.id: v for v in OFFICIAL_DOUBAO_VOICES}


def _read_allowed_speakers_cfg() -> Optional[List[str]]:
    """读取可选的 `VOLC_TTS_ALLOWED_SPEAKERS`（config.py 优先，环境变量回退）。"""
    raw: Any = None
    try:
        import config

        raw = getattr(config, "VOLC_TTS_ALLOWED_SPEAKERS", None)
    except ImportError:
        raw = None
    if raw in (None, ""):
        raw = os.getenv("VOLC_TTS_ALLOWED_SPEAKERS")
    if raw in (None, ""):
        return None

    items: List[str] = []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
        items = [p for p in parts if p]
    elif isinstance(raw, (list, tuple, set)):
        for entry in cast(Sequence[Any], raw):
            s = str(entry or "").strip()
            if s:
                items.append(s)
    return items or None


def _voice_for_id(speaker_id: str, resource_id: str) -> TTSVoice:
    known = _VOICES_BY_ID.get(speaker_id)
    if known is not None:
        if known.resource_id == resource_id:
            return known
        return replace(known, resource_id=resource_id)
    return TTSVoice(
        id=speaker_id,
        name=speaker_id,
        gender="other",
        language="zh",
        style="自定义配置",
        description="服务端配置的豆包音色 ID",
        resource_id=resource_id,
    )


def get_available_voices(
    settings: Optional[VolcTTSSettings] = None,
    *,
    allowed_speakers: Optional[Sequence[str]] = None,
) -> List[TTSVoice]:
    """返回当前部署允许选择的豆包音色列表，始终包含服务端默认音色。"""
    cfg = settings or VolcTTSSettings.from_config()
    resource_id = cfg.resource_id or DEFAULT_RESOURCE_ID
    default_speaker = (cfg.speaker or "").strip()

    raw_allowed = list(allowed_speakers) if allowed_speakers is not None else _read_allowed_speakers_cfg()
    result: List[TTSVoice] = []
    seen: set[str] = set()

    if raw_allowed:
        for sid in raw_allowed:
            clean = str(sid or "").strip()
            if not clean or clean in seen:
                continue
            seen.add(clean)
            result.append(_voice_for_id(clean, resource_id))
    else:
        for voice in OFFICIAL_DOUBAO_VOICES:
            seen.add(voice.id)
            result.append(replace(voice, resource_id=resource_id) if voice.resource_id != resource_id else voice)

    if default_speaker and default_speaker not in seen:
        result.insert(0, _voice_for_id(default_speaker, resource_id))

    return result


def normalize_speaker(
    raw: Any,
    *,
    settings: Optional[VolcTTSSettings] = None,
    allowed_speakers: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """校验并归一化音色 ID；空值 / 'default' / 不在允许目录内的值一律返回 None（回退默认）。"""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or candidate.lower() == "default":
        return None
    valid_ids = {
        v.id
        for v in get_available_voices(settings, allowed_speakers=allowed_speakers)
    }
    return candidate if candidate in valid_ids else None


def read_user_preferred_speaker(
    user_id: str,
    *,
    redis_client: Any = None,
    settings: Optional[VolcTTSSettings] = None,
    allowed_speakers: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """从账号偏好 `user_layout_preferences:{user_id}` 读取并校验 `tts_speaker`。

    任何 Redis 缺失、坏 JSON 或未知音色 ID 均安全降级返回 None，绝不抛出阻塞合成或 LLM。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None
    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    if r is None:
        return None
    try:
        raw = r.get(f"{_USER_LAYOUT_PREFS_KEY_PREFIX}{uid}")
    except Exception:
        return None
    if not raw:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        loaded = json.loads(raw)
    except Exception:
        return None
    if not isinstance(loaded, dict):
        return None
    prefs = cast(Dict[str, Any], loaded)
    return normalize_speaker(
        prefs.get(TTS_SPEAKER_PREF_KEY),
        settings=settings,
        allowed_speakers=allowed_speakers,
    )


def resolve_user_tts_settings(
    user_id: str,
    *,
    override_speaker: Any = None,
    redis_client: Any = None,
    base_settings: Optional[VolcTTSSettings] = None,
    allowed_speakers: Optional[Sequence[str]] = None,
) -> VolcTTSSettings:
    """解析一次合成实际应传给火山引擎的 `VolcTTSSettings`。

    优先级：合法请求级 `override_speaker` > 用户已保存的合法 `tts_speaker` > 服务端默认 `base.speaker`。
    """
    base = base_settings or VolcTTSSettings.from_config()
    explicit = normalize_speaker(
        override_speaker,
        settings=base,
        allowed_speakers=allowed_speakers,
    )
    if explicit is not None:
        return replace(base, speaker=explicit)

    preferred = read_user_preferred_speaker(
        user_id,
        redis_client=redis_client,
        settings=base,
        allowed_speakers=allowed_speakers,
    )
    if preferred is not None:
        return replace(base, speaker=preferred)

    return base


def build_voices_payload(
    user_id: str,
    *,
    redis_client: Any = None,
    base_settings: Optional[VolcTTSSettings] = None,
    allowed_speakers: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """构建 `GET /api/tts/voices` 响应，供 Web / Desktop / Mobile 设置页统一消费。"""
    base = base_settings or VolcTTSSettings.from_config()
    voices = get_available_voices(base, allowed_speakers=allowed_speakers)
    selected = read_user_preferred_speaker(
        user_id,
        redis_client=redis_client,
        settings=base,
        allowed_speakers=allowed_speakers,
    )
    default_speaker = base.speaker
    effective_speaker = selected or default_speaker
    return {
        "engine": "volcengine_doubao",
        "resource_id": base.resource_id,
        "configured": base.configured,
        "preference_key": TTS_SPEAKER_PREF_KEY,
        "preference_scope": "account",
        "default_speaker": default_speaker,
        "selected_speaker": selected,
        "effective_speaker": effective_speaker,
        "voices": [v.to_dict(is_default=(v.id == default_speaker)) for v in voices],
    }
