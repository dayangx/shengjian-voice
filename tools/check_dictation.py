"""离线复测已知的边界问题。仅读取哈希匹配的中文合成样本。"""

import argparse
from pathlib import Path
import wave

import numpy as np

from voice_input.speech import SAMPLE_RATE, SpeechEngine, sha256


SAMPLE = Path(r"D:\DayangVoice\qa\speech-test.wav")
SAMPLE_SHA256 = "fbb94c01d37fd3bc6d492d4e720256528e6e213b7a37dc3e676cba2aa5624f89"


def stress(engine, phrase):
    """固定同一段音频，只改变前导静音、采样步长和重复次数。"""
    cases = [(9, n, 1.) for n in (0, 40, 80, 240, 480, 720, 960, 1200)]
    cases += [
        (10, 160, 1.), (12, 640, 1.2), (15, 0, 1.2), (10, 1200, .9),
        (15, 0, .9), (22, 640, 1.1), (23, 960, 1.), (23, 80, .95), (60, 960, 1.),
    ]
    expected = "明天下午3点的会议改到4点"
    total = literal = equivalent = passed = 0
    for count, lead, rate in cases:
        y = np.interp(np.arange(0, len(phrase), rate), np.arange(len(phrase)), phrase)
        audio = np.concatenate((np.zeros(lead, np.float32), np.tile(y.astype(np.float32), count)))
        text = engine.transcribe(audio)
        words = "".join(c for c in text if c.isalnum())
        # 仅在已知固定参考句的评测中等价处理三点和 3 点，不修改实际输出。
        normalized = words.replace("三点", "3点").replace("四点", "4点")
        total += count
        literal += words.count(expected)
        equivalent += normalized.count(expected)
        passed += normalized == expected * count
        if words != expected * count:
            print(f"{count} 遍 · 前导 {lead} 帧 · {rate} 倍 · {text}")
    print(f"去标点保留数字写法 {literal}/{total}，统一三点和四点的写法 {equivalent}/{total}")
    print(f"统一写法后整段完全一致 {passed}/{len(cases)}。仅为同一合成句的变体。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stress", action="store_true", help="加测 17 组连续口述边界")
    args = parser.parse_args()
    if not SAMPLE.is_file() or sha256(SAMPLE) != SAMPLE_SHA256:
        raise SystemExit("缺少匹配的 Huihui 合成样本，未运行。")
    with wave.open(str(SAMPLE), "rb") as file:
        if file.getparams()[:3] != (1, 2, SAMPLE_RATE):
            raise SystemExit("合成样本格式不符，未运行。")
        samples = np.frombuffer(file.readframes(file.getnframes()), "<i2")
    x = samples.astype(np.float32) / 32768
    engine = SpeechEngine(Path(r"D:\DayangVoice\models\speech"))

    # 一组只比较两段短词能否被听到。另一组单独检查无停顿的跨段漏字。
    for start, label in ((37360, "输入"), (94480, "3点")):
        text = engine.transcribe(x[start:start + 4320])
        print(f"270 毫秒 · 期望 {label} · 实际 {text or '空白'}")

    rng = np.random.default_rng(2)
    triggered = sum(
        engine._has_speech(rng.normal(0, 0.03, n).astype(np.float32))
        for n in (1600, 2400, 3200, 4096, 4320, 8000, 16000) for _ in range(20)
    )
    print(f"白噪声触发检测 {triggered}/140")

    # 前导 5 ms 使自然词组跨过原有的 80 ms 切分窗。
    repeated = np.concatenate((np.zeros(80, np.float32), np.tile(x[79040:123360], 9)))
    text = engine.transcribe(repeated)
    count = text.count("改到4点")
    print(f"连续重复 9 遍 · 完整出现「改到4点」{count}/9")
    if count != 9:
        print("跨段口述仍需复核。该合成压力测试不能估算真人识别率。")
        print(text)
    if args.stress:
        stress(engine, x[79040:123360])


if __name__ == "__main__":
    main()
