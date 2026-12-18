"""运行参数与持久化。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields

from .paths import config_dir

CONFIG_NAME = "settings.json"
ENCODER_CHOICES = (
    ("CPU（兼容）", "cpu"), ("硬件自动", "auto"),
    ("NVIDIA NVENC", "h264_nvenc"), ("Intel QSV", "h264_qsv"),
    ("AMD AMF", "h264_amf"), ("Windows MFT", "h264_mf"),
)

DEFAULT_ENCODER_PROFILES = {
    "cpu": {"quality": 18, "preset": "medium"},
    "h264_nvenc": {"quality": 20, "preset": "p6", "tune": "hq"},
    "h264_qsv": {"quality": 20, "preset": "medium"},
    "h264_amf": {"quality": 20, "preset": "high_quality", "rate_control": "qvbr"},
    "h264_mf": {"quality": 78, "preset": ""},
}


def default_encoder_profiles() -> dict[str, dict]:
    return {key: dict(value) for key, value in DEFAULT_ENCODER_PROFILES.items()}


def normalize_encoder_profiles(raw, *, legacy_crf=None, legacy_preset=None) -> dict[str, dict]:
    profiles = default_encoder_profiles()
    if isinstance(raw, dict):
        for key in profiles:
            value = raw.get(key)
            if isinstance(value, dict):
                profiles[key].update(value)
    else:
        if legacy_crf is not None:
            try:
                profiles["cpu"]["quality"] = max(1, min(100, int(legacy_crf)))
            except (TypeError, ValueError):
                pass
        if legacy_preset:
            profiles["cpu"]["preset"] = str(legacy_preset)
    return profiles


def encoder_profile(settings: "Settings", encoder: str) -> dict:
    key = encoder or "cpu"
    if key == "auto":
        key = settings.auto_encoder_choice or "cpu"
    source = settings.encoder_profiles if isinstance(settings.encoder_profiles, dict) else {}
    profile = dict(DEFAULT_ENCODER_PROFILES.get(key, DEFAULT_ENCODER_PROFILES["cpu"]))
    saved = source.get(key)
    if isinstance(saved, dict):
        profile.update(saved)
    return profile


@dataclass
class Settings:
    settings_rev: int = 6                        # 配置迁移版本，不参与业务流程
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
    visual_mode: str = "smart"
    fine_clock_before_start: bool = False
    visual_sensitivity: str = "normal"
    visual_checks: list = field(default_factory=lambda: [
        "clock", "drop", "jump", "freeze", "black", "sync", "join"])
    visual_gpu: bool = True
    visual_cache: bool = True
    anomaly_policy: str = "warn"
    min_tail: float = 30.0                # 尾段短于该秒数则并入上一段，0 表示不处理
    # 抽帧
    extract_frames: bool = True
    sampling_mode: str = "time"           # time（每 N 秒）| fps | frame | count
    frame_interval: float = 1.0           # time 模式：每 N 秒 1 张
    sampling_value: float = 0.0           # fps/frame/count 模式的参数，0 表示用该模式默认值
    skip_first_frame: bool = False
    quality_pct: int = 92                 # 图片质量 1~100，越大越清晰（内部换算 -q:v）
    image_format: str = "jpg"             # jpg | png
    dense_threshold: int = 240            # 单段张数超过该值时改用密集采样
    dense_frames_from_segment: bool = True  # 保留旧配置键，供独立抽帧使用
    combined_frames_from_segment: bool | None = None  # 分段时同时抽帧；旧配置沿用原选择
    frame_retries: int = 2                # 单张失败同参数重试次数（之后还有换 seek 口径与邻近帧/段文件兜底）
    scale_long: int = 0                   # 长边缩放像素，0 表示原始尺寸
    # 输出
    output_root: str = ""                 # 空表示 <程序目录>\output
    frames_output_root: str = ""           # 独立抽帧输出根；空表示写回各任务原目录
    container_mode: str = "mp4"           # 导出视频统一为 MP4
    concurrency: int = 4                  # 分段/抽帧输出路数
    scan_concurrency: int = 2             # 分段页时钟/码流扫描路数
    gpu_sessions: int = 0                 # 硬件编码并发；0=按设备自动（核显1/独显2）
    crf: int = 18
    preset: str = "medium"
    encoder_profiles: dict[str, dict] = field(default_factory=default_encoder_profiles)
    hardware_encoder: str = "cpu"         # cpu | auto | h264_nvenc | h264_qsv | h264_amf | h264_mf
    merge_encoder: str = ""               # 老配置没有独立选项时沿用原编码器
    merge_project_fps: float = 0.0        # 0=按四路多数自动；也可手动指定
    merge_concurrency: int = 2            # 合并页实际合成路数
    merge_scan_concurrency: int = 2       # 合并页帧率预检测路数
    auto_scan_after_merge: bool = False   # 整组合并完成后按素材套自动加入扫描队列
    auto_encoder_choice: str = ""          # 自动模式首次测速后持久化的实际编码器
    auto_encoder_signature: str = ""       # 硬件/驱动/FFmpeg签名，变化后重新测速
    encoder_trials: dict = field(default_factory=dict)  # 各编码器独立的实测并发档案
    custom_performance_profile: dict = field(default_factory=dict)
    eta_seconds_per_span: float = 0.0      # 跨启动保留的任务耗时/内容秒数
    eta_samples: int = 0
    base_wallclock: str = ""              # 视频 0 点对应的墙钟时间，可空
    verify_after: bool = True
    strict_end_osd: bool = False          # 成品验收读取末帧 OSD；默认仅验起始时间
    parallel_scan: bool = False           # 兼容原来的扫描优先设置
    merge_priority: bool = False
    detect_freezes: bool = False          # 深度扫描：检测画面冻结/卡顿
    freeze_min_duration: float = 0.5      # 冻结最短持续秒数
    switch_clear_tasks: bool = False      # 切换套时清空目标套任务与缓存
    keep_pts: bool = False                # 段文件保留画面时间轴（start_time=当天秒）；
                                          # 默认关闭：时间轴从 0 开始，播放器兼容性最好
    # 界面
    dark: bool = True
    performance_mode: str = "auto"       # auto（强制检测并自动填详情）| custom（手动）
    window_w: int = 1440
    window_h: int = 900
    preview_quality: int = 0             # 预览代理短边高度：0 原画（默认）/ 1080 / 720 / 540
    last_input_dir: str = ""
    last_output_dir: str = ""
    task_sheet_path: str = ""             # 已记住的拍摄表文件；文件失效时重新选择
    task_sheet_pinned: bool = False       # 固定拍摄表路径后不能取消
    batch_name_history: dict[str, list[str]] = field(default_factory=dict)
    batch_name_hidden: dict[str, list[str]] = field(default_factory=dict)
    last_manual_set: str = ""
    hidden_merge_sets: list[str] = field(default_factory=list)
    source_set_history: list[str] = field(default_factory=list)
    ui_split: str = ""                   # 四处分栏的尺寸 JSON：下次启动照原样恢复

    def __post_init__(self) -> None:
        self.encoder_profiles = normalize_encoder_profiles(self.encoder_profiles)
        self.encoder_profiles["cpu"]["quality"] = max(1, min(100, int(self.crf)))
        self.encoder_profiles["cpu"]["preset"] = str(self.preset or "medium")

    def frames_from_segment(self, *, standalone: bool) -> bool:
        if standalone:
            return True
        if self.combined_frames_from_segment is None:
            return self.dense_frames_from_segment
        return self.combined_frames_from_segment


def config_path() -> str:
    return os.path.join(config_dir(), CONFIG_NAME)


def action_base(text: str) -> str:
    """动作选项不带任务区分号，场地和天气不参与处理。"""
    value = text.strip()
    return re.sub(r"(?:-[1-9]\d*)+$", "", value).rstrip() or value


def clean_action_history(history):
    if not isinstance(history, dict):
        return {}
    if not isinstance(history.get("action"), list):
        return history
    actions = (action_base(v) for v in history["action"] if isinstance(v, str) and v.strip())
    return {**history, "action": list(dict.fromkeys(actions))[:30]}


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
    try:
        previous_rev = int(data.get("settings_rev") or 1)
    except (TypeError, ValueError):
        previous_rev = 1
    # 旧配置只有 -q:v（2~31），换算成 1~100；旧默认 2 会变成 100，不悄悄降画质
    if "quality_pct" not in data and data.get("jpg_quality") is not None:
        from .quality import qv_to_pct
        data["quality_pct"] = qv_to_pct(data["jpg_quality"])
    known = {f.name for f in fields(Settings)}
    for k, v in data.items():
        if k in known and v is not None:
            setattr(s, k, v)
    s.batch_name_history = clean_action_history(s.batch_name_history)
    s.encoder_profiles = normalize_encoder_profiles(
        data.get("encoder_profiles"),
        legacy_crf=data.get("crf"),
        legacy_preset=data.get("preset"),
    )
    cpu_profile = s.encoder_profiles["cpu"]
    s.crf = int(cpu_profile.get("quality", s.crf))
    s.preset = str(cpu_profile.get("preset", s.preset))
    if previous_rev < 5:
        # 绝对 PTS 会写成很大的 start_time，部分播放器会黑屏或打不开。
        # 旧配置统一迁到 0 起点；需要核对播放器时间轴时仍可在界面临时开启。
        s.keep_pts = False
    # 低画质只用于当前预览，启动时不自动生成代理。
    s.preview_quality = 0
    if isinstance(s.custom_performance_profile, dict):
        s.custom_performance_profile.pop("preview_quality", None)
    if "task_sheet_pinned" not in data and s.task_sheet_path:
        # 旧版“保存本次路径”没有单独锁定字段；迁移时按已固定处理。
        s.task_sheet_pinned = True
    s.settings_rev = 6
    if s.sampling_mode not in ("time", "fps", "frame", "count"):
        s.sampling_mode = "time"
    if s.image_format not in ("jpg", "png"):
        s.image_format = "jpg"
    if s.performance_mode in ("low", "standard"):
        # 旧版「强制低配 / 标准」统一迁移到新的「自定义」，保留用户原有参数；
        # 想回到自动检测时由界面重新选择「自动」。
        s.performance_mode = "custom"
    elif s.performance_mode not in ("auto", "custom"):
        s.performance_mode = "auto"
    if s.performance_mode == "custom":
        s.concurrency = 4
    encoders = tuple(key for _, key in ENCODER_CHOICES)
    if s.hardware_encoder not in encoders:
        s.hardware_encoder = "cpu"
    if s.merge_encoder not in encoders:
        s.merge_encoder = s.hardware_encoder
    try:
        s.merge_project_fps = float(s.merge_project_fps)
    except (TypeError, ValueError):
        s.merge_project_fps = 30.0
    if s.merge_project_fps < 0 or s.merge_project_fps > 240:
        s.merge_project_fps = 0.0
    try:
        s.merge_concurrency = int(s.merge_concurrency)
    except (TypeError, ValueError):
        s.merge_concurrency = 0
    if not 0 <= s.merge_concurrency <= 4:
        s.merge_concurrency = 0
    s.container_mode = "mp4"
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


def save_settings(s: Settings) -> bool:
    s.batch_name_history = clean_action_history(s.batch_name_history)
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(dict(asdict(s), preview_quality=0), f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def params_fingerprint(s: Settings) -> str:
    """只把影响切分结果的字段纳入指纹，界面尺寸等变化不应导致重跑。"""
    keys = (
        "time_base", "segment_mode", "seg_length", "custom_cuts", "custom_ranges",
        "precision_mode", "snap_policy", "min_tail", "container_mode", "crf", "preset",
        "hardware_encoder", "encoder_profiles", "keep_pts",
    )
    payload = {k: getattr(s, k) for k in keys}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]
