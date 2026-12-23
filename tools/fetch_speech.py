"""首次安装或校验本地识别模型，仅此安装步骤需要联网。"""

import argparse
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from voice_input.speech import MODEL_SHA256, sha256


DEFAULT_DIR = Path(r"D:\DayangVoice\models\speech")
RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
PACKAGE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
ARCHIVE_SHA256 = "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e"
VAD = "silero_vad.onnx"
FILES = {
    **MODEL_SHA256,
    "LICENSE": "221c6df10b0931a5629adad671ea48fb7747e034c414b6d2bfa275bc3dd4ea17",
}


def _download(name: str, path: Path) -> None:
    print(f"正在下载 {name}", flush=True)
    with urlopen(RELEASE + name, timeout=60) as response, path.open("wb") as out:
        shutil.copyfileobj(response, out, length=1024 * 1024)


def _extract(archive: Path, target: Path, names: set[str]) -> None:
    if sha256(archive) != ARCHIVE_SHA256:
        raise ValueError("SenseVoice 压缩包校验失败")
    # 仅复制已知文件，不还原压缩包中的路径、链接或脚本。
    paths = {f"{PACKAGE}/{name}": target / name for name in names}
    with tarfile.open(archive, mode="r|bz2") as bundle:
        for member in bundle:
            if member.isfile() and member.name in paths:
                with bundle.extractfile(member) as src, paths[member.name].open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)


def _invalid_files(folder: Path, names: set[str]) -> set[str]:
    return {
        name
        for name in names
        if not (folder / name).is_file() or sha256(folder / name) != FILES[name]
    }


def install(folder: Path, *, check_only: bool = False) -> None:
    needed = _invalid_files(folder, set(FILES))
    if not needed:
        return
    if check_only:
        raise ValueError("文件缺失或校验失败 " + "、".join(sorted(needed)))

    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        staging = Path(temp)
        if needed - {VAD}:
            archive = staging / "sensevoice.tar.bz2"
            _download(PACKAGE + ".tar.bz2", archive)
            _extract(archive, staging, needed - {VAD})
        if VAD in needed:
            _download(VAD, staging / VAD)
        invalid = _invalid_files(staging, needed)
        if invalid:
            raise ValueError("下载文件校验失败 " + "、".join(sorted(invalid)))
        for name in needed:
            (staging / name).replace(folder / name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_DIR, help="模型安装目录")
    parser.add_argument("--check", action="store_true", help="只检查已有文件，不联网")
    args = parser.parse_args()
    try:
        install(args.model_dir, check_only=args.check)
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"语音模型未就绪，{exc}", file=sys.stderr)
        return 1
    print(f"语音模型 SHA-256 校验通过，位置 {args.model_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
