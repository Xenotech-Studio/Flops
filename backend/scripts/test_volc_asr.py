"""火山豆包流式语音识别端到端测试:wav 文件 → 流式识别 → 终端实时打印。

用法(优先读 VOLC_ASR_API_KEY，回退 VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY，config.py 或环境变量均可):
    python backend/scripts/test_volc_asr.py 录音.wav            # 按实际时长节奏发包(模拟实时听写)
    python backend/scripts/test_volc_asr.py 录音.wav --fast     # 不限速,尽快发完

wav 要求 16kHz / 16bit / 单声道。其它采样率可先转:
    ffmpeg -i in.m4a -ar 16000 -ac 1 -sample_fmt s16 out.wav
没有现成录音可以直接用 macOS 自带:
    ffmpeg -f avfoundation -i ":0" -ar 16000 -ac 1 -t 10 test.wav   (说10秒话)
"""
import asyncio
import sys
import time
import wave
from pathlib import Path

_here = Path(__file__).resolve()
sys.path.insert(0, str(_here.parent.parent))          # backend/
sys.path.insert(0, str(_here.parent.parent.parent))   # 仓库根(config.py)

from subsystems.asr_system.volc_client import (
    RECOMMENDED_CHUNK_BYTES,
    VolcASRSession,
    VolcASRSettings,
)

CHUNK_MS = 200


def load_pcm(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        assert w.getframerate() == 16000, f"采样率须 16000,实际 {w.getframerate()}(用 ffmpeg -ar 16000 转)"
        assert w.getnchannels() == 1, f"须单声道,实际 {w.getnchannels()} 声道(用 ffmpeg -ac 1 转)"
        assert w.getsampwidth() == 2, f"须 16bit,实际 {w.getsampwidth() * 8}bit"
        return w.readframes(w.getnframes())


async def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    wav_path = sys.argv[1]
    realtime = "--fast" not in sys.argv
    pcm = load_pcm(wav_path)
    duration_s = len(pcm) / 2 / 16000
    print(f"音频 {duration_s:.1f}s,{'实时节奏' if realtime else '全速'}发包,每片 {CHUNK_MS}ms")

    settings = VolcASRSettings.from_config()
    if not settings.configured:
        print("✗ 未配置 VOLC_ASR_API_KEY（或回滚用 VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY，见 config_sample.py）")
        return
    session = VolcASRSession(settings, uid="asr-test")
    t0 = time.monotonic()
    await session.connect()
    print(f"已连接({(time.monotonic() - t0) * 1000:.0f}ms),auth={settings.auth_mode},resource={settings.resource_id},logid={session.logid}")

    first_at = [0.0]

    async def sender():
        for off in range(0, len(pcm), RECOMMENDED_CHUNK_BYTES):
            await session.send_audio(pcm[off : off + RECOMMENDED_CHUNK_BYTES])
            if realtime:
                await asyncio.sleep(CHUNK_MS / 1000)
        await session.finish()

    async def receiver():
        async for ev in session.events():
            if ev.text and not first_at[0]:
                first_at[0] = time.monotonic() - t0
            definite = "".join(u.text for u in ev.utterances if u.definite)
            pending = "".join(u.text for u in ev.utterances if not u.definite)
            line = f"\r\x1b[K[{time.monotonic() - t0:5.1f}s] {definite}\x1b[33m{pending}\x1b[0m"
            print(line, end="", flush=True)
            if ev.is_last:
                print(f"\n\n最终结果: {ev.text}")

    try:
        await asyncio.gather(sender(), receiver())
        if first_at[0]:
            print(f"首个识别结果出现于 {first_at[0]:.2f}s(含发包等待)")
    finally:
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
