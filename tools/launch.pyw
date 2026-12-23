"""Local entry point loaded by the per-user desktop shortcut."""
import ctypes
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from voice_input.app import main
    raise SystemExit(main())
except Exception as error:
    ctypes.windll.user32.MessageBoxW(
        0, f"声笺启动失败（{type(error).__name__}）。请检查本机环境与模型文件。",
        "声笺", 0x10,
    )
    raise SystemExit(1)
