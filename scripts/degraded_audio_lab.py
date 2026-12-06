"""退化语音实验台：生成"老人听到的声音"对照样本，并批量产出 ASR 鲁棒性测试输入。

只用标准库处理 16 位 PCM WAV（mono/stereo），不引入新依赖。

用法（仓库根目录）：
    python scripts/degraded_audio_lab.py clear.wav --preset presbycusis
    python scripts/degraded_audio_lab.py clear.wav --preset all --out tmp/degraded
    python scripts/degraded_audio_lab.py samples/ --preset all --out tmp/degraded

预设说明（这是面向演示与测试的感知模拟，不是听力学测量，路演时不要说成临床数据）：
    presbycusis  低通 4 kHz，模拟老年性聋高频优先损伤：辅音先被削掉，
                 听感是"听到声音但听不懂内容"。
    severe       低通 2 kHz，叠加更强衰减，模拟中重度高频损失。
    quiet        整体衰减 18 dB，模拟老人说话声小或手机离得远。
    noisy        叠加白噪声至 5 dB SNR，模拟菜市场、电视开着的环境。
    combo        presbycusis + noisy + quiet 叠加，最接近真实糟糕条件。

输出 JSON 报告包含每个样本的参数与处理前后 RMS，可直接贴进测试记录。
"""
import argparse
import array
import json
import math
import wave
from pathlib import Path

PRESETS = {
    "presbycusis": {"lowpass": 4000, "passes": 2, "gain_db": 0, "snr_db": None},
    "severe": {"lowpass": 2000, "passes": 2, "gain_db": -6, "snr_db": None},
    "quiet": {"lowpass": None, "passes": 0, "gain_db": -18, "snr_db": None},
    "noisy": {"lowpass": None, "passes": 0, "gain_db": 0, "snr_db": 5},
    "combo": {"lowpass": 4000, "passes": 2, "gain_db": -12, "snr_db": 8},
}


def _biquad_lowpass(samples, rate, cutoff, q=0.70710678):
    """RBJ cookbook 二阶低通，直接 I 型实现。"""
    w0 = 2 * math.pi * cutoff / rate
    cos_w0, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    a0 = 1 + alpha
    b0 = b2 = (1 - cos_w0) / 2 / a0
    b1 = (1 - cos_w0) / a0
    a1, a2 = -2 * cos_w0 / a0, (1 - alpha) / a0
    out = [0.0] * len(samples)
    x1 = x2 = y1 = y2 = 0.0
    for i, x0 in enumerate(samples):
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[i] = y0
        x2, x1, y2, y1 = x1, x0, y1, y0
    return out


def _rms(samples):
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def _noise(count, amplitude, seed):
    # 线性同余生成器：固定 seed 保证样本可复现，便于"同一条音频多次对照"。
    state, values = seed & 0xFFFFFFFF, [0.0] * count
    for i in range(count):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        values[i] = ((state / 0x7FFFFFFF) * 2 - 1) * amplitude
    return values


def degrade(path: Path, preset: str, out_dir: Path, seed: int) -> dict:
    config = PRESETS[preset]
    with wave.open(str(path), "rb") as source:
        if source.getsampwidth() != 2:
            raise ValueError(f"{path.name} 不是 16 位 PCM WAV，请先用录音软件导出 16 位 PCM")
        channels, rate, frames = source.getnchannels(), source.getframerate(), source.getnframes()
        raw = array.array("h")
        raw.frombytes(source.readframes(frames))

    before = _rms(raw)
    tracks = [[float(raw[i]) for i in range(channel, len(raw), channels)] for channel in range(channels)]
    if config["lowpass"]:
        cutoff = min(config["lowpass"], rate / 2 - 1)
        for _ in range(config["passes"]):
            tracks = [_biquad_lowpass(track, rate, cutoff) for track in tracks]
    if config["snr_db"] is not None:
        for index, track in enumerate(tracks):
            amplitude = _rms(track) / (10 ** (config["snr_db"] / 20)) * math.sqrt(3)
            noise = _noise(len(track), amplitude, seed + index)
            tracks[index] = [value + noise[i] for i, value in enumerate(track)]
    if config["gain_db"]:
        factor = 10 ** (config["gain_db"] / 20)
        tracks = [[value * factor for value in track] for track in tracks]

    clipped = 0
    result = array.array("h", bytes(2 * len(raw)))
    for channel, track in enumerate(tracks):
        for i, value in enumerate(track):
            rounded = int(round(value))
            if rounded > 32767 or rounded < -32768:
                clipped += 1
                rounded = max(-32768, min(32767, rounded))
            result[i * channels + channel] = rounded

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{path.stem}__{preset}.wav"
    with wave.open(str(target), "wb") as sink:
        sink.setnchannels(channels)
        sink.setsampwidth(2)
        sink.setframerate(rate)
        sink.writeframes(result.tobytes())
    return {
        "source": path.name, "preset": preset, "output": str(target), "sample_rate": rate,
        "channels": channels, "seconds": round(frames / rate, 2), **config,
        "rms_before": round(before, 1), "rms_after": round(_rms(result), 1), "clipped_samples": clipped,
    }


def main(args) -> int:
    source = Path(args.input)
    files = sorted(source.glob("*.wav")) if source.is_dir() else [source]
    if not files:
        print(json.dumps({"result": "FAIL", "reason": "没有找到 .wav 输入"}, ensure_ascii=False))
        return 1
    presets = list(PRESETS) if args.preset == "all" else [args.preset]
    reports, failures = [], []
    for item in files:
        for preset in presets:
            try:
                reports.append(degrade(item, preset, Path(args.out), args.seed))
            except (ValueError, wave.Error) as exc:
                failures.append({"source": item.name, "preset": preset, "error": str(exc)})
    print(json.dumps({"result": "FAIL" if failures else "PASS", "generated": reports, "failures": failures},
                     ensure_ascii=False, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成退化语音与听损模拟对照样本")
    parser.add_argument("input", help="16 位 PCM WAV 文件或目录")
    parser.add_argument("--preset", default="presbycusis", choices=[*PRESETS, "all"])
    parser.add_argument("--out", default="tmp/degraded", help="输出目录，默认 tmp/degraded（勿提交音频）")
    parser.add_argument("--seed", type=int, default=20261207, help="噪声随机种子，保证可复现")
    raise SystemExit(main(parser.parse_args()))
