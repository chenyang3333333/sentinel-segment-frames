# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：同时生成目录版和单文件版，内置 FFmpeg 与 OCR 模型。

仅打包客户端（双击开窗，console=False），无命令行入口。
"""
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(os.getcwd())
APP_ICON = os.path.join(ROOT, "assets", "sentinel.ico")
FF_DIR = os.path.join(ROOT, "third_party", "ffmpeg")
FF_FILES = sorted(os.listdir(FF_DIR))
FF_NAMES = {n.lower() for n in FF_FILES}
binaries = [(os.path.join(FF_DIR, n), "third_party/ffmpeg") for n in FF_FILES]

# rapidocr 把 config.yaml 与 models/*.onnx 放在包目录里，运行时按包路径读，
# 必须原样带进 _internal\rapidocr_onnxruntime\，否则打包后读 OSD 会报找不到模型
ocr_datas = collect_data_files("rapidocr_onnxruntime")
ocr_hidden = collect_submodules("rapidocr_onnxruntime")

a = Analysis(
    ["main.py"],
    pathex=[ROOT],
    binaries=binaries,
    datas=[*ocr_datas, (APP_ICON, "assets")],
    hiddenimports=["cv2", "openpyxl", "openpyxl.styles", "openpyxl.utils",
                   "onnxruntime", "onnxruntime.capi._pybind_state"] + ocr_hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pandas", "scipy", "PyQt5", "PySide6"],
    noarchive=False,
)


def _drop_ffmpeg_dupes(toc):
    """ffmpeg 的 DLL 已在 third_party\ffmpeg 里，根目录那份是重复的（约 187MB）。

    ffmpeg.exe 与这些 DLL 同目录，Windows 加载器优先取 exe 所在目录，
    所以只需保留 third_party 下那一份。
    """
    kept, dropped, dropped_icu = [], 0, 0
    for dest, src, kind in toc:
        dest_posix = dest.replace("\\", "/")
        base = os.path.basename(dest).lower()
        if dest_posix.startswith("third_party/ffmpeg/"):
            kept.append((dest, src, kind))
            continue
        if base in FF_NAMES:
            dropped += 1
            continue
        # 打包机的 PATH 可能把 Poppler 自带的新版 ICU 误收进来，和 Qt 依赖冲突。
        # 旧分发版也不带 ICU，由 Windows 系统组件提供。
        if base.startswith("icu") and base.endswith(".dll"):
            dropped_icu += 1
            continue
        kept.append((dest, src, kind))
    if dropped:
        print(f"[spec] 去掉 {dropped} 个重复的 ffmpeg 运行库文件")
    if dropped_icu:
        print(f"[spec] 排除 {dropped_icu} 个外部 ICU 依赖，使用 Windows 系统组件")
    return kept


a.binaries = _drop_ffmpeg_dupes(a.binaries)

pyz = PYZ(a.pure)

gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="哨兵分段抽帧",
    icon=APP_ICON,
    debug=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    gui,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="哨兵分段抽帧",
)

onefile = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="哨兵分段抽帧_单文件",
    icon=APP_ICON,
    debug=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
