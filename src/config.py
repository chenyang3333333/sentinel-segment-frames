"""运行参数与持久化。"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field, fields

from .paths import config_dir

CONFIG_NAME = "settings.json"


@dataclass
class Settings:
    # 分段
    time_base: str = "clock"             # clock（画面内置时间）| media（视频内时间）
    segment_mode: str = "ranges"         # ranges | fixed | custom
    seg_length: float = 600.0            # 固定段长（秒）
    custom_cuts: str = ""                # 自定义切点文本，每行一个时间
    custom_ranges: str = ""              # 时间段文本，每行 起-止
    job_nos: list = field(default_factory=list)     # 与 custom_ranges 逐行对应的任务编号
    job_names: list = field(default_factory=list)   # 同上，任务名称（导出 Excel 配对用）
    precision_mode: str = "copy"          # copy（无损流复制）| encode（精确重编码）
    snap_policy: str = "floor"            # floor | nearest | ceil
    land_frames: bool = True              # 按画面时间逐帧落点（抵消录像机对时跳变、丢帧）
    scan_jumps: bool = True               # 全片扫描画面时钟跳变，换算按跳变分段
    min_tail: float = 30.0                # 尾段短于该秒数则并入上一段，0 表示不处理
    # 抽帧
    extract_frames: bool = True
    sampling_mode: str = "time"           # time（每 N 秒）| fps | frame | count
    frame_interval: float = 5.0           # time 模式：每 N 秒 1 张
    sampling_value: float = 0.0           # fps/frame/count 模式的参数，0 表示用该模式默认值
    skip_first_frame: bool = False
    quality_pct: int = 92                 # 图片质量 1~100，越大越清晰（内部换算 -q:v）
    image_format: str = "jpg"             # jpg | png
    dense_threshold: int = 240            # 单段张数超过该值时改用密集采样
    frame_retries: int = 2                # 单张失败同参数重试次数（之后还有换 seek 口径与邻近帧/段文件兜底）
    scale_long: int = 0                   # 长边缩放像素，0 表示原始尺寸
    # 输出
    output_root: str = ""                 # 空表示 <程序目录>\output
    container_mode: str = "auto"          # auto | mp4 | mkv | ts
    concurrency: int = 2                  # 无损模式并发段数
    crf: int = 20
    preset: str = "medium"
    base_wallclock: str = ""              # 视频 0 点对应的墙钟时间，可空
    verify_after: bool = True
    keep_pts: bool = False                # 段文件保留画面时间轴（start_time=当天秒）；
                                          # 关闭时时间轴从 0 开始（播放器兼容性最好）
    # 界面
    dark: bool = True
    window_w: int = 1440
    window_h: int = 900
    preview_quality: int = 0             # 预览代理短边高度：0 原画 / 1080 / 720 / 540
    last_input_dir: str = ""
    last_output_dir: str = ""
    ui_split: str = ""                   # 四处分栏的尺寸 JSON：下次启动照原样恢复


def config_path() -> str:
    return os.path.join(config_dir(), CONFIG_NAME)


def load_settings() -> Settings:
    s = Settings()
    path = config_path()
    if not os.path.exists(path):
        return s
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return s
    data = data or {}
    # 旧配置只有 -q:v（2~31），换算成 1~100；旧默认 2 会变成 100，不悄悄降画质
    if "quality_pct" not in data and data.get("jpg_quality") is not None:
        from .quality import qv_to_pct
        data["quality_pct"] = qv_to_pct(data["jpg_quality"])
    known = {f.name for f in fields(Settings)}
    for k, v in data.items():
        if k in known and v is not None:
            setattr(s, k, v)
    if s.sampling_mode not in ("time", "fps", "frame", "count"):
        s.sampling_mode = "time"
    if s.image_format not in ("jpg", "png"):
        s.image_format = "jpg"
    return s


def sampling_arg(s: Settings) -> float:
    """当前抽帧模式实际用的参数值（time 模式就是 frame_interval）。"""
    if s.sampling_mode == "time":
        return float(s.frame_interval)
    v = float(s.sampling_value or 0)
    if v > 0:
        return v
    return {"fps": 1.0, "frame": 25.0, "count": 20.0}.get(s.sampling_mode, 5.0)


def set_sampling_arg(s: Settings, value: float) -> None:
    """把界面参数写回配置：time 模式仍以 frame_interval 为唯一真值。"""
    if s.sampling_mode == "time":
        s.frame_interval = float(value)
    else:
        s.sampling_value = float(value)


def save_settings(s: Settings) -> None:
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(asdict(s), f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def params_fingerprint(s: Settings) -> str:
    """只把影响切分结果的字段纳入指纹，界面尺寸等变化不应导致重跑。"""
    keys = (
        "time_base", "segment_mode", "seg_length", "custom_cuts", "custom_ranges",
        "precision_mode", "snap_policy", "min_tail", "container_mode", "crf", "preset",
    )
    payload = {k: getattr(s, k) for k in keys}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]
