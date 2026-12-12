# -*- coding: utf-8 -*-
"""视频抽帧：ffmpeg 定点跳转，只解码需要的瞬间，不整片解码。

关键点：`-ss` 放在 `-i` 之前走关键帧快速定位，4GB 的片子单帧也在毫秒级；
若整片用 fps 滤镜顺序解码，一个 4GB 视频要几分钟，会直接超时。
全程 PNG 走管道，不落盘。
"""
import io
import re
import subprocess

from PIL import Image

from . import paths

PNG_SIG = b"\x89PNG\r\n\x1a\n"
_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)")
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def probe_duration(path, timeout=25):
    """用 ffmpeg -i 读时长（不依赖 ffprobe）。失败返回 0。"""
    try:
        p = subprocess.run([paths.FFMPEG, "-hide_banner", "-i", path],
                           capture_output=True, timeout=timeout, creationflags=_FLAGS)
        m = _DUR_RE.search(p.stderr.decode("utf-8", "ignore"))
        if m:
            h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return h * 3600 + mi * 60 + s
    except Exception:
        pass
    return 0.0


def _grab(ffmpeg, path, t, max_side, timeout):
    vf = (f"scale='if(gt(iw,ih),min({max_side},iw),-2)':"
          f"'if(gt(iw,ih),-2,min({max_side},ih))'")
    cmd = [ffmpeg, "-hide_banner", "-v", "error",
           "-ss", f"{t:.3f}", "-i", path,
           "-frames:v", "1", "-vf", vf,
           "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_FLAGS)
        data = p.stdout or b""
    except Exception:
        return None
    if not data.startswith(PNG_SIG):
        i = data.find(PNG_SIG)
        if i < 0:
            return None
        data = data[i:]
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im.convert("RGB")
    except Exception:
        return None


def image_via_ffmpeg(path, max_side=480, timeout=25):
    """用 ffmpeg 兜底解一张图（Pillow 不认识的格式，比如 HEIC）。

    HEIC/HEIF 本质是 HEVC 帧装在 ISOBMFF 容器里，ffmpeg 有时能直接解出来；
    解不出就返回 None，由调用方按「格式不支持」如实上报，绝不静默跳过。
    """
    return _grab(paths.FFMPEG, path, 0, max_side, timeout)


def grab_at(path, ratio=0.25, max_side=480):
    """抓时间轴某一比例位置的一帧，用于封面/预览。"""
    dur = probe_duration(path)
    t = dur * ratio if dur > 0 else 0.0
    return _grab(paths.FFMPEG, path, t, max_side, 25)


def extract_frames(path, n=12, max_side=480, per_frame_timeout=25):
    """在时间轴上均匀取 n 帧。返回 PIL 图列表（可能少于 n）。"""
    dur = probe_duration(path)
    if dur <= 0:
        # 时长读不到时，退化为只抓开头一帧
        f = _grab(paths.FFMPEG, path, 0, max_side, per_frame_timeout)
        return [f] if f else []

    if dur < 2:
        n = 2
    elif dur < 6:
        n = max(3, int(dur))
    times = [dur * (i + 0.5) / n for i in range(n)]
    frames = []
    for t in times:
        f = _grab(paths.FFMPEG, path, t, max_side, per_frame_timeout)
        if f is not None:
            frames.append(f)
        if len(frames) >= n:
            break
    return frames
