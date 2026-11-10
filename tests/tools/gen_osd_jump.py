"""合成一段「画面烧录时间中途跳变 +84 秒」的测试视频（仅用于验证，不参与打包）。

用途：验证全片跳变扫描 / 跳变分段换算 / 跨跳变段截断。
生成 80 秒、30fps、640x360 的视频：第 40 秒起画面时间突然 +84 秒，
与现场「录像机对时」的表现一致。

运行： python tests/tools/gen_osd_jump.py
输出： output/osd_jump_test.mp4
"""
import datetime as dt
import os
import subprocess

from PIL import Image, ImageDraw, ImageFont

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
FF = os.path.join(_ROOT, "third_party", "ffmpeg", "ffmpeg.exe")
OUT = os.path.join(_ROOT, "output", "osd_jump_test.mp4")
BASE = dt.datetime(2026, 11, 8, 10, 0, 0)
FPS = 30
SECONDS = 80
JUMP_AT = 40.0          # 视频第 40 秒处，画面时间突然 +84 秒
DELTA = 84.0

font = ImageFont.truetype(r"C:\Windows\Fonts\arial.ttf", 30)
proc = subprocess.Popen(
    [FF, "-y", "-hide_banner", "-v", "error",
     "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "640x360", "-r", str(FPS), "-i", "-",
     "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", "-g", "30", OUT],
    stdin=subprocess.PIPE)

total = int(SECONDS * FPS)
for i in range(total):
    t = i / FPS
    shown = BASE + dt.timedelta(seconds=t + (DELTA if t >= JUMP_AT else 0.0))
    img = Image.new("RGB", (640, 360), (26, 34, 48))
    d = ImageDraw.Draw(img)
    d.text((24, 24), shown.strftime("%Y-%m-%d %H:%M:%S"), font=font, fill=(255, 255, 255))
    d.text((24, 90), f"frame {i}", font=font, fill=(150, 165, 185))
    d.rectangle([24, 150, 24 + int((i / total) * 560), 168], fill=(70, 130, 200))
    proc.stdin.write(img.tobytes())

proc.stdin.close()
proc.wait()
print("generated", OUT, "frames", total, "jump_at", JUMP_AT, "delta", DELTA)
