"""命令行入口：批量切分与抽帧，参数口径与图形界面一致。

用法示例（打包版把 python -m src.cli 换成 哨兵分段抽帧命令行.exe）：
    python -m src.cli E:\\哨兵\\*.mp4 -o D:\\out --ranges 18:03:30-18:03:40
    python -m src.cli E:\\哨兵 -o D:\\out --ranges 18:03:30-18:03:40 --mode fps --value 1
    python -m src.cli E:\\哨兵\\F.mp4 --ranges 18:03:30-18:03:40 --check
    python -m src.cli E:\\哨兵\\F.mp4 --task-dir D:\\out\\批次_x\\任务01_... --only frames

退出码：0 全成功 / 1 有失败 / 2 参数或无输入 / 3 环境不可用（ffmpeg、目录不可写）/ 130 中断。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

VIDEO_EXT = (".mp4", ".mov", ".mkv", ".ts", ".avi", ".m4v", ".flv", ".wmv")
EXIT_OK, EXIT_PARTIAL, EXIT_USAGE, EXIT_ENV, EXIT_INTERRUPT = 0, 1, 2, 3, 130


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="哨兵分段抽帧",
        description="按画面内置时间批量切段并抽帧（与界面同一套引擎）",
    )
    p.add_argument("inputs", nargs="*", help="视频文件或目录（目录会递归找视频）")
    p.add_argument("-o", "--out", default="", help="输出根目录，默认程序目录下的 output")
    p.add_argument("--ranges", default="",
                   help="时间段：可写 18:03:30-18:03:40 或 180330-180340 或 "
                        "18时03分30秒-18时03分40秒，多段用逗号或分号分隔")
    p.add_argument("--master", default="", help="主镜头：文件路径，或镜头标识 F/L/R/B")
    p.add_argument("--mode", default="time", choices=["time", "fps", "frame", "count"],
                   help="抽帧方式：time 每N秒 / fps 每秒N张 / frame 每N帧 / count 每段N张")
    p.add_argument("--value", type=float, default=None, help="配合 --mode 的参数值")
    p.add_argument("--format", default="jpg", choices=["jpg", "png"], help="图片格式")
    p.add_argument("--quality", type=int, default=None, help="图片质量 1~100（默认 92）")
    p.add_argument("--encoder", default=None,
                   choices=["cpu", "auto", "h264_nvenc", "h264_qsv",
                            "h264_amf", "h264_mf"],
                   help="视频编码器；默认 CPU，硬件失败自动回退")
    p.add_argument("--scale", type=int, default=None,
                   help="长边像素 0/1920/1280/640，0 表示原始尺寸")
    p.add_argument("--skip-first", action="store_true", help="跳过每段首帧")
    p.add_argument("--dense-threshold", type=int, default=None,
                   help="单段张数超过该值改用一次解码（默认 240，0 表示禁用）")
    p.add_argument("--retries", type=int, default=None, help="单张失败重试次数（默认 1）")
    p.add_argument("--only", default="both", choices=["both", "segment", "frames"],
                   help="只切段 / 只抽帧 / 都做")
    p.add_argument("--task-dir", default="",
                   help="复用已有任务目录（配合 --only frames，只补抽帧不重切）")
    p.add_argument("--no-keep-pts", action="store_true",
                   help="段文件时间轴从 0 开始；默认保留画面时间轴")
    p.add_argument("--no-land", action="store_true",
                   help="不做画面时间逐帧落点校正（默认会校正，抵消录像机对时跳变与丢帧）")
    p.add_argument("--no-scan", action="store_true",
                   help="不扫描全片画面时钟跳变（默认扫描，换算按跳变分段，跨跳变段按真实内容收短）")
    p.add_argument("--check", action="store_true", help="只预演：打印张数、策略与输出位置")
    p.add_argument("--json", action="store_true", help="结束时输出 JSON 摘要")
    p.add_argument("--quiet", action="store_true", help="不打印过程日志")
    return p


def _expand(inputs: list[str]) -> list[str]:
    files: list[str] = []
    for item in inputs:
        if os.path.isdir(item):
            for root, _dirs, names in os.walk(item):
                for n in sorted(names):
                    if n.lower().endswith(VIDEO_EXT):
                        files.append(os.path.join(root, n))
        elif os.path.isfile(item):
            files.append(item)
    return files


def _pick_master(files: list[str], master: str) -> str:
    if not master:
        return ""
    if os.path.isfile(master):
        return master
    from .manifest import camera_tag

    want = master.strip().upper()
    for path in files:
        if camera_tag(path).upper() == want:
            return path
    return ""


def _apply_args(s, args) -> None:
    from .config import set_sampling_arg

    s.sampling_mode = args.mode
    if args.value is not None:
        set_sampling_arg(s, args.value)
    if args.out:
        s.output_root = args.out
    s.image_format = args.format
    if args.quality is not None:
        s.quality_pct = max(1, min(100, args.quality))
    if args.encoder:
        s.hardware_encoder = args.encoder
    if args.scale is not None:
        s.scale_long = args.scale
    if args.skip_first:
        s.skip_first_frame = True
    if args.dense_threshold is not None:
        s.dense_threshold = max(0, args.dense_threshold)
    if args.retries is not None:
        s.frame_retries = max(0, min(3, args.retries))
    s.extract_frames = args.only != "segment"
    if args.no_keep_pts:
        s.keep_pts = False
    if args.no_land:
        s.land_frames = False
    if args.no_scan:
        s.scan_jumps = False


def _check(files: list[str], ranges_text: str, s) -> int:
    """预演：不落盘，只报「每段多少张、用哪种策略、会写到哪里」。"""
    from . import sampling
    from .config import sampling_arg
    from .paths import output_root
    from .probe import probe_media
    from .timecode import parse_clock_ranges

    arg = sampling_arg(s)
    spans: list[tuple[float, float]] = []
    if ranges_text:
        try:
            spans = parse_clock_ranges(ranges_text.replace(";", ",").replace("；", ","))
        except ValueError as exc:
            print(f"时间段有误：{exc}", file=sys.stderr)
            return EXIT_USAGE
    out = s.output_root or output_root()
    print(f"输出根目录：{out}")
    print(f"抽帧方式：{s.sampling_mode}　参数：{arg:g}　格式：{s.image_format}　"
          f"质量：{s.quality_pct}")
    print(f"时间段：{len(spans)} 段" + ("" if spans else "（空，运行时按任务列表）"))
    ok = True
    for path in files:
        try:
            info = probe_media(path)
        except Exception as exc:  # noqa: BLE001
            print(f"[失败] {os.path.basename(path)}：{exc}")
            ok = False
            continue
        print(f"\n{os.path.basename(path)}　{info.width}x{info.height}　"
              f"{info.fps_float:g}fps　{info.duration:.2f}s")
        if not spans:
            continue
        for i, (start, end) in enumerate(spans, 1):
            dur = end - start
            if dur <= 0:
                continue
            frames = int(dur * info.fps_float)
            n = sampling.expected_count(s.sampling_mode, arg, dur, frames,
                                        info.fps_float, s.skip_first_frame)
            strat = sampling.strategy(s.sampling_mode, arg, dur, frames,
                                      info.fps_float, s.dense_threshold)
            print(f"  段{i:02d} {dur:.0f}s → {n} 张（{'密集' if strat == 'dense' else '逐张'}）")
    return EXIT_OK if ok else EXIT_PARTIAL


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    files = _expand(args.inputs)
    if not files:
        print("没有可处理的视频：请传入文件或目录", file=sys.stderr)
        return EXIT_USAGE
    if args.task_dir:
        if not os.path.isdir(args.task_dir):
            print(f"任务目录不存在：{args.task_dir}", file=sys.stderr)
            return EXIT_USAGE
        if args.only == "both":
            args.only = "frames"

    from .config import load_settings, sampling_arg
    from .preflight import PreflightError, check_writable
    from .paths import output_root

    s = load_settings()
    _apply_args(s, args)

    if args.check:
        return _check(files, args.ranges, s)

    # 环境检查：找不到 ffmpeg 或目录不可写，直接退出码 3
    from .ffmpeg_bin import ffmpeg_path

    try:
        ffmpeg_path()
    except Exception as exc:  # noqa: BLE001
        print(f"环境不可用：{exc}", file=sys.stderr)
        return EXIT_ENV
    root = s.output_root or output_root()
    try:
        check_writable(root, "输出根目录")
    except PreflightError as exc:
        print(f"环境不可用：{exc}", file=sys.stderr)
        return EXIT_ENV

    from PyQt6.QtCore import QCoreApplication

    from .worker import JobWorker

    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
    master = _pick_master(files, args.master)
    if args.master and not master:
        print(f"主镜头没匹配到：{args.master}", file=sys.stderr)
        return EXIT_USAGE
    ranges_text = args.ranges.replace(";", ",").replace("；", ",")
    jobs = [{"ranges": ranges_text, "master": master, "label": ""}]
    batch_dir = os.path.dirname(args.task_dir.rstrip("\\/")) if args.task_dir else ""

    worker = JobWorker(files, s, root, task=args.only, batch_dir=batch_dir,
                       master=master, jobs=jobs,
                       job_dirs=[args.task_dir] if args.task_dir else None)

    result = {"ok": False, "message": "", "files": len(files), "mode": s.sampling_mode,
              "value": sampling_arg(s), "format": s.image_format,
              "quality": s.quality_pct, "out": batch_dir or root}
    logs: list[str] = []

    def _log(level: str, msg: str) -> None:
        logs.append(f"[{level}] {msg}")
        if not args.quiet:
            print(msg, flush=True)

    def _finished(ok: bool, msg: str) -> None:
        result["ok"] = ok
        result["message"] = msg

    worker.log_signal.connect(_log)
    worker.finished_all.connect(_finished)
    try:
        worker.run()                     # 直接跑，不额外起线程
    except KeyboardInterrupt:
        worker.cancel()
        if not args.quiet:
            print("已中断", file=sys.stderr)
        return EXIT_INTERRUPT

    if args.json:
        if not args.quiet:
            result["logs"] = logs[-40:]
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not args.quiet:
        print(result["message"])
    return EXIT_OK if result["ok"] else EXIT_PARTIAL


if __name__ == "__main__":
    sys.exit(main())
