"""火山豆包双向流式语音合成 2.0（seed-tts-2.0）最小端到端验证脚本。

用法（优先读 VOLC_TTS_API_KEY / VOLC_ASR_API_KEY，不打印任何密钥）：
    VOLC_ASR_API_KEY=... python3 backend/scripts/test_volc_tts.py
    VOLC_TTS_API_KEY=... python3 backend/scripts/test_volc_tts.py --speaker a --text "你好测试"
    VOLC_ASR_API_KEY=... python3 backend/scripts/test_volc_tts.py --speaker both --out-dir /tmp/tts_check

默认仅合成 4 个汉字（"你好测试"）用于最小成本验通音色 A/B 与 seed-tts-2.0 鉴权，
不播放声音、不修改 config.py、不写数据库。
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import sys
import time
import wave
from pathlib import Path
from typing import List, Tuple

_here = Path(__file__).resolve()
sys.path.insert(0, str(_here.parent.parent))          # backend/
sys.path.insert(0, str(_here.parent.parent.parent))   # 仓库根(config.py)

from subsystems.tts_system.voices import (
    V2_RESOURCE_ID,
    VOICE_A_SPEAKER_ID,
    VOICE_B_SPEAKER_ID,
)
from subsystems.tts_system.volc_client import VolcTTSSession, VolcTTSSettings

SPEAKERS: List[Tuple[str, str]] = [
    ("A", VOICE_A_SPEAKER_ID),
    ("B", VOICE_B_SPEAKER_ID),
]


def _write_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


async def _verify_speaker(
    base: VolcTTSSettings,
    label: str,
    speaker_id: str,
    text: str,
    out_dir: Path | None,
) -> bool:
    resource_id = base.resource_id if "2.0" in base.resource_id.lower() else V2_RESOURCE_ID
    settings = replace(base, speaker=speaker_id, resource_id=resource_id, audio_format="pcm")
    session = VolcTTSSession(settings, uid=f"tts-probe-{label.lower()}")
    t0 = time.monotonic()
    chunks: List[bytes] = []
    first_audio_ms: float | None = None
    try:
        await session.connect()
        connect_ms = (time.monotonic() - t0) * 1000
        await session.send_text(text)
        await session.finish()
        async for ev in session.events():
            if ev.kind == "audio" and ev.audio:
                if first_audio_ms is None:
                    first_audio_ms = (time.monotonic() - t0) * 1000
                chunks.append(ev.audio)
    finally:
        await session.close()

    pcm = b"".join(chunks)
    duration_ms = (len(pcm) / 2 / settings.sample_rate) * 1000 if settings.sample_rate > 0 else 0.0
    print(
        f"[音色 {label}] speaker={speaker_id} auth={settings.auth_mode} "
        f"resource={settings.resource_id} connect={connect_ms:.0f}ms "
        f"first_audio={first_audio_ms or 0:.0f}ms pcm_bytes={len(pcm)} "
        f"audio_ms={duration_ms:.0f}ms logid={session.logid}"
    )
    if out_dir is not None and pcm:
        wav_path = out_dir / f"voice_{label.lower()}_{speaker_id}.wav"
        _write_wav(wav_path, pcm, settings.sample_rate)
        print(f"  saved: {wav_path}")
    return len(pcm) > 0


async def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Doubao TTS 2.0 A/B voices with minimal text.")
    parser.add_argument("--speaker", choices=["a", "b", "both"], default="both")
    parser.add_argument("--text", default="你好测试", help="短验证文本（默认 4 字）")
    parser.add_argument("--out-dir", default="", help="可选：保存 PCM 为 WAV 的目录")
    args = parser.parse_args()

    settings = VolcTTSSettings.from_config()
    if not settings.configured:
        print("✗ 未配置 VOLC_TTS_API_KEY / VOLC_ASR_API_KEY（或回滚用旧双凭据，见 config_sample.py）")
        return 2

    out_dir = Path(args.out_dir) if args.out_dir else None
    targets = [
        item for item in SPEAKERS
        if args.speaker == "both" or item[0].lower() == args.speaker
    ]
    all_ok = True
    for label, speaker_id in targets:
        ok = await _verify_speaker(settings, label, speaker_id, args.text, out_dir)
        all_ok = all_ok and ok
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
