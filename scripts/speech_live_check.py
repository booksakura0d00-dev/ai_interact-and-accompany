"""语音模块真机验证脚本（需要真实 API Key，默认不随测试运行）。

用法（在仓库根目录）：
    python scripts/speech_live_check.py                     # TTS 合成 → 回灌 ASR 闭环
    python scripts/speech_live_check.py --audio clip.webm    # 用真实录音验证 ASR
    python scripts/speech_live_check.py --keep out/          # 保留合成音频便于试听

脚本只打印检查项、错误码与耗时，不打印密钥、录音、转写正文或供应商响应正文。
验证结论请追加到 docs/VERIFICATION.md，失败记录同样保留，不要美化。
"""
import argparse
import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.integrations.speech.audio import detect_media_type  # noqa: E402
from app.integrations.speech.base import ASRRequest, TTSRequest  # noqa: E402
from app.integrations.speech.qwen import QwenSpeechService  # noqa: E402
from app.integrations.speech.settings import SpeechConfigurationError, SpeechSettings  # noqa: E402

SAMPLE_TEXT = "社区免费体检在哪里报名？"


def record(checks, name, ok, detail):
    checks.append({"check": name, "result": "PASS" if ok else "FAIL", **detail})
    print(json.dumps(checks[-1], ensure_ascii=False))


async def main(args) -> int:
    checks: list[dict] = []
    try:
        settings = SpeechSettings.from_env(load_dotenv=not args.env_only)
    except SpeechConfigurationError as error:
        record(checks, "configuration", False, {"reason": str(error)})
        return 2
    # The production app may use an explicitly configured relay. A live
    # verification must send the credential only to Model Studio.
    if settings.speech_mode == "qwen":
        official = re.compile(r"[a-z0-9-]+\.(?:cn-beijing|ap-southeast-1)\.maas\.aliyuncs\.com")
        targets = [urlsplit(base) for base in (settings.asr_endpoint_base, settings.tts_endpoint_base)]
        if not all(parts.scheme == "https" and parts.port in (None, 443) and official.fullmatch(parts.hostname or "")
                   for parts in targets):
            record(checks, "configuration", False, {"reason": "语音验证仅可使用百炼工作空间官方地址"})
            return 2
    if settings.speech_mode != "qwen":
        record(checks, "configuration", False, {"reason": "SPEECH_MODE 不是 qwen，真机验证未执行"})
        return 2
    service = QwenSpeechService(settings)
    record(checks, "configuration", True, {
        "asr_protocol": settings.speech_asr_protocol,
        "asr_model": settings.speech_asr_model, "tts_model": settings.speech_tts_model,
        "timeout_seconds": settings.speech_timeout_seconds,
    })

    audio, media_type = None, None
    if args.audio:
        raw = Path(args.audio).read_bytes()
        detected = detect_media_type(raw)
        record(checks, "input_audio", detected is not None, {"bytes": len(raw), "detected": detected})
        if detected is None:
            return 1
        audio, media_type = raw, detected
    else:
        started = time.perf_counter()
        tts = await service.synthesize(TTSRequest(text=SAMPLE_TEXT, speed=args.speed))
        elapsed = round(time.perf_counter() - started, 2)
        ok = tts.error is None
        record(checks, "tts_synthesize", ok, {
            "seconds": elapsed, "bytes": len(tts.audio or b""), "media_type": tts.media_type,
            "error_code": None if ok else tts.error.code,
        })
        if not ok:
            return 1
        audio, media_type = tts.audio, tts.media_type
        if args.keep:
            out = Path(args.keep)
            out.mkdir(parents=True, exist_ok=True)
            target = out / ("tts_sample." + ("wav" if media_type == "audio/wav" else "mp3"))
            target.write_bytes(audio)
            record(checks, "tts_saved", True, {"path": str(target)})

    started = time.perf_counter()
    asr = await service.transcribe(ASRRequest(audio=audio, media_type=media_type, language_hint=args.language))
    elapsed = round(time.perf_counter() - started, 2)
    ok = asr.error is None
    record(checks, "asr_transcribe", ok, {
        "seconds": elapsed, "transcript_length": len(asr.text or ""), "confidence": asr.confidence,
        "sample_matches": SAMPLE_TEXT.rstrip("？") in (asr.text or "") if not args.audio else None,
        "error_code": None if ok else asr.error.code,
    })
    if not ok:
        return 1

    # 契约自检：声明与实际编码冲突时必须本地拦截，不应消耗配额。
    wrong = "audio/mpeg" if media_type != "audio/mpeg" else "audio/wav"
    guard = await service.transcribe(ASRRequest(audio=audio, media_type=wrong))
    record(checks, "media_mismatch_guard", guard.error is not None and guard.error.code == "ASR_MEDIA_MISMATCH",
           {"error_code": None if guard.error is None else guard.error.code})

    failed = [c["check"] for c in checks if c["result"] == "FAIL"]
    print(json.dumps({"result": "FAIL" if failed else "PASS", "failed": failed, "total": len(checks)}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Qwen 语音模块真机验证")
    parser.add_argument("--audio", help="本地录音文件（wav/mp3/webm），不传则先用 TTS 合成一段")
    parser.add_argument("--language", default="zh", help="language_hint，默认 zh")
    parser.add_argument("--speed", type=float, default=0.8, help="TTS 语速，透传为 input.rate，0.5–2")
    parser.add_argument("--keep", help="保留合成音频的目录")
    parser.add_argument("--env-only", action="store_true", help="只用进程环境变量，不加载 .env")
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    logging.getLogger("uvicorn.error.speech").setLevel(logging.INFO)
    raise SystemExit(asyncio.run(main(parser.parse_args())))
