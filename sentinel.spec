# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：onedir 模式，内置 ffmpeg 全套运行库与 OCR 模型。

两个入口共用同一份 _internal：
    哨兵分段抽帧.exe         双击开窗（console=False）
    哨兵分段抽帧命令行.exe   带参数批量处理（console=True）
"""
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(os.getcwd())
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
    datas=ocr_datas,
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
    kept, dropped = [], 0
    for dest, src, kind in toc:
        dest_posix = dest.replace("\\", "/")
        if dest_posix.startswith("third_party/ffmpeg/"):
            kept.append((dest, src, kind))
            continue
        if os.path.basename(dest).lower() in FF_NAMES:
            dropped += 1
            continue
        kept.append((dest, src, kind))
    if dropped:
        print(f"[spec] 去掉 {dropped} 个重复的 ffmpeg 运行库文件")
    return kept


a.binaries = _drop_ffmpeg_dupes(a.binaries)

pyz = PYZ(a.pure)

gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="哨兵分段抽帧",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="哨兵分段抽帧命令行",
    debug=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    gui,
    cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="哨兵分段抽帧",
)
