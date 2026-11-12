"""哨兵分段抽帧 —— 程序入口。"""
from __future__ import annotations

import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Qt 多媒体用 FFmpeg 后端：WMF 后端 seek 要从关键帧整段硬解、倍速支持差，
# 长视频快进/倍速容易卡顿；FFmpeg 后端多线程软解、seek 响应快。
# 必须在 QApplication 创建前设置。
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PyQt6.QtCore import QSharedMemory, Qt  # noqa: E402
from PyQt6.QtGui import QFont  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from src.paths import APP_NAME, TOOL_VERSION, allow_run, logs_dir  # noqa: E402


def _install_excepthook() -> None:
    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            path = os.path.join(logs_dir(), f"crash_{time.strftime('%Y%m%d_%H%M%S')}.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            path = ""
        try:
            QMessageBox.critical(None, "程序错误", f"{exc}\n\n详细信息已写入：\n{path}")
        except Exception:
            pass

    sys.excepthook = hook


def _selftest() -> int:
    """--selftest：把运行环境写进 logs\\selftest.txt，用于分发版排障。"""
    lines = [f"{APP_NAME} {TOOL_VERSION}", f"frozen={getattr(sys, 'frozen', False)}",
             f"python={sys.version.split()[0]}", f"executable={sys.executable}"]
    for mod in ("PyQt6.QtCore", "PyQt6.QtMultimedia", "PyQt6.QtMultimediaWidgets",
                "cv2", "numpy", "openpyxl", "rapidocr_onnxruntime", "onnxruntime"):
        try:
            m = __import__(mod, fromlist=["*"])
            lines.append(f"{mod}=OK {getattr(m, '__version__', '')}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{mod}=FAIL {exc}")
    # 引擎初始化会加载三个 onnx 模型，能验证 models 是否被正确打进包
    try:
        from rapidocr_onnxruntime import RapidOCR
        RapidOCR()
        lines.append("rapidocr_engine=OK")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"rapidocr_engine=FAIL {exc}")
    try:
        from PyQt6.QtMultimedia import QMediaDevices
        names = [d.description() for d in QMediaDevices.audioOutputs()]
        lines.append("audio_outputs=" + (",".join(names) or "none"))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"audio_devices=FAIL {exc}")
    try:
        from src.ffmpeg_bin import ffmpeg_path, ffmpeg_version, ffprobe_path
        lines.append(f"ffmpeg={ffmpeg_path()}")
        lines.append(f"ffprobe={ffprobe_path()}")
        lines.append(f"version={ffmpeg_version()}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"ffmpeg=FAIL {exc}")
    from src.paths import app_dir
    lines.append(f"app_dir={app_dir()}")
    text = "\n".join(lines)
    try:
        path = os.path.join(logs_dir(), "selftest.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        print(text)
        print("written:", path)
    except Exception as exc:  # noqa: BLE001
        print(text)
        print("write failed:", exc)
    return 0


def main() -> int:
    if not allow_run("main"):
        return 0
    if "--selftest" in sys.argv:
        return _selftest()
    # 带参数的调用走命令行批量模式；双击（无参数）才开窗
    if any(a.startswith("-") for a in sys.argv[1:]):
        from src.cli import main as cli_main
        return cli_main(sys.argv[1:])

    _install_excepthook()
    # 界面模块按需导入：命令行模式下不加载 QtWidgets
    from src.ui.main_window import MainWindow

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(TOOL_VERSION)
    # 字体统一走 pt：QSS 里混用 px/pt 会让不同控件大小不一；全字距 + 全提示
    # 让中文在 100%~150% 缩放下都清晰，不出现糊边和粗细突变
    font = QFont()
    font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"])
    font.setPointSize(10)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(font)

    # 单实例：重复双击启动器时不再开第二个窗口
    guard = QSharedMemory("SentinelSegmentSplitter_v1")
    if guard.attach():
        QMessageBox.information(None, APP_NAME, "程序已经在运行，请看任务栏中的窗口。")
        return 0
    if not guard.create(1):
        return 0

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
