"""在本机复测短期缓存，只读样本，读取前会自动清理到期录音。"""
from __future__ import annotations

import argparse
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys
import wave

import numpy as np

from voice_input.audio_cache import AudioCache, KEEP_HOURS, VERSION
from voice_input.polish import polish_text
from voice_input.rewrite import Writer, basic_cleanup
from voice_input.speech import SAMPLE_RATE, SpeechEngine


def play(samples):
    """仅在显式要求时生成内存中的 PCM16 WAV，识别仍使用原始浮点音频。"""
    import winsound

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", ""))
        pcm = np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2")
        wav.writeframes(pcm.tobytes())
    winsound.PlaySound(buffer.getvalue(), winsound.SND_MEMORY | winsound.SND_NODEFAULT)


def summary(info):
    when = datetime.fromtimestamp(info.created_ns / 1e9)
    return (f"{info.id}  {when:%Y-%m-%d %H:%M:%S}  {info.frames / SAMPLE_RATE:.2f} 秒"
            f"  v{info.version}  {info.mode}")


def rerun(recording):
    models = Path(os.environ.get("DAYANGVOICE_MODELS", r"D:\DayangVoice\models"))
    raw = SpeechEngine(models / "speech").transcribe(recording.samples)
    if not raw.strip():
        return "", "", "未识别出语音"
    if recording.info.mode == "原样转写":
        return raw, raw, "原样转写"
    writer = None
    polish = recording.info.mode in ("ChatGPT 润色", "本机润色")
    try:
        writer = Writer(models / "writer")
        if polish:
            draft = polish_text(raw, account=None, local_writer=lambda: writer, cancel=lambda: False)
            return raw, draft, "本机润色"
        draft = writer.rewrite(raw)
        return raw, draft or raw, "AI 断句" if writer.used_ai else "规则整理"
    except Exception:
        if polish:
            return raw, raw, "本机润色失败，仅显示转写"
        return raw, basic_cleanup(raw) or raw, "规则整理"
    finally:
        if writer:
            writer.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="列出最近的样本摘要（默认）")
    action.add_argument("--latest", action="store_true", help="复测最近一条")
    action.add_argument("--id", metavar="ID", help="复测指定编号")
    parser.add_argument("--show-text", action="store_true", help="在终端显示原文和成稿")
    parser.add_argument("--play", action="store_true", help="复测前通过本机扬声器播放录音")
    args = parser.parse_args(argv)
    listing = not args.latest and args.id is None
    if listing and (args.show_text or args.play):
        parser.error("请用 --id ID 或 --latest 指定一条录音")
    cache = AudioCache()
    print(f"样本在本机缓存 {KEEP_HOURS} 小时，读取时自动清理到期或超出容量的条目。")
    try:
        if listing:
            entries = cache.recent()
            if not entries:
                print("暂无可用样本。")
            for info in entries:
                print(summary(info))
            return 0
        recording = cache.load(args.id)
        print(summary(recording.info))
    except OSError:
        print("无法读取样本，请检查编号、有效期和 Windows 当前用户。", file=sys.stderr)
        return 1
    if args.play:
        try:
            play(recording.samples)
        except (RuntimeError, OSError):
            print("播放失败，继续复测。", file=sys.stderr)
    try:
        raw, draft, mode = rerun(recording)
    except Exception:
        print("复测失败，请检查本机语音模型和运行环境。", file=sys.stderr)
        return 1
    print(f"本次 v{VERSION}  {mode}")
    for label, before, after in (("原文", recording.raw, raw), ("成稿", recording.draft, draft)):
        print(f"{label}  {'一致' if before == after else '有变化'}  原 {len(before)} 字，本次 {len(after)} 字")
        if args.show_text:
            print("缓存", json.dumps(before, ensure_ascii=False))
            print("本次", json.dumps(after, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
