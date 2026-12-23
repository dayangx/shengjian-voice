"""下载并核验官方 Qwen3 4B GGUF 和 llama.cpp 的 Windows x64 Vulkan 运行文件。"""

import argparse
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.request import urlopen
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from voice_input.rewrite import MODEL


DEFAULT_DIR = Path(r"D:\DayangVoice\models\writer")
ARCHIVE = "llama-b13409-bin-win-vulkan-x64.zip"
SOURCES = {
    ARCHIVE: (
        "https://github.com/ggml-org/llama.cpp/releases/download/b13409/" + ARCHIVE,
        "11a99e65b80cf62eb4b69574a8a4c3314207a63f327ffa1cf2864c1224dae624",
    ),
    MODEL: (
        "https://modelscope.cn/models/Qwen/Qwen3-4B-GGUF/resolve/master/" + MODEL,
        "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5",
    ),
}


def _digest(path: Path) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install(folder: Path, *, check_only: bool = False) -> None:
    for name, (url, expected) in SOURCES.items():
        path = folder / name
        if _digest(path) == expected:
            continue
        if check_only:
            raise ValueError(f"文件缺失或校验失败 {name}")
        folder.mkdir(parents=True, exist_ok=True)
        print(f"正在下载 {name}", flush=True)
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            staged = Path(temp) / name
            with urlopen(url, timeout=90) as src, staged.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            if _digest(staged) != expected:
                raise ValueError(f"下载文件校验失败 {name}")
            staged.replace(path)

    # Retain the verified release zip to check each runtime file offline.
    runtime = folder / "llama"
    with zipfile.ZipFile(folder / ARCHIVE) as bundle:
        for name in bundle.namelist():
            if name not in {"llama-server.exe", "llama-server-impl.dll", "LICENSE-LLVM-OpenMP"}:
                if not name.endswith(".dll") or name.endswith("-impl.dll") or name == "ggml-rpc.dll":
                    continue
            if Path(name).name != name:
                raise ValueError("运行文件路径异常")
            content = bundle.read(name)
            target = runtime / name
            if _digest(target) == hashlib.sha256(content).hexdigest():
                continue
            if check_only:
                raise ValueError(f"文件缺失或校验失败 {name}")
            runtime.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                staged = Path(temp) / name
                staged.write_bytes(content)
                staged.replace(target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--check", action="store_true", help="只校验已有文件，不联网")
    args = parser.parse_args()
    try:
        install(args.model_dir, check_only=args.check)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"本地整理模型未就绪，{exc}", file=sys.stderr)
        return 1
    print(f"整理模型与运行文件 SHA-256 校验通过，位置 {args.model_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
