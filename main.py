"""哨兵分段抽帧 —— 程序入口。"""
from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Qt 多媒体用 FFmpeg 后端：WMF 后端 seek 要从关键帧整段硬解、倍速支持差，
# 长视频快进/倍速容易卡顿；FFmpeg 后端多线程软解、seek 响应快。
# 必须在 QApplication 创建前设置。
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from src.paths import APP_NAME, TOOL_VERSION, allow_run, app_dir, logs_dir, resource_dir  # noqa: E402


def _install_excepthook() -> None:
    from PyQt6.QtWidgets import QMessageBox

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
    """--selftest：写入自检日志，存在失败项或无法写入时返回 1。"""
    def emit_console(text: str) -> None:
        if sys.stdout is None:
            return
        try:
            print(text)
        except Exception:  # noqa: BLE001
            pass

    frozen = getattr(sys, "frozen", False)
    failed = False
    lines = [f"{APP_NAME} {TOOL_VERSION}", f"frozen={frozen}",
             f"python={sys.version.split()[0]}", f"executable={sys.executable}"]
    for mod in ("PyQt6.QtCore", "PyQt6.QtMultimedia", "PyQt6.QtMultimediaWidgets",
                "cv2", "numpy", "openpyxl", "rapidocr_onnxruntime", "onnxruntime"):
        try:
            m = __import__(mod, fromlist=["*"])
            lines.append(f"{mod}=OK {getattr(m, '__version__', '')}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{mod}=FAIL {exc}")
            failed = True
    # 引擎初始化会加载三个 onnx 模型，能验证 models 是否被正确打进包
    try:
        from rapidocr_onnxruntime import RapidOCR
        RapidOCR()
        lines.append("rapidocr_engine=OK")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"rapidocr_engine=FAIL {exc}")
        failed = True
    try:
        from PyQt6.QtCore import QCoreApplication
        from PyQt6.QtMultimedia import QMediaDevices
        # QMediaDevices 需要 QCoreApplication；只枚举不建应用时 Qt 多媒体线程
        # 会在解释器退出阶段挂住，自检日志写完了进程却退不掉。
        _selftest_app = QCoreApplication.instance() or QCoreApplication([])
        names = [d.description() for d in QMediaDevices.audioOutputs()]
        lines.append("audio_outputs=" + (",".join(names) or "none"))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"audio_devices=FAIL {exc}")
        failed = True
    from src.ffmpeg_bin import ffmpeg_path, ffmpeg_version, ffprobe_path, ffprobe_version
    bundled_dir = os.path.normcase(os.path.join(resource_dir(), "third_party", "ffmpeg"))
    for name, locate, version, version_key in (
            ("ffmpeg", ffmpeg_path, ffmpeg_version, "version"),
            ("ffprobe", ffprobe_path, ffprobe_version, "ffprobe_version")):
        try:
            path = locate()
            if frozen and os.path.normcase(os.path.dirname(path)) != bundled_dir:
                raise FileNotFoundError(f"打包目录缺少 {name}，找到的外部路径为 {path}")
            version_text = version()
            lines.append(f"{name}={path}")
            lines.append(f"{version_key}={version_text}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{name}=FAIL {exc}")
            failed = True
    lines.append(f"app_dir={app_dir()}")
    lines.append(f"selftest={'FAIL' if failed else 'OK'}")
    text = "\n".join(lines)
    try:
        path = os.path.join(logs_dir(), "selftest.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        emit_console(text)
        emit_console(f"written: {path}")
    except Exception as exc:  # noqa: BLE001
        emit_console(text)
        emit_console(f"write failed: {exc}")
        return 1
    return int(failed)


def main() -> int:
    if not allow_run("main"):
        return 0
    if "--selftest" in sys.argv:
        return _selftest()
    args = sys.argv[1:]
    if (len(args) == 5 and args[0] == "--install-update"
            and args[4].isdigit() and getattr(sys, "frozen", False)):
        from src.updater import install_update
        return install_update(Path(args[1]), args[2], args[3], int(args[4]))
    update_startup = len(args) == 3 and args[0] == "--update-startup"
    update_failed = args == ["--update-failed"]
    # 带参数的调用走命令行批量模式；双击（无参数）才开窗
    if not (update_startup or update_failed) and any(a.startswith("-") for a in args):
        from src.cli import main as cli_main
        return cli_main(sys.argv[1:])

    # 界面模块按需导入：命令行模式下不加载 QtWidgets
    from PyQt6.QtCore import QSharedMemory, Qt, QTimer
    from PyQt6.QtGui import QFont, QIcon
    from PyQt6.QtWidgets import QApplication, QMessageBox

    _install_excepthook()
    from src.ui.main_window import MainWindow
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(TOOL_VERSION)
    app.setWindowIcon(QIcon(os.path.join(resource_dir(), "assets", "sentinel.ico")))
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
    if update_startup:
        from src.updater import mark_started

        def acknowledge_update():
            ready = Path(args[1])
            if mark_started(ready, args[2]):
                window.statusBar().showMessage(f"已更新到 {TOOL_VERSION}", 7000)
                QTimer.singleShot(8000, lambda: clean_update_helper(ready))

        QTimer.singleShot(300, acknowledge_update)
    elif update_failed:
        window.statusBar().showMessage("更新失败，已保留原版本。", 12000)
    exit_code = app.exec()
    # closeEvent 已经取消任务并等待关键线程。这里再做一次进程级收尾：
    # 冻结版如果仍有 Qt 多媒体/线程池线程没被解释器释放，直接结束当前
    # 进程，避免窗口已关闭但 EXE 留在后台；单文件引导进程会随子进程退出。
    try:
        from src.proc_guard import kill_all

        kill_all()
    except Exception:  # noqa: BLE001
        pass
    if getattr(sys, "frozen", False):
        os._exit(int(exit_code))
    return int(exit_code)


def clean_update_helper(ready: Path) -> None:
    try:
        (ready.parent / "updater.exe").unlink(missing_ok=True)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main())
