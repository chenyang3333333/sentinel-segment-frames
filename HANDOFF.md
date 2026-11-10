# HANDOFF — 哨兵分段抽帧

## 任务

把画面带烧录时间水印（OSD）的视频按**输入的时间段**切成多段，并对每段按「每 N 秒 1 张」抽帧。
核心约束：切出的段，画面时间、文件名时间码、清单记录、播放器时间轴四者一致，不丢帧、不重复。
交付形态：PyQt6 桌面工具（源码 + onedir 分发版）。

## 当前状态：可用，已验证

## 已完成

- **只有一条路径**：画面内置时间 + 时间段列表 + 精确重编码。原来的「时间基准 / 分段方式 / 切点精度 / 吸附策略 / 尾段并入」五个选项已从界面与代码中删除（视频内时间、固定等分、自定义切点三种口径下线）。
- **画面时间校准（四镜头等长等张数）**：输入时间秒级四舍五入到内置时间；起点用「OSD 秒跳变帧」换算成帧序号（整秒偏移 = 整数帧，不累积浮点误差）；段内帧数由 (止−起)×fps 算出后固定，`-frames:v` 硬约束；抽帧张数也按段内帧数算。四路镜头即使 PTS 起点/锚定残差不同，切出来帧数、时长、抽帧张数、文件名时间码全部一致。
- **主镜头 + 任务列表（合并成一个区，唯一入口）**：「分段」页只有一个分组框「本次任务」，从上到下是 `主镜头` 下拉 / 画面时间与规划提示 / `删除选中`、`清空` / 任务表格。时间段不再单独输入——在预览区标好起点和终点，点「设为终点」就直接成为一条任务（同一段 + 同一主镜头不重复加；换终点或换主镜头会另排一条），可排任意多条，点「开始处理」按顺序一次跑完；主镜头只在该条任务里生效，不落盘。任务列表随设置一起保存（`custom_ranges` 存各行时间段），下次启动自动恢复（主镜头恢复为「自动」）。
- **标记行**：预览下方 `标记片段 | 起点 | 设为起点 | → | 终点 | 设为终点 | 撤销 | 重置`。`设为终点` 即把这一段排进任务列表（两端吸附到整秒）；不设单独「清除」——`重置` 同时清空任务列表与首尾标记；`撤销` 按步回退——首尾标记与任务列表一起回到上一步（`_snapshot`/`_restore`，最多 60 步）。「设为终点」不用高亮配色。
- **其余镜头按自己的内置时间对齐**：主镜头定下的是**画面内置时间**（如 `18:03:30→18:03:40`），其余镜头各自读自己的 OSD 锚点，在各自的视频里找同一段内置时间再换算成自己的帧号（`worker._follow_master` → `_segs_following`）。四路 actual_start 各不相同（时钟差零点几秒），但每段画面水印秒数、帧数、抽帧张数完全一致。读不到本镜头 OSD 时退回照抄主镜头 PTS 并告警。
- **映射记录**：每次运行的批次根目录自动写 `映射记录.xlsx` + `.csv`，一行 = 任务/镜头/段，列为任务、时间段(内置)、主镜头、镜头、段号、画面起始(内置)、画面结束(内置)、本镜头起点(PTS)、本镜头终点(PTS)、帧数、抽帧张数、源文件、段文件。
- **一个按钮跑完整流程**：「开始处理」= 切分 → 逐段抽帧 → 写清单/报表；「抽帧」页的「同时抽帧」可关掉只切分。已切好/已抽过的段自动跳过（断点续跑），重复点不会重做。
- **跨镜头一致性对照**：跑完按段号横向比画面时间/帧数/抽帧张数，四路不一致直接红字点名（`段 01 帧数不一致：F=300, L=299`）；worker 另按 `interval_count(帧数)` 校验每段张数，算错即报。
- 保留全局时间码：段首 PTS 复原到原片位置（`-output_ts_offset`），播放器时间 = 画面 OSD 时间。
- 抽帧按绝对时间逐点精确 seek 源视频，文件名带 `HH-MM-SS-mmm` 时间码，附 `_index.csv`。
- 清单 `manifest.csv/json`、状态机 `state.json`、断点续跑（段与抽帧两级）、独立校验 `verify.py`。
- PyQt6 界面：**左右分栏**（左=队列+参数，右=播放器+时间轴+缩略图/日志）、自绘时间轴、缩略图网格、日志、进度。
- **真播放器**：QMediaPlayer + QVideoWidget（含音频、倍速、音量、拖动、前后 5 秒），无后端时自动降级 cv2 静帧。
- **标记片段**：播放器正下方一行「设为起点 / 设为终点」——设好终点即直接排进任务列表；首尾画在播放进度条与时间轴上（琥珀色区间 + 橙`起`绿`止`，可直接拖动微调，松手即入列），时间框保留手输回车（`18:03:30` 等多种写法），起止都填好就入列。
- **字体**：QSS 全部用 pt（基础 10pt，表头/状态栏 9pt），应用字体统一 Microsoft YaHei UI 10pt + `PreferFullHinting`，解决 px/pt 混用导致的字号不一与中文发虚。
- **时间区间记录表**：每条视频在任务目录自动生成 `时间区间记录.xlsx`（带标题/元信息/表头样式/冻结窗格）+ 同名 `.csv`（UTF-8 BOM）；抽帧完成后刷新抽帧张数。顶部「导出表格」可把当前规划直接另存为 Excel/CSV。
- 单实例保护（QSharedMemory），重复双击不出第二个窗口。
- 启动器零黑窗：`启动.bat` 用 `start` + `exit`，另有 `启动-无窗口.vbs`。
- PyInstaller onedir 分发版，内置 ffmpeg 与 QtMultimedia，支持 `--selftest` 排障。
- 授权守卫：所有界面入口首行 `if not allow_run(...): return`（`src/paths.py`，恒 True）。

## 验证证据（本次实测）

| 项 | 结果 |
|---|---|
| 单元测试 | 24 项全通过（`python -m unittest discover -s tests`） |
| 合成样片 | 300s / 1280×720 / 25fps / GOP 2s，画面 drawtext 烧录 `%{pts\:hms}` |
| 无损切 60s×5 | 每段 1500 包，首帧 PTS = 0/60/120/180/240，各段合计 7500 = 全片帧数 |
| 重编码 60s×5 | 每段 `nb_read_packets=1500`，Σ=7500，首帧 PTS = 目标 |
| OSD 核对 | 文件名 `00-02-15-000` ↔ 画面 `00:02:15.000`；`00-01-00-000` ↔ `00:01:00.000` |
| 时间段模式 | 输入 `00:00:00-00:01:00`、`00:02:00-00:03:00` → 2 段，60~120s 不输出 |
| 仅抽帧 | 复用清单，每段 12 张，manifest 回填 `frames_extracted` |
| 断点续跑 | 重跑同源同参：5 段全部跳过切分；再跑抽帧全部跳过 |
| 独立校验 | `python -m src.verify <目录>` 全部通过 |
| 异常场景 | 损坏文件/纯音频/缺失文件均明确报错不崩；长 GOP 10s + 5s 段报 6 个塌缩 |
| 分发版 | `--selftest` 输出 PyQt6/cv2/numpy/ffmpeg/QtMultimedia 全 OK，音频设备枚举正常 |
| 播放器 | 12s 样片：时长探测 12000ms、播放 1.2s 位置推到 1160ms、时间轴播放头同步 2.16s、seek 6s 生效、暂停复位 |
| 标记片段 | 画面时间模式：seek 16.6s 点「设为起点」、seek 26.4s 点「设为终点」→ 列表得 `18:03:30-18:03:40`，帧数 300/10.000s；同起点再设终点只更新不重复；拖「止」标记 2s → 更新为 `…-18:03:42` |
| 时间解析 | `5.10` / `5-10` / `5：10` / `5:10` / `00:05:10` / `310` 全部 = 310s；`1:02:03` = 3723s；非法输入正确报错 |
| 单实例 | 重复启动仅 1 个 pythonw 进程，第二次弹「程序已经在运行」 |
| 时间区间表 | 60s 样片切 2 段 → 任务目录出现 `时间区间记录.xlsx`(5.8KB) + `.csv`(342B)；段1 `0-20s/500帧`、段2 `30-54s/600帧`，与规划一致 |
| 表随抽帧刷新 | 仅抽帧任务复跑后，表中「抽帧张数」由 0 变为 4 / 5 |
| 界面导出 | 「导出表格」按当前规划生成 xlsx（含元信息 7 行×10 列），空规划时提示不崩溃 |
| 分发版 openpyxl | `--selftest` 输出 `openpyxl=OK 3.1.5`，体积 666MB |
| 画面时间校准 | 实拍四路（`E:\哨兵` F/L/R/B）输入 `18:03:29.6-18:03:40.4`、`18:03:45.4-18:03:54.6` → 日志「按内置时间校准：18:03:29.600-18:03:40.400 → 18:03:30-18:03:40」，规划显示「段帧数 300」 |
| 四镜头等长 | 四路各 2 段全部 `dur=10.000s`、`packets=300`，段文件名四路完全一致（`…_18-03-30-000__18-03-40-000.mp4` / `…_18-03-45-000__18-03-55-000.mp4`） |
| 四镜头等张数 | 抽帧间隔 2s → 每段 5 张，四路图片名逐张一致（`seg_0001_0001_18-03-30-000.jpg` … `_0005_18-03-38-000.jpg`） |
| 画面内容核对 | 抽帧首张画面 OSD = `2026-11-08 18:03:30`（F、L 两路目测一致），与文件名、报表「画面起始」一致 |
| 报表口径 | `时间区间记录.csv` 起始/结束时间列也改为画面时间（`18:03:30` / `18:03:40`），不再显示源内 PTS |
| 独立校验 | 4 个任务目录 `python -m src.verify` 全部通过（时间段模式不再误报「全片包数」差异） |
| 单元测试 | 41 项全通过（新增 6 项主镜头跟随：本镜头慢 1s 切点后移、快 2s 前移、无锚点回退、收拢、跳过、全空报错） |
| 各镜头按自己的内置时间 | 四路 actual_start 分别为 F 16.200 / L 16.300 / R 16.267 / B 16.167，抽帧首帧水印四路全部 `2026-11-08 18:03:30`（改前 L 是 18:03:29） |
| 多任务一次跑 | 任务1 `18:03:30-18:03:40` 主镜头 F、任务2 `18:03:45-18:03:55` 主镜头 R → 批次下两个任务目录，各 4 镜头；日志按任务分组报「4 个文件的每段画面时间、帧数、抽帧张数完全一致」 |
| 映射记录 | 批次根目录生成 `映射记录.xlsx` + `.csv`，8 条（2 任务 × 4 镜头），任务2 各行 PTS 为 31.167/31.200/31.267/31.300，内置时间均为 `18:03:45→18:03:55` |
| 兜底旧用法 | 任务列表为空但标记还在时点开始 → 按标记那段跑一条任务；两者都空则弹提示不让开跑 |
| 合并后流程 | `_probe/merge_flow_test.py`：旧控件（`ed_ranges`/`btn_add_job`/`btn_mark_add`）已不存在；手输起止回车即入列、重复段不重加、换主镜头另排一条、撤销/重置状态正确 |
| 合并后端到端 | `_probe/e2e_merged.py`：标记 `18:03:30-18:03:40` → 自动入列 → 开始处理，批次下 1 段 2 张（5s 间隔）+ 映射记录 |

## 抽帧能力（对齐甲方 v2.0 的口径，实现是我们自己的）

- **四种抽帧方式**（`src/sampling.py`，界面「抽帧 → 抽帧方式」）：
  `time` 每 N 秒 / `fps` 每秒 N 张 / `frame` 每 N 帧 / `count` 每段指定张数（按时间中点均匀分布）。
  张数一律由**段内帧数**推出来，四个镜头同段必然同张数；`time` 模式与改造前逐位一致（基线 diff 为空）。
- **质量刻度 1~100**（`src/quality.py`，默认 92 ≈ `-q:v 4`，100 ≈ `-q:v 2`）。旧配置的 `jpg_quality`（2~31）在 `load_settings` 里自动换算，旧默认 2 会变成 100，不悄悄降画质。
- **图片格式** jpg / png（png 走 `-compression_level 6`，不再给 `-q:v`）。换格式重抽后，`worker._purge_stale_frames` 清掉另一种扩展名的旧图，避免新旧混在一起。
- **密集采样**：单段张数 > `dense_threshold`（默认 240）且段长 ≥ 60s 时，用**源视频 + `-ss/-t` 窗口 + `fps` 滤镜 + `showinfo`** 一次解码；先写 `_dense_*.jpg`，过三道闸门（张数 / `showinfo` 的 pts_time 对采样点 / 首中尾三点与逐张 seek 的像素差 < 3.0）才改名成正式文件名，任一不过就**回退逐张 seek** 并在日志里说明。
- **容错**：单张失败同参数重试（默认 1 次），失败点写 `抽帧\seg_XXXX\_failures.csv`，该段 `state.json` 记 `status=partial`（下次重跑只补抽，不算已完成）；段结束时日志汇总缺帧数。
- **写入自检**：`src/preflight.py` 在开跑前对批次目录、任务目录、抽帧目录各写一个 1KB 探针并删除，失败直接报中文原因不开跑；顺带提示磁盘剩余不足 2GB。
- **命令行**：`python -m src.cli`（打包版 `哨兵分段抽帧命令行.exe`），参数见 `--help`；`--check` 只预演张数/策略/输出位置，`--only frames --task-dir <任务目录>` 复用已切好的段只补抽帧。退出码 0/1/2/3/130。双击 exe（无参数）仍只开窗。


## 关键实现位置

- 切点规划（纯算法，可单测）：`src/planner.py` → `plan_ranges` / `plan_copy` / `plan_encode`
- 无损分段命令：`src/segmenter.py` → `build_copy_cmd`（`-ss` 加半 tick、`-frames:v` 精确控帧、`-output_ts_offset`）
- 抽帧：`src/extractor.py` → `extract_segment`（默认并发 4 线程逐点 seek 源视频）、`extract_segment_dense` + `_gate_dense`（密集采样与三道闸门）、`ExtractResult`（图/失败清单/策略）
- 采样点与张数：`src/sampling.py` → `build_offsets` / `expected_count` / `count_for_step` / `strategy`（纯标准库，可单测）
- 质量与格式：`src/quality.py`（1~100 ↔ `-q:v`）；`src/preflight.py`（写入自检）
- 命令行：`src/cli.py`（argparse → `JobWorker` 同线程直跑，不重写引擎）
- 任务编排：`src/worker.py`（`task=segment|frames|both`）
- 输出布局：`src/manifest.py`（`make_batch_dir` 每次运行建一个 `批次_YYYYmmdd_HHMMSS` 目录；`camera_tag` 从文件名尾部取 F/L/R/B；`DIR_ORIGIN/DIR_SEGMENTS/DIR_FRAMES = 原视频/分段/抽帧`）
- 任务与映射：`src/worker.py` → `_task_dir`（批次下 `任务01_18-03-30__18-03-40_主F`）、`_segs_following`（按本镜头锚点重算切点）、`_write_mapping`；`src/report.py` → `write_mapping_report`（xlsx + csv）
- 画面时间锚定与校准：`src/clock.py` → `read_clock`（锚定）、`ClockAnchor.frame_of_epoch`（整秒→帧号）、`clock_ranges_to_pts`（秒级四舍五入 + 帧数固定 + 返回校准后的整秒区间）
- 时间区间表：`src/report.py`（`write_job_report` 写任务目录，`write_report` 给界面另存；xlsx 用 openpyxl，csv 用 utf-8-sig）

## 踩坑记录（改代码前必读）

1. **`-ss` 不能减 tick**：为防浮点跳帧而减一个 timebase tick，实测会退到**前一个关键帧**（整整早一个 GOP）。必须加半个 tick 余量。
2. **copy 模式 `-t` 会多带 1~2 帧**：`-t 60` 输出 1502 包。改用 `-frames:v N` 精确控帧，`-t` 只作上界保险，相邻段才严格衔接。
3. **`fps` / `select` 滤镜在带 edit list 的段文件上时间轴被重定位**：`fps=1/5` 首帧落在源 62.4s，`select` 偏移 4.92s，`setpts=PTS-STARTPTS` 也无效。抽帧改为逐点 seek 源视频。
4. **B 帧导致末包 pts ≠ 显示末帧**：相邻段校验曾误报 80ms 缺口。`first_last_pts` 改为取 pts 的 min/max。
5. **抽帧端点重复**：段尾那一秒属于下一段首帧，循环条件用 `abs_sec >= seg.end` 而非 `>`。
6. **bat 编码**：含中文路径字面量的 .bat 必须存成 GBK（`encoding="gbk"`），UTF-8 会让 cmd 解析出乱码路径。**不要用普通文本编辑器以 UTF-8 覆盖启动脚本。**
7. **黑色控制台窗口**：bat 最后一行直接调用 `pythonw` 时，cmd 会等 pythonw 退出而**常驻黑窗**。改成 `start "" "%PYW%" "%~dp0main.py"` + `exit /b 0` 立即返回。pythonw 本身是 GUI 子系统，`start` 对它可靠。
8. **`.vbs` 经 explorer 启动在本机不生效**：`explorer.exe 启动-无窗口.vbs` 后进程数不增加。VBS 保留作备用，日常入口用 bat。
9. **输出布局**：每次点「开始处理」新建批次目录（`批次_YYYYmmdd_HHMMSS`，同秒再加 `_2`）；批次下每条任务一个子目录（`任务01_18-03-30__18-03-40_主F`），任务下每镜头一个子文件夹，内含 `原视频/分段/抽帧` 三件套；原视频同盘用 `os.link` 硬链接、跨盘才 `shutil.copy2`（多任务会各复制一份，注意磁盘）。批次内的 `state.json` 仍可用于中断后续跑，但跨批次不复用（旧批次原样保留）。
10. **多任务必须每任务重置状态**：`run()` 每进入一条任务要清 `self._master` 与 `self._tags`，否则上一条任务的主镜头切点会被下一条误用、同名镜头目录会被加 `_2` 后缀。
10. 抽帧状态要记录 `interval`，否则改间隔后不会重抽、不改间隔又无法跳过。
11. **离屏测试会污染配置**：`QT_QPA_PLATFORM=offscreen` 下窗口尺寸只有 800×800，closeEvent 会把 1120×740 写回 `config/settings.json`；测试脚本关窗后要让位真实尺寸，测试用的 `custom_ranges` 也要清掉。
12. **OSD 锚定残差 0~1 帧**：`offset = 秒边界 - 跳变帧PTS` 只是近似（跳变帧真实 OSD 时间在边界后 0~1 帧内），用 `osd_epoch_at(PTS)` 反推段首画面时间会各自差 3~15ms，四镜头文件名不统一。段文件名、清单、报表必须用**校准后的整秒**（`clock_ranges_to_pts` 返回的 pairs），不要反推。
13. **校验别拿 actual_start 比**：按画面时间切分的段文件首帧 PTS 是画面时间（ts_offset），`verify_segment` / `verify.py` 要用 `ts_offset`（`seg.ts_base`）作期望值，否则每段都误报「首帧 PTS ≠ 期望」。
14. **`18:03:29.6` 不是 29 秒 6 毫秒**：`parse_clock_value` 的 4 段式按小数位数换算（1 位=十分之一秒，3 位=毫秒），否则用户输入的半秒会被当成 6ms。
15. **`shutil.rmtree` 在本次环境会被安全策略拦截**（>50 个文件），批量验证改用「每次生成新目录」而不是删旧目录。
16. **`cv2.imread` 读不了中文路径**：闸门的像素比对必须 `np.frombuffer + cv2.imdecode`，否则恒返回差异 999，导致密集采样永远回退。
17. **密集采样的收益取决于张数**：600s 段 300 张时稀疏 21.0s、密集 19.0s（1.1x，刚好在阈值附近打平）；同样的段抽 3000 张（0.2s 间隔）时稀疏 211.9s、密集 45.9s（4.6x，时间戳偏差 0.0000s）。所以 `dense_threshold=240` 是合理下限，别指望小段有收益。
18. **`-ss` 会把滤镜时间轴重定位**：段文件 start_time 是画面时间（如 65010s），带 `-ss` 窗口时 ffmpeg 会按 start_time 相对寻址，`fps` 滤镜输出的 pts 从 0 起，所以我们的密集命令在段文件上也能对上；闸门 2 用 pts_time 对采样点，能拦住任何漂移（实测人为挪 1 秒即被拒）。
19. **换格式重抽要清旧图**：跳过判定只认当前扩展名，重抽成功后删除另一种扩展名的图，否则目录里 jpg+png 混放、下次张数校验又失败。
20. **QSS 接管控件后原生箭头/对勾就不画了**：只要给 `QSpinBox/QComboBox/QCheckBox` 写过 border/padding，
    就必须自己补 `::up-button/::down-button/::up-arrow/::down-arrow/::drop-down/::indicator:checked`，
    否则症状是「箭头看得见但命中区只有几像素」「勾选框只剩一块蓝色没有√」。
    本项目在 `src/ui/styles.py` 用 QPainter 现画 7 张 32×32 PNG（上/下箭头、各自禁用态、对勾、下拉三角、其禁用态）
    落到 `config/_ui/*_v1.png`（不可写退回 `%TEMP%\sentinel_ui`），`dark_qss()` 把占位符替换成路径。
21. **数字框按钮不要写 `height: 50%`**：实测会让下箭头被挤没、点「下」反而 +1。
    只给 `subcontrol-position: top/bottom right` + `width: 21px`，Qt 才会上下各占一半。
    命中验证用 `_probe/ui_controls_hit.py`（QTest 真实坐标点击 4 个数字框上下、3 个下拉三角、2 个复选框）。

## 下一步 / 可选优化

- 接入 `D:\工具\控制台`：只替换 `src/paths.py` 的 `allow_run` 函数体，调用点不动。
- 体积优化：ffmpeg 重复运行库已去掉（省约 187MB）。若要继续瘦，可排除 cv2 的 ffmpeg 插件 DLL，或预览改纯 ffmpeg 管道后整体排除 cv2。
- 若需要「按绝对整点抽帧」（00:00:00、00:00:05…）而非「相对段首」，在 `extractor.extract_segment` 里改 `abs_sec` 的计算方式。

## 打包

- `打包.bat` → `sentinel.spec`（onedir）：同时产出 `哨兵分段抽帧.exe`（窗口版）与 `哨兵分段抽帧命令行.exe`（console 版），两者共用同一份 `_internal\`。
- spec 里 `_drop_ffmpeg_dupes(a.binaries)` 会把根目录那份重复的 ffmpeg 运行库删掉（约 187MB）；ffmpeg.exe 与 DLL 同目录，加载器优先取 exe 所在目录，不需要注入 PATH。
- spec 里必须保留 `collect_data_files("rapidocr_onnxruntime")` 与 `collect_submodules(...)`：OCR 的 `config.yaml`、`models\*.onnx` 放在包目录内按相对路径读取，漏了就表现为「打包后读不出画面时间」。
- 若 `dist\哨兵分段抽帧\` 已存在且被运行中的 exe 占用，先把旧目录改名再打包；PyInstaller 收尾删除旧目录会被安全策略拦（bulk delete）。
- 打包后必验证：`哨兵分段抽帧.exe --selftest`，读 `logs\selftest.txt`，要求 `rapidocr_onnxruntime=OK`、`onnxruntime=OK`、`rapidocr_engine=OK`、ffmpeg 路径指向 `_internal\third_party\ffmpeg`；再用 `哨兵分段抽帧命令行.exe ... --check` 与一次真实抽帧确认读得到画面时间。

## 自建目录（工具生成，非源码）

> 2026-11-09 已全量清理（10.9GB → 963MB）：`_probe\`、`build\`、`dist_next\`、`dist\_stage1\` 与 7 个 `dist\哨兵分段抽帧_旧_*` 备份均已删除；基线 csv 迁至 `tests\baseline_p0\`（16 个，48KB，供回归对照）。

- `dist\哨兵分段抽帧\` 553MB（2026-11-09 v1.0.1 重打，含界面美化与时间轴修复）：分发版 `哨兵分段抽帧.exe`。**onedir 模式，必须整个文件夹一起拷贝**，单独拿 exe 会在目标机报缺 `_internal`；ffmpeg、OCR 模型都在 `_internal\` 里。
- `dist\哨兵分段抽帧_v1.0.1_win64_20261109.zip`（v1.0.0 已删，段文件时间轴修复版）：上述目录的分发压缩包（376 文件，zipfile.testzip 通过），直接发给别的电脑解压即用。
- `third_party\ffmpeg\` 181MB：必需的 ffmpeg/ffprobe 与运行库。
- `output\`：默认输出根目录。
- `config\settings.json`：参数持久化。

## 版本管理（本地 git）

- 2026-11-09 初始化：`git init`，首次提交 `e6bacd1`（53 个文件），仓库身份 repo 级配置为 `sentinel-dev <sentinel@localhost>`，未配置远程。
- 纳入版本库：`main.py`、`src\`、`tests\`（含 `tests\baseline_p0\` 16 个回归基线）、`sentinel.spec`、`requirements.txt`、`README.md`、`HANDOFF.md`、`.gitignore`、`打包.bat`、三个启动脚本。
- 不入库（见 `.gitignore`）：`dist\`、`build\`、`_probe\`、`output\`、`logs\`、`third_party\`（181MB 二进制）、`config\settings.json`、`config\_ui\`、`config\clock_cache.json`、`.workbuddy\`、`.stfolder\`。
- 拿到仓库后要跑起来还需：`pip install -r requirements.txt`，并把 `third_party\ffmpeg\`（ffmpeg.exe/ffprobe.exe + 运行库）放回原位，否则切段与读画面时间不可用。
- 常用：`git log --oneline`、`git status`、`git diff`。提交前先跑 `python -m unittest discover -s tests`（62 项）。

## 已修复：段文件「电影和电视」打不开（2026-11-09）

- 根因：段文件写 `-output_ts_offset <画面时间当天秒>`，`start_time=64998s`（18:03:18），
  Windows「电影和电视」等播放器对超大 start_time 兼容差，表现为黑屏/打不开。
- 修复：新增 `Settings.keep_pts`（**默认 False**，段文件时间轴从 0 开始），界面「输出」页有勾选框
  「段文件保留画面时间轴（部分播放器打不开，默认关闭）」，CLI 对应 `--keep-pts`。
- 改动：`src/config.py`（字段）、`src/worker.py`（`absolute_ts=s.keep_pts` + 校验期望 PTS）、
  `src/manifest.py`（`SegmentRow.pts_start` 记录实际写入基准）、`src/verify.py`（优先 pts_start，
  旧清单无该字段回退 ts_offset→actual_start，向后兼容）、`src/ui/main_window.py`、`src/cli.py`。
- 验证：默认切段 start_time=0.066s、时长 3.000s、独立校验通过；`--keep-pts` 切段
  start_time=64998s、独立校验通过；模拟无 pts_start 的旧清单校验通过；62 项单测通过；
  打包版 `--selftest` 全 OK 且实切 start_time=0.066s。
- 注意：**修复前切好的段仍是旧时间轴**，要么重切，要么用 PotPlayer/ffmpeg 播放；
  画面时间不受影响（文件名、清单、烧录水印都在）。

## 已修复：段文件内部时间轴起止不准（2026-11-10）

- 现象：段文件 `start_time=0.066016`（不是 0），`duration=3.000` 但末帧 PTS=`3.032682`，
  即末尾 2 帧超出容器声明时长（部分播放器直接丢弃），开头又多出 66ms 空档。
- 根因：重编码默认带 B 帧（x264 bframes=3），首帧 DTS 为负，muxer 的
  `-avoid_negative_ts make_zero` 把整条时间轴后移 2 帧（2/30s=0.0667s），而
  容器时长按 `帧数/fps` 算出 3.000，两者不一致。
- 修复：`src/segmenter.py` 的 `build_encode_cmd` 增加 `-bf 0`（重编码段一律不含 B 帧）。
  代价：同画质体积约 +4%（实测 3s 段 1.61MB → 1.68MB），换来帧级可定位的时间轴，
  对取证截取更有利（每帧都可作参考帧，剪辑软件逐帧定位不漂）。
- 验证（B 镜头 18:03:18-18:03:21，30fps）：
  - 3s 段：`start_time=0.000000`、`duration=3.000000`、90 帧、末帧 `2.966667`；
  - 30s 段：`0.000000 / 30.000000`、900 帧、末帧 `29.966667`；
  - 帧级比对（PSNR）：段首帧=源片第 125 帧（4.1667s=18:03:18.000，48.18dB），
    段末帧=源片第 214 帧，内容与请求区间逐帧对齐；
  - `--keep-pts`：`64998.000000 → 65000.966667`，同样精确；
  - 复制模式：`start_time=0`，时长 3.0059s（保留源 VFR 时间戳，正常）；
  - 62 项单测通过，独立校验 `src.verify` 全通过。
- 注意：**修复前切出的段仍是旧时间轴**，需重切；旧段可用 PotPlayer 播放。
