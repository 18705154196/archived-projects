# -*- coding: utf-8 -*-
"""
小视频批量合并工具 v1.6
------------------------------------------------------------------
把大批零散小视频按文件夹分组批量拼接成一个成品，底层调用 ffmpeg。

特点
  * 三种分组方式：按文件夹递归分组 / 每个一级子文件夹 / 整个目录合成一个
  * 智能合并：参数一致时直接无损拼接（几乎瞬间完成），不一致时自动重编码
  * 自动补齐：无音轨片段自动补静音、分辨率/帧率不一致自动统一（黑边填充）
  * 支持中文路径、长路径、TS/FLV/WMV/RMVB 等常见格式
  * 图形界面 + 命令行两种用法，命令行便于批处理和自测

命令行示例
  python video_merger.py --cli "D:\\相册" --mode folder
  python video_merger.py --cli "D:\\相册" --mode flat --out "D:\\输出" --quality high
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from collections import deque, Counter

APP_NAME = "小视频合并工具"
APP_VER = "1.6"

VIDEO_EXTS = (
    "mp4", "mov", "m4v", "mkv", "avi", "flv", "f4v", "wmv", "ts", "mts", "m2ts",
    "mpg", "mpeg", "3gp", "3g2", "rm", "rmvb", "vob", "webm", "asf", "ogv", "mxf",
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 每批重编码的片段数，避免命令行过长（Windows 上限 32767 字符）
CHUNK_SIZE = 18
# 单个文件的探测超时（秒）：网络盘/坏文件不会把扫描卡死
PROBE_TIMEOUT = 60


class Cancelled(Exception):
    pass


_TIMEOUT_MSG = "检查超时（文件可能在网络盘上或读不动）"


def _kill_proc(proc):
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.communicate(timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _run_quiet(args, timeout=None, cancel: threading.Event | None = None):
    """静默运行子进程并收集 stdout/stderr；支持超时和取消（取消时抛 Cancelled）。

    返回 (returncode, stdout, stderr)；超时返回 rc=-1 且 stderr 为 _TIMEOUT_MSG，
    启动失败返回 rc=-1 且 stderr 为原因。
    """
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError as e:
        return -1, "", f"无法调用程序：{e}"
    deadline = (time.monotonic() + timeout) if timeout else None
    while True:
        if cancel is not None and cancel.is_set():
            _kill_proc(proc)
            raise Cancelled()
        try:
            out, err = proc.communicate(timeout=0.2)
            return proc.returncode, (out or ""), (err or "")
        except subprocess.TimeoutExpired:
            if deadline is not None and time.monotonic() >= deadline:
                _kill_proc(proc)
                return -1, "", _TIMEOUT_MSG


# 可选 ffmpeg 参数的探测：老版 ffmpeg（例如某些播放器自带的 2015 版）缺这些选项
_CAP_KEYS = ("fps_mode", "max_muxing_queue_size", "max_error_rate", "sseof", "progress")
_CAPS_CACHE: dict = {}


def ffmpeg_caps(ffmpeg: str) -> dict:
    """探测 ffmpeg 是否支持较新的可选参数，结果按路径缓存。"""
    key = os.path.normcase(os.path.abspath(ffmpeg)) if ffmpeg else ""
    if key in _CAPS_CACHE:
        return _CAPS_CACHE[key]
    caps = {k: True for k in _CAP_KEYS}
    try:
        rc, out, err = _run_quiet([ffmpeg, "-hide_banner", "-h", "full"], 20)
        text = (out or "") + (err or "")
        if text:
            low = text.lower()
            for k in _CAP_KEYS:
                caps[k] = k in low
    except Exception:  # noqa: BLE001
        pass
    _CAPS_CACHE[key] = caps
    return caps


def _max_mux_args(ffmpeg: str) -> list:
    return ["-max_muxing_queue_size", "1024"] if ffmpeg_caps(ffmpeg).get("max_muxing_queue_size") else []


# ------------------------------------------------------------------ 基础工具

def app_dir() -> str:
    """程序所在目录（兼容 PyInstaller 打包）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _write_debug_log(text: str):
    """把界面异常/关键动作写到程序目录的 程序日志.txt，方便排查"""
    try:
        p = os.path.join(app_dir(), "程序日志.txt")
        with open(p, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text.rstrip() + "\n")
    except Exception:
        pass


def _first_existing(paths):
    for p in paths:
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    return None


def find_ffmpeg(preferred: str = "") -> str | None:
    cands = []
    if preferred:
        cands.append(preferred)
    env = os.environ.get("FFMPEG_PATH", "")
    if env:
        cands.append(env)
    base = app_dir()
    cands.append(os.path.join(base, "ffmpeg.exe"))
    cands.append(os.path.join(base, "ffmpeg", "bin", "ffmpeg.exe"))
    for drive in ("D:", "C:", "E:", "F:"):
        cands.append(rf"{drive}\Tools\ffmpeg\bin\ffmpeg.exe")
        cands.append(rf"{drive}\ffmpeg\bin\ffmpeg.exe")
    cands.append(r"C:\Tools\KMPlayer\ffmpeg.exe")
    cands.append(r"C:\Tools\QQPlayer\ffmpeg.exe")
    found = _first_existing(cands)
    if found:
        return found
    return shutil.which("ffmpeg")


def find_ffprobe(ffmpeg: str) -> str | None:
    if ffmpeg:
        p = os.path.join(os.path.dirname(ffmpeg), "ffprobe.exe")
        if os.path.isfile(p):
            return p
    for drive in ("D:", "C:", "E:", "F:"):
        p = rf"{drive}\Tools\ffmpeg\bin\ffprobe.exe"
        if os.path.isfile(p):
            return p
    return shutil.which("ffprobe")


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def fmt_dur(sec: float) -> str:
    sec = int(round(max(0.0, sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


# ------------------------------------------------------------------ 媒体探测

@dataclass
class MediaInfo:
    path: str
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    vcodec: str = ""
    acodec: str = ""
    sample_rate: int = 0
    channels: int = 0
    has_audio: bool = False
    rotation: int = 0

    def label(self) -> str:
        return (f"{self.width}x{self.height} {self.fps:.2f}fps {self.vcodec}"
                f"{'/' + self.acodec if self.has_audio else '/无音轨'}")


_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VID_RE = re.compile(r"Stream #\d+:\d+.*?:\s*Video:\s*([A-Za-z0-9_\-]+).*?(\d{2,5})x(\d{2,5})")
_FPS_RE = re.compile(r"([\d.]+)\s*fps")
_AUD_RE = re.compile(r"Stream #\d+:\d+.*?:\s*Audio:\s*([A-Za-z0-9_\-]+)")


def _probe_with_ffprobe(ffprobe: str, path: str, cancel=None) -> MediaInfo:
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_streams", "-show_format", path]
    rc, out, err = _run_quiet(cmd, PROBE_TIMEOUT, cancel)
    if rc == -1:
        raise RuntimeError(err or "ffprobe 失败")
    data = json.loads(out or "{}")
    info = MediaInfo(path=path)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format", {})
    try:
        info.duration = float(fmt.get("duration") or (v or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    if v:
        info.vcodec = v.get("codec_name", "")
        info.width = int(v.get("width") or 0)
        info.height = int(v.get("height") or 0)
        rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1"
        try:
            num, den = rate.split("/")
            info.fps = float(num) / float(den) if float(den) else 0.0
        except (ValueError, ZeroDivisionError):
            info.fps = 0.0
        rot = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                try:
                    rot = int(float(sd["rotation"]))
                except (TypeError, ValueError):
                    rot = 0
        if not rot:
            try:
                rot = int(float(v.get("tags", {}).get("rotate", 0) or 0))
            except (TypeError, ValueError):
                rot = 0
        info.rotation = rot % 360
    if a:
        info.has_audio = True
        info.acodec = a.get("codec_name", "")
        info.sample_rate = int(a.get("sample_rate") or 0)
        info.channels = int(a.get("channels") or 0)
    # 旋转 90/270 时画面实际宽高互换（ffmpeg 解码时自动旋转）
    if info.rotation in (90, 270):
        info.width, info.height = info.height, info.width
    if not info.duration and v:
        # 个别流无时长，用 nb_frames/fps 估算
        try:
            info.duration = float(v.get("nb_frames", 0)) / info.fps if info.fps else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            info.duration = 0.0
    return info


def _probe_with_ffmpeg(ffmpeg: str, path: str, cancel=None) -> MediaInfo:
    """没有 ffprobe 时，从 ffmpeg -i 的文本输出里解析"""
    rc, out, err = _run_quiet([ffmpeg, "-hide_banner", "-i", path], PROBE_TIMEOUT, cancel)
    text = (err or "") + (out or "")
    info = MediaInfo(path=path)
    m = _DUR_RE.search(text)
    if m:
        info.duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = _VID_RE.search(text)
    if m:
        info.vcodec = m.group(1)
        info.width, info.height = int(m.group(2)), int(m.group(3))
        fps = _FPS_RE.search(text)
        if fps:
            try:
                info.fps = float(fps.group(1))
            except ValueError:
                info.fps = 0.0
    m = _AUD_RE.search(text)
    if m:
        info.has_audio = True
        info.acodec = m.group(1)
    return info


def probe(ffmpeg: str, ffprobe: str | None, path: str, cancel=None) -> MediaInfo:
    if ffprobe:
        try:
            return _probe_with_ffprobe(ffprobe, path, cancel)
        except Cancelled:
            raise
        except Exception:
            pass
    try:
        return _probe_with_ffmpeg(ffmpeg, path, cancel)
    except Cancelled:
        raise
    except Exception:
        return MediaInfo(path=path)


# ------------------------------------------------------------------ ffmpeg 调用

def _run_ffmpeg(cmd, total_dur: float, on_pct=None, cancel: threading.Event | None = None):
    """执行 ffmpeg，解析 -progress 输出；返回 (是否成功, 错误摘要)"""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=CREATE_NO_WINDOW, bufsize=1,
    )
    tail = deque(maxlen=12)
    key_err = deque(maxlen=40)   # 真正的错误行（往往在收尾统计行之前），不能被末 12 行挤掉

    def _drain():
        try:
            for line in proc.stderr:
                s = line.rstrip()
                tail.append(s)
                low = s.lower()
                if any(k in low for k in ("error", "invalid", "exceeds maximum", "corrupt",
                                          "no such file", "not found", "unsupported",
                                          "failed", "cannot", "denied")):
                    key_err.append(s)
        except Exception:
            pass

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    stop_watch = threading.Event()

    def _watch():
        """即使 ffmpeg 不输出进度，也能响应“停止”"""
        while not stop_watch.is_set() and proc.poll() is None:
            if cancel is not None and cancel.is_set():
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                return
            stop_watch.wait(0.2)

    w = threading.Thread(target=_watch, daemon=True)
    w.start()
    try:
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.kill()
                raise Cancelled()
            line = line.strip()
            if not line:
                continue
            if line.startswith("out_time_us=") and on_pct and total_dur > 0:
                try:
                    us = int(float(line.split("=", 1)[1]))
                    on_pct(max(0.0, min(99.9, us / 1_000_000.0 / total_dur * 100.0)))
                except ValueError:
                    pass
        proc.wait()
    finally:
        stop_watch.set()
        if proc.poll() is None:
            proc.kill()
        t.join(timeout=3)
    # 点了“停止”而被 _watch 杀掉的进程，returncode 必然非 0 —— 不能当成普通失败
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if on_pct and proc.returncode == 0:
        on_pct(100.0)
    err = "\n".join([*key_err, *tail])
    return proc.returncode == 0, err


# ffmpeg 收尾时必打的统计行，对诊断毫无意义（旧版直接取末 3 行，结果只剩这些）
_NOISE_RE = re.compile(
    r"^(frame=|video:|audio:|subtitle:|other streams:|global headers:|muxing overhead:|"
    r"\[libx264|\[x264|\[aac|\[libmp3lame|\[h264|\[hevc|\[mp4 @ [^\]]*\] Starting second pass|"
    r"Last message repeated|\[out#|\[out_|\[stats|Press \[q\]|size=|bitrate=)",
    re.I,
)
_ERR_HINT = (
    "error", "invalid", "failed", "failure", "corrupt", "not found", "no such file",
    "denied", "unsupported", "could not", "cannot", "moov", "decode", "bad ",
    "exceeds maximum", "truncat", "partial", "damaged",
)
# ffmpeg 日志里的 "[hevc @ 0x1234abcd]" 这类前缀，对用户没有意义
_TAG_RE = re.compile(r"\[[^\]]*@\s*0x[0-9a-fA-F]+\]\s*")
_TAG2_RE = re.compile(r"\[(?:dec|vist|aist|ist|out|in|graph|fc|swr|scaler|auto_scale|"
                      r"format|aformat|concat|libx264|aac)[^\]]*\]\s*")


def _brief(err: str, limit: int = 300) -> str:
    """把 ffmpeg 的多行 stderr 压缩成一行有用提示。

    先丢掉收尾统计行和 [模块 @ 0x...] 这类前缀，再优先保留带错误关键词的行。
    """
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    cleaned = []
    for l in lines:
        s = _TAG_RE.sub("", l)
        s = _TAG2_RE.sub("", s).strip()
        if not s or _NOISE_RE.search(s):
            continue
        if s not in cleaned:
            cleaned.append(s)
    hits = [l for l in cleaned if any(h in l.lower() for h in _ERR_HINT)]
    pick = hits[-3:] if hits else cleaned[-2:]
    text = " | ".join(pick)
    return text[-limit:]


def _blame(err: str, files) -> list:
    """从 ffmpeg 错误里找出是第几路输入出的问题，返回对应文件路径列表。

    形如 "[vist#0:0/hevc @ ...] Decode error rate ... exceeds maximum" 里的 "#0:0"
    就是 -i 的序号；只扫描带错误关键词的行，避免误认 muxer 的 "out#0"。
    """
    out = []
    for line in (err or "").splitlines():
        low = line.lower()
        if not any(k in low for k in _ERR_HINT):
            continue
        if low.lstrip().startswith(("[out#", "[out_", "#out")):
            continue
        for m in re.finditer(r"#(\d+):(\d+)", line):
            i = int(m.group(1))
            if 0 <= i < len(files) and files[i] not in out:
                out.append(files[i])
    return out


def _norm_timeout(deep: bool) -> int:
    return 3600 if deep else 90


_BENIGN_RE = (
    "non monotonically increasing dts", "application provided invalid",
    "last message repeated", "queue input is backward in time",
    "deprecated pixel format", "using cpu capabilities",
)


def _hard_err(err: str) -> list:
    """-v error 下任何输出基本都算错，但要排掉几个"每次都刷、其实无害"的提示"""
    out = []
    for line in (err or "").splitlines():
        low = line.lower()
        if not low.strip():
            continue
        if any(b in low for b in _BENIGN_RE):
            continue
        out.append(line.strip())
    return out


def check_clip(ffmpeg: str, path: str, deep: bool = False, cancel=None) -> tuple:
    """体检单个片段，返回 (是否正常, 问题说明)。

    deep=False：只解开头 5 秒 + 结尾 2 秒，约 0.2~1 秒，能抓住"文件头坏、尾部截断"；
    deep=True ：整段解码一遍，能抓住"中段数据损坏"，但耗时等于视频本身解码时间。
    cancel 置位时会杀掉当前 ffmpeg 并抛 Cancelled。
    """
    def run(args, timeout):
        rc, _out, err = _run_quiet(args, timeout, cancel)
        return rc, err

    if deep:
        rc, err = run([ffmpeg, "-hide_banner", "-v", "error", "-i", path, "-f", "null", "-"],
                      _norm_timeout(True))
        if rc == -1:
            return False, err or "检查失败"
        errs = _hard_err(err)
        if rc == 0 and not errs:
            return True, ""
        return False, _brief("\n".join(errs) or err) or "解码中断"

    rc, err = run([ffmpeg, "-hide_banner", "-v", "error", "-i", path, "-t", "5", "-f", "null", "-"],
                  _norm_timeout(False))
    if rc == -1:
        return False, err or "检查失败"
    errs = _hard_err(err)
    if rc != 0 or errs:
        return False, "开头无法解码：" + (_brief("\n".join(errs) or err) or "未知原因")
    # 结尾 2 秒：能抓住"文件没下载完整 / 尾部数据缺失"（极老的 ffmpeg 没有 -sseof，跳过）
    if not ffmpeg_caps(ffmpeg).get("sseof", True):
        return True, ""
    rc2, err2 = run([ffmpeg, "-hide_banner", "-v", "error", "-sseof", "-2", "-i", path,
                     "-f", "null", "-"], _norm_timeout(False))
    if rc2 == -1:
        return False, err2 or "检查失败"
    errs2 = _hard_err(err2)
    if rc2 != 0 or errs2:
        return False, "结尾读取失败（文件可能没下载完整）：" + (
            _brief("\n".join(errs2) or err2) or "未知原因")
    return True, ""


def scan_damage(ffmpeg: str, path: str, duration: float, step: float = 20.0,
                cancel=None, log=None) -> list:
    """粗扫损坏时间段：按 step 秒一段试解码，返回 [(起, 止)] 列表。

    只对体检发现的坏片调用，成本约等于把这片解一遍。
    """
    if duration <= 0:
        return []
    bad = []
    t = 0.0
    while t < duration - 0.1:
        if cancel is not None and cancel.is_set():
            break
        seg = min(step, duration - t)
        try:
            rc, _out, err = _run_quiet(
                [ffmpeg, "-hide_banner", "-v", "error", "-ss", f"{t:.3f}",
                 "-t", f"{seg:.3f}", "-i", path, "-f", "null", "-"],
                max(120, int(seg * 20)), cancel)
            if rc != 0 or _hard_err(err):
                bad.append((t, min(duration, t + seg)))
                if log:
                    log(f"    损坏段：{fmt_dur(t)} ~ {fmt_dur(min(duration, t + seg))}")
        except Cancelled:
            raise
        except (subprocess.TimeoutExpired, OSError):
            bad.append((t, min(duration, t + seg)))
        t += step
    # 合并相邻段
    merged = []
    for a, b in bad:
        if merged and a <= merged[-1][1] + 0.5:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def rescue_clip(ffmpeg: str, path: str, out_path: str, cut_ranges=None,
                duration: float = 0.0, cancel=None, log=None, quality="normal"):
    """把坏片段"抢救"成干净文件。

    cut_ranges 为空：容错解码整段重编码，画面全保留，损坏处会有花屏/卡顿；
    cut_ranges 有值：只重编码没损坏的时间段，再把它们拼起来（牺牲损坏的画面）。
    """
    presets = {"fast": ["-preset", "veryfast", "-crf", "23"],
               "normal": ["-preset", "medium", "-crf", "21"],
               "high": ["-preset", "slow", "-crf", "18"]}
    caps = ffmpeg_caps(ffmpeg)
    venc = ["-c:v", "libx264", *presets.get(quality, presets["normal"]),
            *(["-fps_mode", "cfr"] if caps.get("fps_mode", True) else ["-vsync", "cfr"]),
            "-pix_fmt", "yuv420p"]
    # 老版 ffmpeg（如 2015 版）的 aac 编码器标为 experimental，需要 -strict -2；新版接受该参数
    aenc = ["-c:a", "aac", "-b:a", "160k", "-strict", "-2"]
    mux = _max_mux_args(ffmpeg)
    # 关键：容错解码，不因为错误率过高而中止
    tol = ["-err_detect", "ignore_err", "-fflags", "+discardcorrupt"]
    if caps.get("max_error_rate", True):
        tol += ["-max_error_rate", "1.0"]
    work = tempfile.mkdtemp(prefix="vrescue_")
    # 先写临时文件，成功后再改名：中途取消/失败绝不在源目录留下残缺的 *_抢救.mp4
    tmp_out = out_path + ".part.mp4"
    done_ok = False
    try:
        if not cut_ranges:
            ok, err = _run_ffmpeg(
                [ffmpeg, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1", *tol,
                 "-i", path, "-map", "0:v:0?", "-map", "0:a:0?",
                 *venc, *aenc, "-movflags", "+faststart", *mux,
                 tmp_out], max(duration, 0), None, cancel)
            if not ok:
                raise RuntimeError(_brief(err) or "抢救失败")
            os.replace(tmp_out, out_path)
            done_ok = True
            return out_path

        good = []
        cur = 0.0
        for a, b in cut_ranges:
            if a - cur > 0.4:
                good.append((cur, a))
            cur = max(cur, b)
        if duration - cur > 0.4:
            good.append((cur, duration))
        if not good:
            raise RuntimeError("整段都损坏，没有可保留的画面")
        parts = []
        for n, (a, b) in enumerate(good):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            seg = os.path.join(work, f"g{n:03d}.mp4")
            ok, err = _run_ffmpeg(
                [ffmpeg, "-hide_banner", "-y", "-nostats",
                 *tol, "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", path,
                 "-map", "0:v:0?", "-map", "0:a:0?", *venc, *aenc,
                 *mux, seg],
                max(b - a, 0.01), None, cancel)
            if not ok or not os.path.exists(seg):
                if log:
                    log(f"    跳过无法抢救的 {fmt_dur(a)}~{fmt_dur(b)}：{_brief(err)[:80]}")
                continue
            parts.append(seg)
        if not parts:
            raise RuntimeError("所有时间段都没能救出来")
        lst = os.path.join(work, "g.txt")
        write_concat_list(parts, lst)
        ok, err = _run_ffmpeg(
            [ffmpeg, "-hide_banner", "-y", "-nostats", "-f", "concat", "-safe", "0",
             "-i", lst, "-c", "copy", "-movflags", "+faststart", *mux, tmp_out],
            0, None, cancel)
        if not ok:
            raise RuntimeError(_brief(err) or "抢救片段拼接失败")
        os.replace(tmp_out, out_path)
        done_ok = True
        return out_path
    finally:
        if not done_ok and os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


def write_concat_list(files, list_path: str):
    with open(list_path, "w", encoding="utf-8", newline="\n") as f:
        for p in files:
            q = os.path.abspath(p).replace("\\", "/").replace("'", r"'\''")
            f.write(f"file '{q}'\n")


# ------------------------------------------------------------------ 合并策略

def can_copy(infos) -> bool:
    if not infos:
        return False
    f = infos[0]
    if not f.vcodec:
        return False
    for i in infos[1:]:
        if i.vcodec != f.vcodec:
            return False
        if (i.width, i.height) != (f.width, f.height):
            return False
        if abs(i.fps - f.fps) > 0.02:
            return False
        if i.has_audio != f.has_audio:
            return False
        if f.has_audio and (i.acodec != f.acodec or i.sample_rate != f.sample_rate
                            or i.channels != f.channels):
            return False
    return True


def target_params(infos):
    """选出现次数最多的分辨率作为目标画布；帧率取最大常见值"""
    sizes = Counter((i.width, i.height) for i in infos if i.width and i.height)
    if sizes:
        size = max(sizes.items(), key=lambda kv: (kv[1], kv[0][0] * kv[0][1]))[0]
    else:
        size = (1280, 720)
    w = max(2, size[0] // 2 * 2)
    h = max(2, size[1] // 2 * 2)
    fps_list = [round(i.fps, 2) for i in infos if 5 <= i.fps <= 120]
    if fps_list:
        fps = Counter(fps_list).most_common(1)[0][0]
    else:
        fps = 30.0
    fps = min(max(fps, 10.0), 60.0)
    return w, h, fps


def _encode_chunk(ffmpeg, files, infos, w, h, fps, out_path, quality,
                  total_dur, on_pct, cancel):
    args = [ffmpeg, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1"]
    for f in files:
        args += ["-i", f]

    extra_index = {}
    next_idx = len(files)
    for i, inf in enumerate(infos):
        if not inf.has_audio:
            dur = max(0.1, inf.duration)
            args += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            extra_index[i] = next_idx
            next_idx += 1

    parts = []
    for i, inf in enumerate(infos):
        parts.append(
            f"[{i}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
            f"fps={fps:g},format=yuv420p[v{i}]"
        )
        src = f"{i}:a:0" if inf.has_audio else f"{extra_index[i]}:a:0"
        # 音轨比画面短时补静音、比画面长时截断，保证每段音画等长，否则拼接会错位
        fix = ""
        if inf.duration > 0.05:
            fix = f",apad,atrim=end={inf.duration:.3f},asetpts=N/SR/TB"
        parts.append(
            f"[{src}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo{fix}[a{i}]"
        )
    chain = "".join(f"[v{i}][a{i}]" for i in range(len(infos)))
    parts.append(f"{chain}concat=n={len(infos)}:v=1:a=1[v][a]")
    script = ";".join(parts)

    presets = {
        "fast": ["-preset", "veryfast", "-crf", "23"],
        "normal": ["-preset", "medium", "-crf", "21"],
        "high": ["-preset", "slow", "-crf", "18"],
    }
    args += ["-filter_complex", script, "-map", "[v]", "-map", "[a]",
             "-c:v", "libx264", *presets.get(quality, presets["normal"]),
             "-c:a", "aac", "-b:a", "160k", "-strict", "-2", "-movflags", "+faststart",
             *_max_mux_args(ffmpeg), out_path]
    ok, err = _run_ffmpeg(args, total_dur, on_pct, cancel)
    if not ok:
        who = _blame(err, files)
        if who:
            names = "、".join(os.path.basename(p) for p in who[:3])
            more = f" 等 {len(who)} 个" if len(who) > 3 else ""
            raise RuntimeError(
                f"片段解码失败：{names}{more}（文件本身损坏或没下载完整）"
                f"。详情：{_brief(err)}")
        raise RuntimeError(_brief(err) or "ffmpeg 重编码失败")
    return script


def _merge_copy(ffmpeg, files, out_path, total_dur, on_pct, cancel, work_dir):
    lst = os.path.join(work_dir, "concat_list.txt")
    write_concat_list(files, lst)
    args = [ffmpeg, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1",
            "-f", "concat", "-safe", "0", "-i", lst,
            "-c", "copy", "-movflags", "+faststart", *_max_mux_args(ffmpeg),
            out_path]
    return _run_ffmpeg(args, total_dur, on_pct, cancel)


def merge_group(ffmpeg, infos, out_path, opts, on_pct, cancel, log):
    """把一组片段合并输出。opts: strategy/quality/ffprobe"""
    # 先剔除读不出视频流的损坏片段，避免整组失败
    good = [i for i in infos if i.width > 0 and i.height > 0]
    bad = [i for i in infos if not (i.width > 0 and i.height > 0)]
    if bad:
        names = "、".join(os.path.basename(i.path) for i in bad[:5])
        more = f" 等 {len(bad)} 个" if len(bad) > 5 else ""
        log(f"  跳过无法解析的片段：{names}{more}")
    if not good:
        raise RuntimeError("所有片段都无法解析（文件损坏或不是视频）")
    infos = good
    files = [i.path for i in infos]
    total_dur = sum(max(i.duration, 0.01) for i in infos)
    out_dir = os.path.dirname(out_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    # 先写临时文件，成功后再原子改名：失败/取消不会留下看起来像成品的残缺 *_合并.mp4
    tmp_out = out_path + ".part.mp4"
    work_dir = tempfile.mkdtemp(prefix="vmerge_")

    def _encode_all(pct_cb):
        w, h, fps = target_params(infos)
        if len(files) <= CHUNK_SIZE:
            _encode_chunk(ffmpeg, files, infos, w, h, fps, tmp_out,
                          opts.quality, total_dur, pct_cb, cancel)
            return
        tmp = os.path.join(work_dir, "parts")
        os.makedirs(tmp, exist_ok=True)
        parts, acc = [], 0.0
        for ci, start in enumerate(range(0, len(files), CHUNK_SIZE)):
            cf = files[start:start + CHUNK_SIZE]
            cinf = infos[start:start + CHUNK_SIZE]
            cdur = sum(max(x.duration, 0.01) for x in cinf)
            part = os.path.join(tmp, f"part{ci:03d}.mp4")
            base = acc

            def cb(p, base=base, cdur=cdur):
                if pct_cb:
                    pct_cb(min(99.0, (base + p / 100.0 * cdur) / total_dur * 100.0))

            _encode_chunk(ffmpeg, cf, cinf, w, h, fps, part,
                          opts.quality, cdur, cb, cancel)
            parts.append(part)
            acc += cdur
        lst = os.path.join(tmp, "parts.txt")
        write_concat_list(parts, lst)
        ok, err = _run_ffmpeg(
            [ffmpeg, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1",
             "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy",
             "-movflags", "+faststart", *_max_mux_args(ffmpeg), tmp_out], 0, None, cancel)
        if not ok:
            raise RuntimeError(_brief(err) or "分段合并失败")

    done_ok = False
    try:
        try:
            if opts.strategy in ("auto", "copy") and can_copy(infos):
                log("  参数一致，尝试无损拼接…")
                ok, err = _merge_copy(ffmpeg, files, tmp_out, total_dur,
                                     on_pct, cancel, work_dir)
                if ok and _duration_of(ffmpeg, opts.ffprobe, tmp_out) >= total_dur * 0.97 - 1.0:
                    log("  无损拼接完成")
                    if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
                        raise RuntimeError("ffmpeg 未生成有效输出文件")
                    os.replace(tmp_out, out_path)
                    done_ok = True
                    return
                log("  无损拼接不可用，转重编码")
                if os.path.exists(tmp_out):
                    try:
                        os.remove(tmp_out)
                    except OSError:
                        pass
                if opts.strategy == "copy":
                    raise RuntimeError("无损拼接失败：" + (_brief(err) or "输出校验不通过"))
            elif opts.strategy == "copy":
                # 选了"仅无损"就绝不偷偷转码，直接说清楚原因
                first = infos[0]
                differ = next((i for i in infos[1:]
                               if (i.vcodec, i.width, i.height) != (first.vcodec, first.width, first.height)
                               or abs(i.fps - first.fps) > 0.02 or i.has_audio != first.has_audio),
                              None)
                why = (f"（{os.path.basename(first.path)} 与 {os.path.basename(differ.path)} 参数不同）"
                       if differ else "")
                raise RuntimeError("片段参数不一致，无法无损拼接" + why + "；请改用“智能”或“强制重编码”")
            _encode_all(on_pct)
            log("  重编码完成")
            if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
                raise RuntimeError("ffmpeg 未生成有效输出文件")
            os.replace(tmp_out, out_path)
            done_ok = True
        finally:
            if not done_ok and os.path.exists(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _duration_of(ffmpeg, ffprobe, path):
    try:
        return probe(ffmpeg, ffprobe, path).duration
    except Exception:
        return 0.0


# ------------------------------------------------------------------ 任务规划

@dataclass
class Options:
    root: str
    mode: str = "folder"        # folder / sub / flat
    sort: str = "name"          # name / mtime
    strategy: str = "auto"      # auto / copy / encode
    quality: str = "normal"     # fast / normal / high
    out_mode: str = "same"      # same / custom
    out_dir: str = ""
    mirror: bool = True
    overwrite: bool = False
    delete_src: bool = False
    ffprobe: str = ""
    suffix: str = "_合并"
    include_self: bool = False    # 是否把本工具自己的成品也当片段
    skipped: int = 0              # 扫描时跳过的成品数量
    ignored_ts: int = 0           # 扫描时忽略的非视频 .ts 文件数（如 TypeScript 源码）


@dataclass
class Task:
    name: str
    files: list
    out_path: str
    src_dir: str
    duration: float = 0.0
    size: int = 0
    status: str = "待处理"
    message: str = ""
    infos: list = field(default_factory=list)
    spec: dict | None = None
    bad_files: list = field(default_factory=list)

    def total_size(self):
        try:
            return sum(os.path.getsize(p) for p in self.files if os.path.isfile(p))
        except OSError:
            return 0


def is_video(name: str) -> bool:
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    return ext in VIDEO_EXTS


# 本工具自己产出的成品：xxx_合并.mp4 / xxx_合并_2.mp4 / xxx_抢救.mp4 / xxx_抢救_2.mp4 …
SELF_OUT_RE = re.compile(r"_(?:合并|抢救)(?:_\d+)*\.mp4$", re.IGNORECASE)
# 合并/抢救过程中先写的临时文件，失败/崩溃残留也不能当片段
PARTIAL_OUT_RE = re.compile(r"\.part\.mp4$", re.IGNORECASE)


def is_self_output(name: str) -> bool:
    return bool(SELF_OUT_RE.search(name))


def is_partial_output(name: str) -> bool:
    return bool(PARTIAL_OUT_RE.search(name))


def _looks_like_ts(path: str) -> bool:
    """区分 MPEG-TS 视频和 TypeScript 源码（.ts）：真 TS 流每 188 字节一个同步字节 0x47。"""
    try:
        with open(path, "rb") as f:
            head = f.read(189)
    except OSError:
        return False
    return len(head) >= 189 and head[0] == 0x47 and head[188] == 0x47


def _skip_by_name(fn: str, full_path: str, include_self: bool) -> str:
    """返回跳过原因（"self"/"partial"/"not_ts"/""），供扫描统一判断"""
    if is_partial_output(fn):
        return "partial"
    if not include_self and is_self_output(fn):
        return "self"
    if fn.lower().endswith(".ts") and not _looks_like_ts(full_path):
        return "not_ts"
    return ""


def collect_videos(folder: str, recursive: bool = True, include_self: bool = False,
                   stats: dict | None = None):
    found = []
    skipped = 0
    ignored_ts = 0
    if recursive:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = [d for d in dirnames if not d.startswith("$")]
            for fn in filenames:
                if not is_video(fn):
                    continue
                full = os.path.join(dirpath, fn)
                why = _skip_by_name(fn, full, include_self)
                if why in ("self", "partial"):
                    skipped += 1
                    continue
                if why == "not_ts":
                    ignored_ts += 1
                    continue
                found.append(full)
    else:
        try:
            for fn in os.listdir(folder):
                p = os.path.join(folder, fn)
                if not (os.path.isfile(p) and is_video(fn)):
                    continue
                why = _skip_by_name(fn, p, include_self)
                if why in ("self", "partial"):
                    skipped += 1
                    continue
                if why == "not_ts":
                    ignored_ts += 1
                    continue
                found.append(p)
        except OSError:
            pass
    if stats is not None:
        stats["skipped"] = stats.get("skipped", 0) + skipped
        stats["ignored_ts"] = stats.get("ignored_ts", 0) + ignored_ts
    return found


def _sorted(files, sort_key):
    if sort_key == "mtime":
        return sorted(files, key=lambda p: (os.path.getmtime(p), natural_key(os.path.basename(p))))
    return sorted(files, key=lambda p: natural_key(os.path.basename(p)))


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .")
    return name or "合并输出"


def build_out_path(task_name, src_dir, opts: Options) -> str:
    if opts.out_mode == "same" or not opts.out_dir:
        base = src_dir
    else:
        base = opts.out_dir
        if opts.mirror and opts.root:
            try:
                rel = os.path.relpath(src_dir, opts.root)
            except (ValueError, OSError):
                rel = ""
            if rel and rel != "." and not rel.startswith(".."):
                base = os.path.join(base, rel)
    os.makedirs(base, exist_ok=True)
    stem = _safe_name(task_name) + opts.suffix
    path = os.path.join(base, stem + ".mp4")
    if opts.overwrite:
        return path
    i = 2
    while os.path.exists(path):
        path = os.path.join(base, f"{stem}_{i}.mp4")
        i += 1
    return path


def dedupe_out_paths(tasks, opts: Options):
    """成品路径去重：两个同名任务（例如自动分组和手动任务同名）不能写同一个文件，
    另外成品绝不能和它自己的输入片段是同一个文件（否则 ffmpeg 会边读边截断）。"""
    used = set()
    for t in tasks:
        orig = t.out_path
        base, ext = os.path.splitext(orig)
        m = re.match(r"^(.*)_(\d+)$", base)
        root = m.group(1) if m else base
        n = int(m.group(2)) if m else 1
        p = orig
        first = True
        while True:
            key = os.path.normcase(os.path.abspath(p))
            inputs = {os.path.normcase(os.path.abspath(f)) for f in t.files}
            clash = (key in used) or (key in inputs)
            if not clash and not first and not opts.overwrite and os.path.exists(p):
                clash = True
            if not clash:
                break
            n += 1
            p = f"{root}_{n}{ext}"
            first = False
        t.out_path = p
        used.add(os.path.normcase(os.path.abspath(p)))
    return tasks


def reorder_infos(infos, files, probe_fn=None):
    """按 files 的新顺序重排 infos（调序/删片段后必须同步，否则实际合并顺序不变）。"""
    by = {i.path: i for i in infos or []}
    out = []
    for f in files:
        inf = by.get(f)
        if inf is None:
            inf = probe_fn(f) if probe_fn else MediaInfo(path=f)
        out.append(inf)
    return out


# -------- 体检结果缓存：按（修改时间, 大小）失效，并区分快速/深度结论
def _file_sig(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _cache_hit(cache: dict, key: str, sig, deep: bool) -> bool:
    ent = cache.get(key)
    if not ent or sig is None:
        return False
    c_sig, c_deep = ent
    return c_sig == sig and (bool(c_deep) or not deep)


def _cache_put(cache: dict, key: str, sig, deep: bool):
    if sig is None:
        return
    old = cache.get(key)
    if old and old[0] == sig and old[1] and not deep:
        return  # 已经深度体检通过，不用退回快速结论
    cache[key] = (sig, bool(deep))


def check_files_batch(ffmpeg: str, files, deep: bool, cache: dict, cancel=None,
                      logf=None, workers: int | None = None):
    """并行体检 files，返回 [(路径, 说明)]；cache 为 {normcase路径: (sig, deep_ok)}。

    - 文件被外部改动（mtime/大小变化）后缓存自动失效；
    - 快速体检通过的缓存不会挡住后续深度体检；
    - cancel 置位时杀掉正在跑的检查进程并尽快返回已发现的问题。
    """
    bad = []
    if not files or not ffmpeg:
        return bad
    todo, skipped = [], 0
    for f in files:
        key = os.path.normcase(os.path.abspath(f))
        sig = _file_sig(f)
        if _cache_hit(cache, key, sig, deep):
            skipped += 1
            continue
        todo.append((f, key, sig))
    if skipped and logf:
        logf(f"（{skipped} 个片段已检查过且文件未变化，跳过复检）")
    if not todo:
        return bad
    from concurrent.futures import ThreadPoolExecutor, as_completed, CancelledError as FutureCancelled
    if workers is None:
        workers = 2 if deep else min(6, max(2, (os.cpu_count() or 4)))
    ex = ThreadPoolExecutor(max_workers=workers)
    try:
        futs = {}
        for f, key, sig in todo:
            fut = ex.submit(check_clip, ffmpeg, f, deep, cancel)
            futs[fut] = (f, key, sig)
        for fut in as_completed(futs):
            f, key, sig = futs[fut]
            try:
                ok, msg = fut.result()
            except (Cancelled, FutureCancelled):
                continue
            except Exception as e:  # noqa: BLE001
                ok, msg = False, f"检查出错：{e}"
            if ok:
                _cache_put(cache, key, sig, deep)
            else:
                bad.append((f, msg))
            if cancel is not None and cancel.is_set():
                for x in futs:
                    x.cancel()
    finally:
        ex.shutdown(wait=True, cancel_futures=True)
    return bad


def build_tasks(opts: Options):
    root = os.path.abspath(opts.root)
    tasks: list[Task] = []
    root_name = os.path.basename(root.rstrip("\\/")) or "根目录"
    st = {"skipped": 0, "ignored_ts": 0}

    def cv(folder, recursive):
        return collect_videos(folder, recursive, opts.include_self, st)

    if opts.mode == "flat":
        files = _sorted(cv(root, True), opts.sort)
        if files:
            t = Task(name=root_name, files=files, out_path="", src_dir=root)
            t.out_path = build_out_path(root_name, root, opts)
            tasks.append(t)
    elif opts.mode == "sub":
        try:
            subs = [d for d in sorted(os.listdir(root), key=natural_key)
                    if os.path.isdir(os.path.join(root, d))]
        except OSError:
            subs = []
        own = _sorted(cv(root, False), opts.sort)
        if own:
            t = Task(name=root_name, files=own, out_path="", src_dir=root)
            t.out_path = build_out_path(root_name, root, opts)
            tasks.append(t)
        for d in subs:
            files = _sorted(cv(os.path.join(root, d), True), opts.sort)
            if not files:
                continue
            t = Task(name=d, files=files, out_path="", src_dir=root)
            t.out_path = build_out_path(d, root, opts)
            tasks.append(t)
    else:  # folder
        groups: dict[str, list] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith("$")]
            for fn in filenames:
                if not is_video(fn):
                    continue
                full = os.path.join(dirpath, fn)
                why = _skip_by_name(fn, full, opts.include_self)
                if why in ("self", "partial"):
                    st["skipped"] += 1
                    continue
                if why == "not_ts":
                    st["ignored_ts"] += 1
                    continue
                groups.setdefault(dirpath, []).append(full)
        groups = {k: _sorted(v, opts.sort) for k, v in groups.items()}
        used = Counter()
        for dirpath in sorted(groups, key=lambda p: natural_key(os.path.relpath(p, root))):
            name = os.path.basename(dirpath.rstrip("\\/")) or root_name
            used[name] += 1
            if used[name] > 1:
                name = f"{name}_{used[name]}"
            files = groups[dirpath]
            t = Task(name=name, files=files, out_path="", src_dir=dirpath)
            t.out_path = build_out_path(name, dirpath, opts)
            tasks.append(t)
    dedupe_out_paths(tasks, opts)
    opts.skipped = st["skipped"]
    opts.ignored_ts = st["ignored_ts"]
    return tasks


# ------------------------------------------------------------------ 命令行

def run_cli(argv):
    ap = argparse.ArgumentParser(description=f"{APP_NAME} v{APP_VER}")
    ap.add_argument("root", help="待合并的根目录")
    ap.add_argument("--mode", choices=["folder", "sub", "flat"], default="folder")
    ap.add_argument("--sort", choices=["name", "mtime"], default="name")
    ap.add_argument("--strategy", choices=["auto", "copy", "encode"], default="auto")
    ap.add_argument("--quality", choices=["fast", "normal", "high"], default="normal")
    ap.add_argument("--out", default="", help="输出目录（默认源文件夹内）")
    ap.add_argument("--no-mirror", action="store_true", help="输出目录不保留子文件夹结构")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--delete-src", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只列出计划，不执行")
    ap.add_argument("--ffmpeg", default="", help="指定 ffmpeg.exe 路径")
    ap.add_argument("--include-self", action="store_true",
                    help="把本工具自己的 *_合并.mp4 成品也当作片段（默认跳过）")
    ap.add_argument("--check", action="store_true",
                    help="只做体检：逐个片段完整解码，列出有问题的文件，不合并")
    ap.add_argument("--check-quick", action="store_true",
                    help="只做快速体检（头部 5 秒 + 尾部 2 秒），速度快但不查中段")
    ap.add_argument("--skip-bad", action="store_true",
                    help="合并前体检，有问题的片段自动跳过（不询问）")
    ap.add_argument("--rescue", action="store_true",
                    help="合并前自动抢救有问题的片段（容错重编码），救不回来的才跳过")
    ap.add_argument("--rescue-cut", action="store_true",
                    help="抢救时切掉检测到的损坏时间段（配合 --rescue）")
    ap.add_argument("--cli", action="store_true", help="强制命令行模式")
    a = ap.parse_args(argv)

    ffmpeg = find_ffmpeg(a.ffmpeg)
    if not ffmpeg:
        print("未找到 ffmpeg.exe，请用 --ffmpeg 指定或安装 ffmpeg。")
        return 2
    ffprobe = find_ffprobe(ffmpeg)
    print(f"引擎: {ffmpeg}\n探测: {ffprobe or '（无，降级解析）'}")

    opts = Options(root=a.root, mode=a.mode, sort=a.sort, strategy=a.strategy,
                   quality=a.quality, out_mode="custom" if a.out else "same",
                   out_dir=a.out, mirror=not a.no_mirror, overwrite=a.overwrite,
                   delete_src=a.delete_src, ffprobe=ffprobe or "",
                   include_self=a.include_self)
    tasks = build_tasks(opts)
    if opts.skipped:
        print(f"已跳过 {opts.skipped} 个本工具成品/临时文件（*_合并.mp4、*_抢救.mp4、*.part.mp4）")
    if opts.ignored_ts:
        print(f"已忽略 {opts.ignored_ts} 个不是视频流的 .ts 文件（如 TypeScript 源码）")
    if not tasks:
        print("选定范围内没有找到视频文件。")
        return 1

    for t in tasks:
        t.infos = [probe(ffmpeg, ffprobe, f) for f in t.files]
        t.duration = sum(x.duration for x in t.infos)
    total = sum(max(t.duration, 0.01) for t in tasks)
    print(f"共 {len(tasks)} 个成品，{sum(len(t.files) for t in tasks)} 个片段，总时长 {fmt_dur(total)}\n")
    for i, t in enumerate(tasks, 1):
        print(f"[{i}/{len(tasks)}] {t.name}  {len(t.files)} 片  -> {t.out_path}")
        if a.dry_run:
            for f in t.files:
                print("      ", os.path.basename(f))
    if a.dry_run:
        return 0

    if a.check or a.check_quick:
        deep = not a.check_quick
        allfiles = [f for t in tasks for f in t.files]
        print(f"开始{'深度' if deep else '快速'}体检：{len(allfiles)} 个片段\n", flush=True)
        bad = []
        from concurrent.futures import ThreadPoolExecutor
        workers = 1 if deep else 6   # 深度解码本身吃满 CPU，串行更快也更稳
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for n, (f, (okf, msg)) in enumerate(zip(allfiles, ex.map(
                    lambda p: check_clip(ffmpeg, p, deep), allfiles)), 1):
                if not okf:
                    bad.append((f, msg))
                    print(f"[{n}/{len(allfiles)}] 有问题：{f}\n              {msg[:150]}")
                elif n % 10 == 0:
                    print(f"[{n}/{len(allfiles)}] 正常…", flush=True)
        print(f"\n体检结束：{len(allfiles)} 个片段，{len(bad)} 个有问题")
        for f, m in bad:
            print(f"  · {f}  ——  {m[:150]}")
        return 0 if not bad else 3

    if a.rescue:
        allfiles = [f for t in tasks for f in t.files]
        print("合并前体检，找出需要抢救的片段…", flush=True)
        from concurrent.futures import ThreadPoolExecutor
        workers = min(6, max(2, (os.cpu_count() or 4)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            bad = [(f, m) for f, (okf, m) in zip(
                allfiles, ex.map(lambda p: check_clip(ffmpeg, p, False), allfiles)) if not okf]
        if bad:
            print(f"发现 {len(bad)} 个问题片段，开始抢救（原片保留不动）：")
            failed = set()
            for p, m in bad:
                print(f"  · {os.path.basename(p)} —— {m[:100]}")
                info = next((i for t in tasks for i in t.infos if i.path == p), None)
                dur = info.duration if info else 0.0
                ranges = []
                if a.rescue_cut:
                    print("    定位损坏时间段…", flush=True)
                    ranges = scan_damage(ffmpeg, p, dur, 20.0, None,
                                         lambda s: print("      " + s))
                stem = os.path.splitext(p)[0]
                new = stem + "_抢救.mp4"
                k = 2
                while os.path.exists(new):
                    new = f"{stem}_抢救_{k}.mp4"
                    k += 1
                try:
                    rescue_clip(ffmpeg, p, new, cut_ranges=ranges, duration=dur,
                                log=lambda s: print("    " + s))
                    nd = _duration_of(ffmpeg, ffprobe, new)
                    if nd < 0.5:
                        raise RuntimeError(f"只救出 {fmt_dur(nd)}，没有可用画面")
                    print(f"    救回：{new}  {fmt_dur(nd)}（原片标称 {fmt_dur(dur)}）")
                    for t in tasks:
                        if p in t.files:
                            t.files = [new if f == p else f for f in t.files]
                            t.infos = [probe(ffmpeg, ffprobe, f) for f in t.files]
                            t.duration = sum(x.duration for x in t.infos)
                except Exception as e:  # noqa: BLE001
                    print(f"    抢救失败：{e}")
                    failed.add(os.path.normcase(os.path.abspath(p)))
            if failed:
                for t in tasks:
                    t.files = [f for f in t.files
                               if os.path.normcase(os.path.abspath(f)) not in failed]
                    t.infos = [i for i in t.infos if i.path in t.files]
                    t.duration = sum(i.duration for i in t.infos)
                tasks = [t for t in tasks if t.files]
                if not tasks:
                    print("抢救后没有可合并内容。")
                    return 1
        else:
            print("全部正常，无需抢救。")

    if a.skip_bad:
        allfiles = [f for t in tasks for f in t.files]
        print("合并前体检…", flush=True)
        from concurrent.futures import ThreadPoolExecutor
        workers = min(6, max(2, (os.cpu_count() or 4)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            bad = [(f, m) for f, (okf, m) in zip(
                allfiles, ex.map(lambda p: check_clip(ffmpeg, p, False), allfiles)) if not okf]
        if bad:
            badset = {os.path.normcase(os.path.abspath(p)) for p, _ in bad}
            print(f"跳过 {len(bad)} 个问题片段：")
            for p, m in bad:
                print(f"  · {p}  ——  {m[:120]}")
            for t in tasks:
                t.files = [f for f in t.files
                           if os.path.normcase(os.path.abspath(f)) not in badset]
                t.infos = [i for i in t.infos if i.path in t.files]
                t.duration = sum(i.duration for i in t.infos)
            tasks = [t for t in tasks if t.files]
            if not tasks:
                print("剔除后没有可合并的内容。")
                return 1
        else:
            print("体检通过，全部正常。")

    ref = Counter(os.path.normcase(os.path.abspath(f)) for t in tasks for f in t.files)

    ok = fail = 0
    for i, t in enumerate(tasks, 1):
        print(f"\n=== [{i}/{len(tasks)}] {t.name} ===", flush=True)
        infos = t.infos
        if any(x.duration <= 0 for x in infos):
            print("  警告：有片段读不到时长")

        last = [0.0]

        def on_pct(p, _t=t):
            if p - last[0] >= 2 or p >= 100:
                last[0] = p
                print(f"\r  进度 {p:5.1f}%", end="", flush=True)

        try:
            merge_group(ffmpeg, infos, t.out_path, opts, on_pct, None, lambda m: print(m))
            if not os.path.exists(t.out_path) or os.path.getsize(t.out_path) == 0:
                raise RuntimeError("未生成有效成品文件")
            out_dur = _duration_of(ffmpeg, ffprobe, t.out_path)
            short = t.duration > 2 and out_dur < t.duration * 0.95
            note = f"（成品 {fmt_dur(out_dur)}，短于合计时长 {fmt_dur(t.duration)}，请抽查）" if short else ""
            print(f"\r  完成：{t.out_path}  {fmt_dur(out_dur)}  {fmt_size(os.path.getsize(t.out_path))}{note}")
            ok += 1
            if opts.delete_src and short:
                print("  成品时长偏短，为安全起见本次不删除源片段，请先抽查成品")
            elif opts.delete_src:
                for f in t.files:
                    if ref[os.path.normcase(os.path.abspath(f))] > 1:
                        continue  # 还被别的任务用着，先不删
                    try:
                        os.remove(f)
                    except OSError:
                        pass
        except Exception as e:  # noqa: BLE001
            print(f"\r  失败：{e}")
            fail += 1
    print(f"\n全部结束：成功 {ok}，失败 {fail}")
    return 0 if fail == 0 else 1


# ------------------------------------------------------------------ 图形界面

def enable_dpi_awareness():
    """让高分屏（125%/150% 缩放）下的 tkinter 界面不发糊"""
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


def run_gui(initial: str = "", autostart: bool = False):
    enable_dpi_awareness()
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    try:
        from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
        has_dnd = True
    except Exception:
        has_dnd = False

    root_cls = TkinterDnD.Tk if has_dnd else tk.Tk

    def _drives():
        try:
            return [d.rstrip("\\") for d in os.listdrives()]
        except Exception:
            return [f"{c}:" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{c}:\\")]

    class FolderDialog(tk.Toplevel):
        """内置目录选择器：不依赖系统对话框，避免个别机器上弹窗跑丢/无响应"""

        def __init__(self, master, title="选择文件夹", initial=""):
            super().__init__(master)
            self.title(title)
            self.transient(master)
            self.geometry("660x480")
            self.minsize(540, 380)
            self.result = None
            self.cur = ""
            self._build()
            self.protocol("WM_DELETE_WINDOW", self._cancel)
            self.bind("<Escape>", lambda e: self._cancel())
            start = initial if (initial and os.path.isdir(initial)) else os.path.expanduser("~")
            self._goto(start)
            self.grab_set()
            self.lift()
            self.focus_force()

        def _build(self):
            self.var_path = tk.StringVar()
            self.var_drive = tk.StringVar()
            top = ttk.Frame(self, padding=(8, 8, 8, 4))
            top.pack(fill="x")
            ttk.Label(top, text="驱动器").pack(side="left")
            self.cmb = ttk.Combobox(top, textvariable=self.var_drive, width=6,
                                    state="readonly", values=_drives())
            self.cmb.pack(side="left", padx=(4, 10))
            self.cmb.bind("<<ComboboxSelected>>", self._on_drive)
            ttk.Label(top, text="路径").pack(side="left")
            ent = ttk.Entry(top, textvariable=self.var_path)
            ent.pack(side="left", fill="x", expand=True, padx=4)
            ent.bind("<Return>", lambda e: self._goto(self.var_path.get()))
            ttk.Button(top, text="转到", width=6,
                       command=lambda: self._goto(self.var_path.get())).pack(side="left")

            mid = ttk.Frame(self, padding=(8, 0, 8, 0))
            mid.pack(fill="both", expand=True)
            self.lb = tk.Listbox(mid, activestyle="dotbox", selectmode="browse")
            sb = ttk.Scrollbar(mid, command=self.lb.yview)
            self.lb.configure(yscrollcommand=sb.set)
            self.lb.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.lb.bind("<Double-Button-1>", self._on_open)
            self.lb.bind("<Right>", self._on_open)
            self.lb.bind("<Return>", self._on_open)

            bot = ttk.Frame(self, padding=8)
            bot.pack(fill="x")
            ttk.Button(bot, text="上一级", width=8, command=self._up).pack(side="left")
            ttk.Button(bot, text="新建文件夹", width=12, command=self._mkdir).pack(side="left", padx=6)
            ttk.Button(bot, text="取消", width=8, command=self._cancel).pack(side="right")
            ttk.Button(bot, text="选择此文件夹", width=14, command=self._ok).pack(side="right", padx=6)
            self.lbl = ttk.Label(bot, text="")
            self.lbl.pack(side="left", padx=10)

        def _on_drive(self, _e=None):
            d = self.var_drive.get()
            if d:
                self._goto(d.rstrip("\\") + "\\")

        def _goto(self, path):
            path = (path or "").strip().strip('"')
            if not path:
                return
            path = os.path.abspath(os.path.expandvars(path))
            try:
                entries = [e for e in os.scandir(path) if e.is_dir(follow_symlinks=False)]
            except OSError as e:
                self.lbl.configure(text=f"打不开：{e.strerror or e}")
                return
            self.cur = path
            self.var_path.set(path)
            self.var_drive.set(os.path.splitdrive(path)[0] + "\\")
            self.lb.delete(0, "end")
            for e in sorted(entries, key=lambda x: natural_key(x.name)):
                if not e.name.startswith("$"):
                    self.lb.insert("end", e.name)
            self.lbl.configure(text=f"{len(entries)} 个子文件夹")
            self.lb.focus_set()

        def _on_open(self, _e=None):
            sel = self.lb.curselection()
            if not sel:
                return
            self._goto(os.path.join(self.cur, self.lb.get(sel[0])))

        def _up(self):
            parent = os.path.dirname(self.cur.rstrip("\\"))
            if parent:
                self._goto(parent)

        def _mkdir(self):
            from tkinter import simpledialog
            name = simpledialog.askstring("新建文件夹", "文件夹名：", parent=self)
            if not name:
                return
            try:
                p = os.path.join(self.cur, name)
                os.makedirs(p, exist_ok=True)
                self._goto(p)
            except OSError as e:
                self.lbl.configure(text=f"创建失败：{e}")

        def _ok(self):
            self.result = self.cur
            self._close()

        def _cancel(self):
            self.result = None
            self._close()

        def _close(self):
            try:
                self.grab_release()
            except Exception:
                pass
            self.destroy()

    def ask_folder(master, title, initial="", log=None):
        try:
            dlg = FolderDialog(master, title, initial)
            master.wait_window(dlg)
            return dlg.result
        except Exception as e:  # noqa: BLE001
            if log:
                log(f"内置目录选择器出错：{e}")
            try:
                kw = {"parent": master, "title": title}
                if initial and os.path.isdir(initial):
                    kw["initialdir"] = initial
                return filedialog.askdirectory(**kw) or None
            except Exception as e2:  # noqa: BLE001
                if log:
                    log(f"系统目录对话框也打不开：{e2}")
                return None

    class ClipPicker(tk.Toplevel):
        """挑选文件夹里的一部分视频：勾选要拼的片段，合成一个成品"""

        def __init__(self, master, initial, ffmpeg, ffprobe):
            super().__init__(master)
            self.title("挑选要合并的片段")
            self.geometry("940x580")
            self.minsize(780, 460)
            self.transient(master)
            self.ffmpeg = ffmpeg
            self.ffprobe = ffprobe
            self.result = None
            self.files = []
            self.row_of = {}
            self.dur = {}
            self.q = queue.Queue()
            self.cur = os.path.abspath(initial) if (initial and os.path.isdir(initial)) else os.path.expanduser("~")
            self._auto_name = ""
            self.closed = False
            self._build()
            self.protocol("WM_DELETE_WINDOW", self._cancel)
            self.bind("<Escape>", lambda e: self._cancel())
            self._goto(self.cur)
            self.grab_set()
            self.lift()
            self.focus_force()
            self.after(120, self._poll)

        def _build(self):
            top = ttk.Frame(self, padding=(8, 8, 8, 4))
            top.pack(fill="x")
            ttk.Label(top, text="文件夹").pack(side="left")
            self.var_dir = tk.StringVar()
            ent = ttk.Entry(top, textvariable=self.var_dir)
            ent.pack(side="left", fill="x", expand=True, padx=6)
            ent.bind("<Return>", lambda e: self._goto(self.var_dir.get()))
            ttk.Button(top, text="浏览…", width=8, command=self._browse).pack(side="left")
            ttk.Button(top, text="刷新", width=6,
                       command=lambda: self._goto(self.var_dir.get())).pack(side="left", padx=6)
            self.var_sub = tk.BooleanVar(value=False)
            ttk.Checkbutton(top, text="含子文件夹", variable=self.var_sub,
                            command=lambda: self._goto(self.cur)).pack(side="left")
            self.var_self = tk.BooleanVar(value=False)
            ttk.Checkbutton(top, text="显示本工具成品", variable=self.var_self,
                            command=lambda: self._goto(self.cur)).pack(side="left", padx=(6, 0))

            mid = ttk.Frame(self, padding=(8, 0, 8, 0))
            mid.pack(fill="both", expand=True)
            cols = ("chk", "name", "size", "dur")
            self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
            for c, h, w, anchor in (("chk", "选", 48, "center"), ("name", "文件名", 560, "w"),
                                    ("size", "大小", 90, "center"), ("dur", "时长", 90, "center")):
                self.tree.heading(c, text=h)
                self.tree.column(c, width=w, anchor=anchor, stretch=(c == "name"))
            sb = ttk.Scrollbar(mid, command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<Button-1>", self._on_click)
            self.tree.bind("<space>", self._toggle_rows)

            bot = ttk.Frame(self, padding=8)
            bot.pack(fill="x")
            ttk.Button(bot, text="全选", width=8, command=lambda: self._set_all(True)).pack(side="left")
            ttk.Button(bot, text="全不选", width=8, command=lambda: self._set_all(False)).pack(side="left", padx=6)
            ttk.Button(bot, text="反选", width=8, command=self._invert).pack(side="left")
            self.var_sel = tk.StringVar(value="已选 0 个")
            ttk.Label(bot, textvariable=self.var_sel).pack(side="left", padx=12)
            ttk.Label(bot, text="任务名").pack(side="left")
            self.var_name = tk.StringVar()
            ttk.Entry(bot, textvariable=self.var_name, width=22).pack(side="left", padx=6)
            ttk.Button(bot, text="取消", width=8, command=self._cancel).pack(side="right")
            ttk.Button(bot, text="确定", width=10, command=self._ok).pack(side="right", padx=6)

        def _browse(self):
            d = ask_folder(self, "选择片段所在的文件夹", self.cur, None)
            if d:
                self._goto(d)
            try:
                self.grab_set()
            except Exception:
                pass

        def _goto(self, path):
            path = (path or "").strip().strip('"')
            if not path or not os.path.isdir(path):
                if path:
                    self.var_sel.set("打不开这个文件夹：路径不存在")
                return
            self.cur = os.path.abspath(path)
            self.var_dir.set(self.cur)
            files = collect_videos(self.cur, bool(self.var_sub.get()),
                                   include_self=bool(self.var_self.get()))
            self.dur = {}
            self.tree.delete(*self.tree.get_children())
            if not files:
                self.var_sel.set("这个文件夹里没有视频")
            for i, f in enumerate(files):
                size = os.path.getsize(f) if os.path.isfile(f) else 0
                name = os.path.relpath(f, self.cur) if self.var_sub.get() else os.path.basename(f)
                self.tree.insert("", "end", iid=str(i),
                                 values=("☑", name, fmt_size(size), "…"))
            self.files = files
            auto = os.path.basename(self.cur.rstrip("\\")) or "手动任务"
            cur_name = self.var_name.get().strip()
            if not cur_name or cur_name == self._auto_name:
                self.var_name.set(auto)
            self._auto_name = auto
            self._refresh_count()
            self._probe_async(files)

        def _probe_async(self, files):
            if not self.ffmpeg:
                return

            def work():
                for f in files:
                    if self.closed:
                        return
                    try:
                        d = probe(self.ffmpeg, self.ffprobe, f).duration
                    except Exception:
                        d = 0.0
                    self.q.put((f, d))

            threading.Thread(target=work, daemon=True).start()

        def _poll(self):
            if self.closed:
                return
            try:
                while True:
                    f, d = self.q.get_nowait()
                    self.dur[f] = d
                    i = self.files.index(f) if f in self.files else -1
                    if i >= 0 and self.tree.exists(str(i)):
                        v = list(self.tree.item(str(i), "values"))
                        v[3] = fmt_dur(d) if d else "读不出"
                        self.tree.item(str(i), values=v)
                    self._refresh_count()
            except queue.Empty:
                pass
            try:
                self.after(150, self._poll)
            except Exception:  # noqa: BLE001  窗口已关
                pass

        def _checked(self, iid):
            try:
                return self.tree.item(iid, "values")[0] == "☑"
            except Exception:
                return False

        def _set_check(self, iid, flag):
            v = list(self.tree.item(iid, "values"))
            v[0] = "☑" if flag else "☐"
            self.tree.item(iid, values=v)

        def _on_click(self, event):
            if self.tree.identify_region(event.x, event.y) != "cell":
                return None
            if self.tree.identify_column(event.x) != "#1":
                return None
            iid = self.tree.identify_row(event.y)
            if not iid:
                return None
            self._set_check(iid, not self._checked(iid))
            self._refresh_count()
            return "break"

        def _toggle_rows(self, _e=None):
            for iid in self.tree.selection():
                self._set_check(iid, not self._checked(iid))
            self._refresh_count()

        def _set_all(self, flag):
            for iid in self.tree.get_children():
                self._set_check(iid, flag)
            self._refresh_count()

        def _invert(self):
            for iid in self.tree.get_children():
                self._set_check(iid, not self._checked(iid))
            self._refresh_count()

        def _picked(self):
            out = []
            for iid in self.tree.get_children():
                if self._checked(iid):
                    out.append(self.files[int(iid)])
            return out

        def _refresh_count(self):
            if not self.files:
                self.var_sel.set("这个文件夹里没有视频")
                return
            picked = self._picked()
            total = sum(self.dur.get(f, 0.0) for f in picked)
            self.var_sel.set(f"已选 {len(picked)}/{len(self.files)} 个，共 {fmt_dur(total)}")

        def _ok(self):
            picked = self._picked()
            if not picked:
                messagebox.showwarning(APP_NAME, "还没有勾选任何片段", parent=self)
                return
            name = self.var_name.get().strip() or "手动任务"
            self.result = (picked, name)
            self._close()

        def _cancel(self):
            self.result = None
            self._close()

        def _close(self):
            self.closed = True
            try:
                self.grab_release()
            except Exception:
                pass
            self.destroy()

    class TaskEdit(tk.Toplevel):
        """编辑已生成任务：去掉不要的片段、调整顺序、改成品名"""

        def __init__(self, master, task: Task):
            super().__init__(master)
            self.title(f"编辑片段：{task.name}")
            self.geometry("860x540")
            self.minsize(720, 420)
            self.transient(master)
            self.task = task
            self.result = None
            self.items = list(task.files)
            self.checked = {f: True for f in self.items}
            self.durs = {}
            for info in (task.infos or []):
                self.durs[info.path] = info.duration
            self._build()
            self.protocol("WM_DELETE_WINDOW", self._cancel)
            self.bind("<Escape>", lambda e: self._cancel())
            self._refill()
            self.grab_set()
            self.lift()
            self.focus_force()

        def _build(self):
            mid = ttk.Frame(self, padding=(8, 8, 8, 0))
            mid.pack(fill="both", expand=True)
            cols = ("chk", "idx", "name", "dur")
            self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
            for c, h, w, anchor in (("chk", "选", 48, "center"), ("idx", "#", 46, "center"),
                                    ("name", "文件名", 620, "w"), ("dur", "时长", 90, "center")):
                self.tree.heading(c, text=h)
                self.tree.column(c, width=w, anchor=anchor, stretch=(c == "name"))
            sb = ttk.Scrollbar(mid, command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<Button-1>", self._on_click)
            self.tree.bind("<space>", self._toggle_rows)

            bot = ttk.Frame(self, padding=8)
            bot.pack(fill="x")
            ttk.Button(bot, text="上移", width=8, command=lambda: self._move(-1)).pack(side="left")
            ttk.Button(bot, text="下移", width=8, command=lambda: self._move(1)).pack(side="left", padx=6)
            ttk.Button(bot, text="全选", width=8, command=lambda: self._set_all(True)).pack(side="left")
            ttk.Button(bot, text="全不选", width=8, command=lambda: self._set_all(False)).pack(side="left", padx=6)
            self.var_sel = tk.StringVar()
            ttk.Label(bot, textvariable=self.var_sel).pack(side="left", padx=10)
            ttk.Button(bot, text="取消", width=8, command=self._cancel).pack(side="right")
            ttk.Button(bot, text="确定", width=10, command=self._ok).pack(side="right", padx=6)

            nm = ttk.Frame(self, padding=(8, 0, 8, 8))
            nm.pack(fill="x")
            ttk.Label(nm, text="成品名").pack(side="left")
            self.var_name = tk.StringVar(value=self.task.name)
            ttk.Entry(nm, textvariable=self.var_name, width=32).pack(side="left", padx=6)

        def _refill(self):
            self.tree.delete(*self.tree.get_children())
            for i, f in enumerate(self.items):
                d = self.durs.get(f, 0.0)
                self.tree.insert("", "end", iid=str(i), values=(
                    "☑" if self.checked.get(f, True) else "☐",
                    i + 1, os.path.basename(f), fmt_dur(d) if d else "…"))
            picked = [f for f in self.items if self.checked.get(f, True)]
            self.var_sel.set(f"已选 {len(picked)}/{len(self.items)} 个")

        def _checked(self, iid):
            return self.tree.item(iid, "values")[0] == "☑"

        def _set_check(self, iid, flag):
            f = self.items[int(iid)]
            self.checked[f] = flag
            v = list(self.tree.item(iid, "values"))
            v[0] = "☑" if flag else "☐"
            self.tree.item(iid, values=v)

        def _on_click(self, event):
            if self.tree.identify_region(event.x, event.y) != "cell":
                return None
            if self.tree.identify_column(event.x) != "#1":
                return None
            iid = self.tree.identify_row(event.y)
            if not iid:
                return None
            self._set_check(iid, not self._checked(iid))
            self._refresh_count()
            return "break"

        def _toggle_rows(self, _e=None):
            for iid in self.tree.selection():
                self._set_check(iid, not self._checked(iid))
            self._refresh_count()

        def _set_all(self, flag):
            for iid in self.tree.get_children():
                self._set_check(iid, flag)
            self._refresh_count()

        def _refresh_count(self):
            picked = [f for f in self.items if self.checked.get(f, True)]
            total = sum(self.durs.get(f, 0.0) for f in picked)
            self.var_sel.set(f"已选 {len(picked)}/{len(self.items)} 个，共 {fmt_dur(total)}")

        def _move(self, delta):
            sel = self.tree.selection()
            if not sel:
                return
            i = int(sel[0])
            j = i + delta
            if j < 0 or j >= len(self.items):
                return
            self.items[i], self.items[j] = self.items[j], self.items[i]
            self._refill()
            self.tree.selection_set(str(j))
            self.tree.see(str(j))

        def _ok(self):
            picked = [f for f in self.items if self.checked.get(f, True)]
            if not picked:
                messagebox.showwarning(APP_NAME, "至少要保留一个片段", parent=self)
                return
            self.result = (self.var_name.get().strip() or self.task.name, picked)
            self._close()

        def _cancel(self):
            self.result = None
            self._close()

        def _close(self):
            try:
                self.grab_release()
            except Exception:
                pass
            self.destroy()

    class App(root_cls):
        def __init__(self):
            super().__init__()
            self.title(f"{APP_NAME} v{APP_VER}")
            self.geometry("1060x720")
            self.minsize(900, 620)
            try:
                ico = os.path.join(app_dir(), "icon.ico")
                if os.path.isfile(ico):
                    self.iconbitmap(ico)
            except Exception:  # noqa: BLE001
                pass
            self.ffmpeg = find_ffmpeg()
            self.ffprobe = find_ffprobe(self.ffmpeg) if self.ffmpeg else None
            self.tasks: list[Task] = []
            self.manual_specs: list[dict] = []
            self.q = queue.Queue()
            self._ok_cache: dict = {}   # (mtime, size) -> 深度通过，文件改动自动失效
            self.cancel = threading.Event()
            self.running = False
            self._scanning = False
            self._scan_seq = 0
            self._start_after_scan = False
            self._check_after_scan = False
            self._merge_opts: Options | None = None
            self._closing = False
            self._close_ticks = 0
            self.auto = autostart
            self.total_dur = 0.0
            self.done_dur = 0.0
            self.last_dir = ""
            self._skip_confirm = False
            self.report_callback_exception = self._on_tk_error
            self._build_ui()
            self._load_settings()
            self.protocol("WM_DELETE_WINDOW", self._on_close)
            if has_dnd:
                try:
                    self.drop_target_register(DND_FILES)
                    self.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:
                    pass
            self.after(120, self._poll)
            if not self.ffmpeg:
                self.log("未找到 ffmpeg.exe，请点击[引擎]按钮指定。")
            else:
                self.log(f"引擎：{self.ffmpeg}")
                self.log(f"探测：{self.ffprobe or '未找到 ffprobe，使用 ffmpeg 文本解析'}")
            if initial and os.path.isdir(initial):
                self.var_root.set(os.path.normpath(initial))
                self.after(300, self.scan)
                if autostart:
                    self.after(1500, self.start)
            if os.environ.get("VMERGE_TEST_DELETE") == "1":  # 自测用：跳过删源确认
                self.var_delete.set(True)
                self._skip_confirm = True
            if os.environ.get("VMERGE_TEST_YES") == "1":  # 自测用：所有确认框自动选"是"
                self._skip_confirm = True
            tp = os.environ.get("VMERGE_TEST_PICK")
            if tp == "1":  # 自测用：自动弹目录选择器
                self.after(700, self.pick_root)
            elif tp == "2":  # 自测用：自动弹片段挑选
                self.after(700, self.add_clips)
            elif tp == "3":  # 自测用：模拟"只选目录里的前几个片段"
                self.after(500, self._test_manual)
            if os.environ.get("VMERGE_TEST_MSG") == "1":  # 自测用：验证消息框能弹出
                self.after(700, self._test_msgbox)
            if os.environ.get("VMERGE_TEST_CHECK") == "1":  # 自测用：自动点[体检]
                def _auto_check():
                    self.scan()
                    self.after(1200, self.check_tasks)
                self.after(600, _auto_check)

        def _test_msgbox(self):
            def close():
                try:
                    self.nametowidget(".__tk__messagebox").destroy()
                except Exception:  # noqa: BLE001
                    pass
            self.after(900, close)
            try:
                messagebox.showinfo(APP_NAME, "自测弹窗：能弹出说明消息框已修好", parent=self)
                print("MSG_RESULT ok", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"MSG_RESULT fail {e}", flush=True)
            self.after(300, self.destroy)

        def _test_manual(self):
            try:
                take = int(os.environ.get("VMERGE_TEST_TAKE") or 3)
            except ValueError:
                take = 3
            files = collect_videos(self.var_root.get().strip(), False)[:max(1, take)]
            if not files:
                return
            self.manual_specs.append({"name": "自测_部分片段", "files": files})
            self.log(f"自测：加入手动任务（{len(files)} 片）")
            self.scan()
            if self.auto:
                self.after(800, self.start)

        # ---------------- UI
        def _build_ui(self):
            import tkinter as tk
            from tkinter import ttk
            pad = {"padx": 6, "pady": 4}
            frm = ttk.Frame(self, padding=(10, 8))
            frm.pack(fill="x")

            ttk.Label(frm, text="源目录").grid(row=0, column=0, sticky="w")
            self.var_root = tk.StringVar()
            ttk.Entry(frm, textvariable=self.var_root).grid(row=0, column=1, columnspan=5, sticky="ew", padx=6)
            ttk.Button(frm, text="浏览…", command=self.pick_root, width=8).grid(row=0, column=6)
            ttk.Button(frm, text="引擎", command=self.pick_ffmpeg, width=6).grid(row=0, column=7, padx=(4, 0))

            ttk.Label(frm, text="分组方式").grid(row=1, column=0, sticky="w", pady=(8, 0))
            self.var_mode = tk.StringVar(value="按文件夹分组（推荐）")
            mode_box = ttk.Combobox(frm, textvariable=self.var_mode, width=22, state="readonly",
                                    values=["按文件夹分组（推荐）", "每个一级子文件夹", "整个目录合成一个"])
            mode_box.grid(row=1, column=1, sticky="w", padx=6, pady=(8, 0))

            ttk.Label(frm, text="排序").grid(row=1, column=2, sticky="e", pady=(8, 0))
            self.var_sort = tk.StringVar(value="文件名自然序")
            ttk.Combobox(frm, textvariable=self.var_sort, width=14, state="readonly",
                         values=["文件名自然序", "修改时间"]).grid(row=1, column=3, sticky="w", padx=6, pady=(8, 0))

            ttk.Label(frm, text="合并方式").grid(row=1, column=4, sticky="e", pady=(8, 0))
            self.var_strategy = tk.StringVar(value="智能（推荐）")
            ttk.Combobox(frm, textvariable=self.var_strategy, width=18, state="readonly",
                         values=["智能（推荐）", "仅无损拼接（最快）", "强制重编码（最兼容）"]
                         ).grid(row=1, column=5, sticky="w", padx=6, pady=(8, 0))

            ttk.Label(frm, text="画质").grid(row=1, column=6, sticky="e", pady=(8, 0))
            self.var_quality = tk.StringVar(value="均衡")
            ttk.Combobox(frm, textvariable=self.var_quality, width=8, state="readonly",
                         values=["快速", "均衡", "高画质"]).grid(row=1, column=7, sticky="w", pady=(8, 0))

            self.var_outmode = tk.BooleanVar(value=False)
            self.var_mirror = tk.BooleanVar(value=True)
            self.var_overwrite = tk.BooleanVar(value=False)
            self.var_delete = tk.BooleanVar(value=False)
            ttk.Checkbutton(frm, text="输出到指定目录", variable=self.var_outmode,
                            command=self._toggle_out).grid(row=2, column=0, sticky="w", pady=(8, 0))
            self.ent_out = ttk.Entry(frm)
            self.ent_out.grid(row=2, column=1, columnspan=5, sticky="ew", padx=6, pady=(8, 0))
            self.btn_out = ttk.Button(frm, text="选择…", command=self.pick_out, width=8)
            self.btn_out.grid(row=2, column=6, pady=(8, 0), sticky="w")
            self.chk_mirror = ttk.Checkbutton(frm, text="保留子文件夹结构", variable=self.var_mirror)
            self.chk_mirror.grid(row=2, column=7, sticky="w", pady=(8, 0))

            ttk.Checkbutton(frm, text="覆盖同名成品", variable=self.var_overwrite
                            ).grid(row=3, column=2, sticky="w", pady=(6, 0))
            ttk.Checkbutton(frm, text="合并成功后删除源片段", variable=self.var_delete
                            ).grid(row=3, column=3, columnspan=2, sticky="w", pady=(6, 0))
            self.var_self = tk.BooleanVar(value=False)
            ttk.Checkbutton(frm, text="连本工具成品一起当片段（*_合并.mp4）",
                            variable=self.var_self).grid(row=3, column=5, columnspan=2,
                                                         sticky="w", pady=(6, 0))
            self.var_precheck = tk.BooleanVar(value=True)
            ttk.Checkbutton(frm, text="开始前体检片段", variable=self.var_precheck
                            ).grid(row=3, column=7, sticky="w", pady=(6, 0))

            frm.columnconfigure(1, weight=1)

            bar = ttk.Frame(self, padding=(10, 0))
            bar.pack(fill="x")
            self.btn_scan = ttk.Button(bar, text="扫描预览", command=self.scan, width=12)
            self.btn_scan.pack(side="left")
            ttk.Button(bar, text="选片段…", command=self.add_clips, width=11
                       ).pack(side="left", padx=(6, 0))
            ttk.Button(bar, text="编辑所选", command=self.edit_selected, width=10
                       ).pack(side="left", padx=6)
            ttk.Button(bar, text="移除所选", command=self.remove_selected, width=10
                       ).pack(side="left")
            self.btn_check = ttk.Button(bar, text="体检", command=self.check_tasks, width=7)
            self.btn_check.pack(side="left", padx=(6, 0))
            self.btn_run = ttk.Button(bar, text="开始合并", command=self.start, width=12)
            self.btn_run.pack(side="left", padx=6)
            self.btn_stop = ttk.Button(bar, text="停止", command=self.stop, width=8, state="disabled")
            self.btn_stop.pack(side="left")
            ttk.Button(bar, text="打开成品", command=self.open_selected, width=10
                       ).pack(side="left", padx=6)
            ttk.Button(bar, text="输出文件夹", command=self.open_out, width=12
                       ).pack(side="left")

            tf = ttk.Frame(self)
            tf.pack(fill="both", expand=True, padx=10, pady=(6, 0))
            cols = ("idx", "name", "count", "dur", "status")
            self.tree = ttk.Treeview(tf, columns=cols, show="headings", height=11)
            for c, t, w in zip(cols,
                               ("#", "成品名", "片段数", "总时长", "状态"),
                               (42, 420, 70, 90, 240)):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, anchor="w" if c == "name" else "center",
                                 stretch=(c in ("name", "status")))
            tsb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=tsb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            tsb.pack(side="right", fill="y")
            self.tree.bind("<Double-1>", self._on_tree_dbl)
            self.tree.bind("<Button-3>", self._on_tree_ctx)

            pf = ttk.Frame(self, padding=(10, 6))
            pf.pack(fill="x")
            self.pb = ttk.Progressbar(pf, mode="determinate", maximum=100)
            self.pb.pack(fill="x")
            self.var_stat = tk.StringVar(value="就绪")
            ttk.Label(pf, textvariable=self.var_stat).pack(anchor="w", pady=(4, 0))

            lf = ttk.Frame(self, padding=(10, 0, 10, 10))
            lf.pack(fill="both", expand=True)
            self.txt = tk.Text(lf, height=9, wrap="none", state="disabled",
                               font=("Consolas", 9))
            vsb = ttk.Scrollbar(lf, orient="vertical", command=self.txt.yview)
            hsb = ttk.Scrollbar(lf, orient="horizontal", command=self.txt.xview)
            self.txt.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
            self.txt.grid(row=0, column=0, sticky="nsew")
            vsb.grid(row=0, column=1, sticky="ns")
            hsb.grid(row=1, column=0, sticky="ew")
            lf.rowconfigure(0, weight=1)
            lf.columnconfigure(0, weight=1)
            self.txt.bind("<Button-3>", self._on_log_ctx)
            self._toggle_out()

        def _toggle_out(self):
            state = "normal" if self.var_outmode.get() else "disabled"
            self.ent_out.configure(state=state)
            self.btn_out.configure(state=state)
            self.chk_mirror.configure(state=state)

        def _on_drop(self, event):
            data = event.data
            paths = [p for p in (self.tk.splitlist(data) if data else []) if p]
            if not paths:
                return
            dirs = [p for p in paths if os.path.isdir(p)]
            if dirs:
                self.var_root.set(os.path.normpath(dirs[0]))
                self.scan()
                return
            vids = [p for p in paths if os.path.isfile(p) and is_video(p)]
            if vids:
                if len(vids) == 1:
                    self.var_root.set(os.path.dirname(vids[0]))
                    self.scan()
                else:
                    name = f"拖入_{len(vids)}片"
                    self.manual_specs.append({"name": name, "files": vids})
                    self.log(f"拖入 {len(vids)} 个视频，已建成手动任务「{name}」")
                    self.scan()

        # -------- 设置记忆 / 关闭处理 / 忙碌态
        def _settings_file(self) -> str:
            return os.path.join(app_dir(), "settings.json")

        def _load_settings(self):
            p = self._settings_file()
            if not os.path.isfile(p):
                return
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
            except Exception:  # noqa: BLE001
                return
            if not isinstance(d, dict):
                return
            try:
                if d.get("ffmpeg") and os.path.isfile(d["ffmpeg"]):
                    self.ffmpeg = d["ffmpeg"]
                    self.ffprobe = find_ffprobe(self.ffmpeg)
                if d.get("root") and os.path.isdir(d["root"]):
                    self.var_root.set(d["root"])
                if d.get("last_dir") and os.path.isdir(d["last_dir"]):
                    self.last_dir = d["last_dir"]
                if d.get("out_dir"):
                    self.ent_out.delete(0, "end")
                    self.ent_out.insert(0, d["out_dir"])
                self.var_outmode.set(bool(d.get("outmode", False)))
                self.var_mirror.set(bool(d.get("mirror", True)))
                self.var_overwrite.set(bool(d.get("overwrite", False)))
                self.var_delete.set(bool(d.get("delete", False)))
                self.var_self.set(bool(d.get("include_self", False)))
                self.var_precheck.set(bool(d.get("precheck", True)))
                for var, key in ((self.var_mode, "mode"), (self.var_sort, "sort"),
                                 (self.var_strategy, "strategy"),
                                 (self.var_quality, "quality")):
                    if d.get(key):
                        var.set(d[key])
                self._toggle_out()
            except Exception:  # noqa: BLE001
                pass

        def _save_settings(self):
            d = {
                "root": self.var_root.get().strip(),
                "last_dir": self.last_dir,
                "ffmpeg": self.ffmpeg or "",
                "mode": self.var_mode.get(),
                "sort": self.var_sort.get(),
                "strategy": self.var_strategy.get(),
                "quality": self.var_quality.get(),
                "outmode": self.var_outmode.get(),
                "out_dir": self.ent_out.get().strip(),
                "mirror": self.var_mirror.get(),
                "overwrite": self.var_overwrite.get(),
                "delete": self.var_delete.get(),
                "include_self": self.var_self.get(),
                "precheck": self.var_precheck.get(),
            }
            try:
                with open(self._settings_file(), "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=2)
            except OSError:
                pass

        def _set_busy(self, busy: bool, stop: bool = True):
            state = "disabled" if busy else "normal"
            self.btn_run.configure(state=state)
            self.btn_scan.configure(state=state)
            self.btn_check.configure(state=state)
            self.btn_stop.configure(state="normal" if (busy and stop) else "disabled")

        def _finish_idle(self, stat: str = ""):
            self.running = False
            self._set_busy(False)
            if stat:
                self.var_stat.set(stat)

        def _on_close(self):
            if self._closing:
                return
            if self.running or self._scanning:
                if not self._skip_confirm and not messagebox.askyesno(
                        APP_NAME,
                        "任务还在进行中，确定退出？\n正在处理的片段会被中止，不会留下残缺的成品。",
                        parent=self):
                    return
                self._closing = True
                self._close_ticks = 0
                try:
                    self._save_settings()
                except Exception:  # noqa: BLE001
                    pass
                self.cancel.set()
                self.var_stat.set("正在停止并退出…")
                self.after(100, self._poll_close)
                return
            try:
                self._save_settings()
            except Exception:  # noqa: BLE001
                pass
            self.destroy()

        def _poll_close(self):
            self._close_ticks += 1
            if (self.running or self._scanning) and self._close_ticks < 80:
                self.after(100, self._poll_close)
                return
            self.destroy()

        def _on_tree_ctx(self, event):
            import tkinter as tk
            row = self.tree.identify_row(event.y)
            if not row:
                return "break"
            self.tree.selection_set(row)
            m = tk.Menu(self, tearoff=0)
            m.add_command(label="打开成品", command=self._open_task_output)
            m.add_command(label="打开所在文件夹", command=self._open_task_folder)
            m.add_command(label="复制成品路径", command=self._copy_task_path)
            m.add_separator()
            m.add_command(label="编辑片段…", command=self.edit_selected)
            m.add_command(label="移除任务", command=self.remove_selected)
            try:
                m.tk_popup(event.x_root, event.y_root)
            finally:
                m.grab_release()
            return "break"

        def _on_log_ctx(self, event):
            import tkinter as tk
            m = tk.Menu(self, tearoff=0)
            m.add_command(label="复制全部日志", command=self._copy_log)
            m.add_command(label="清空日志", command=self._clear_log)
            try:
                m.tk_popup(event.x_root, event.y_root)
            finally:
                m.grab_release()
            return "break"

        def _copy_log(self):
            try:
                self.clipboard_clear()
                self.clipboard_append(self.txt.get("1.0", "end-1c"))
            except Exception:  # noqa: BLE001
                pass

        def _clear_log(self):
            self.txt.configure(state="normal")
            self.txt.delete("1.0", "end")
            self.txt.configure(state="disabled")

        # ---------------- 交互
        def log(self, msg):
            ts = time.strftime("%H:%M:%S")
            self.txt.configure(state="normal")
            self.txt.insert("end", f"[{ts}] {msg}\n")
            self.txt.see("end")
            self.txt.configure(state="disabled")
            _write_debug_log(msg)

        def _on_tk_error(self, exc, val, tb):
            import traceback
            msg = "".join(traceback.format_exception(exc, val, tb))
            self.log(f"界面异常：{val}")
            _write_debug_log("TRACEBACK\n" + msg)
            try:
                messagebox.showerror(APP_NAME, f"操作出错：{val}", parent=self)
            except Exception:
                pass

        def pick_root(self):
            start = self.var_root.get().strip() or getattr(self, "last_dir", "")
            self.log("正在打开目录选择器…")
            d = ask_folder(self, "选择需要合并的根目录", start, self.log)
            if d:
                self.last_dir = d
                self.var_root.set(os.path.normpath(d))
                self.log(f"已选源目录：{d}")
                self.scan()
            else:
                self.log("未选择目录（也可以把路径直接粘到“源目录”框里）")

        def pick_out(self):
            start = self.ent_out.get().strip() or getattr(self, "last_dir", "")
            self.log("正在打开目录选择器…")
            d = ask_folder(self, "选择输出目录", start, self.log)
            if d:
                self.last_dir = d
                self.ent_out.delete(0, "end")
                self.ent_out.insert(0, os.path.normpath(d))
                self.var_outmode.set(True)
                self._toggle_out()
                self.log(f"输出目录：{d}")
            else:
                self.log("未选择输出目录")

        def pick_ffmpeg(self):
            try:
                self.lift()
                p = filedialog.askopenfilename(parent=self, title="选择 ffmpeg.exe",
                                               filetypes=[("ffmpeg", "ffmpeg.exe"),
                                                          ("可执行文件", "*.exe")])
            except Exception as e:  # noqa: BLE001
                self.log(f"打开文件对话框失败：{e}")
                p = ""
            if p:
                self.ffmpeg = p
                self.ffprobe = find_ffprobe(p)
                self.log(f"已指定引擎：{p}")
            elif not self.ffmpeg:
                self.log("也可以把 ffmpeg.exe 复制到本程序目录，重启后会自动识别")

        # 注意：不能叫 _options。tkinter 内部 Misc._options() 会被消息框/文件对话框
        # 以 master._options(dict) 的形式调用，同名会覆盖它导致所有弹窗报
        # "takes 1 positional argument but 2 were given"。
        def _ui_options(self) -> Options:
            mode = {"按文件夹分组（推荐）": "folder",
                    "每个一级子文件夹": "sub",
                    "整个目录合成一个": "flat"}[self.var_mode.get()]
            strat = {"智能（推荐）": "auto", "仅无损拼接（最快）": "copy",
                     "强制重编码（最兼容）": "encode"}[self.var_strategy.get()]
            qual = {"快速": "fast", "均衡": "normal", "高画质": "high"}[self.var_quality.get()]
            sort = "mtime" if self.var_sort.get() == "修改时间" else "name"
            out_dir = self.ent_out.get().strip()
            return Options(
                root=self.var_root.get().strip(), mode=mode, sort=sort, strategy=strat,
                quality=qual, out_mode="custom" if (self.var_outmode.get() and out_dir) else "same",
                out_dir=out_dir, mirror=self.var_mirror.get(),
                overwrite=self.var_overwrite.get(), delete_src=self.var_delete.get(),
                ffprobe=self.ffprobe or "", include_self=self.var_self.get(),
            )

        # -------- 片段体检（找出坏片段，避免整组白跑）
        def _check_files(self, files, deep=False, logf=None, cancel=None):
            """并行体检，返回 [(路径, 说明)]，只包含有问题的片段；logf 用于后台线程写日志"""
            return check_files_batch(self.ffmpeg, files, deep, self._ok_cache,
                                     cancel=cancel, logf=logf)

        def _drop_files(self, badset, logf=None):
            """纯逻辑：把指定片段从任务里剔除（不碰界面，可在后台线程调用）"""
            say = logf or self.log
            kept = []
            for t in self.tasks:
                keep_files = [f for f in t.files
                              if os.path.normcase(os.path.abspath(f)) not in badset]
                if len(keep_files) == len(t.files):
                    kept.append(t)
                    continue
                dropped = [f for f in t.files if f not in keep_files]
                for f in dropped:
                    for spec in self.manual_specs:
                        if f in spec.get("files", []):
                            spec["files"].remove(f)
                if not keep_files:
                    say(f"  任务「{t.name}」的片段全被剔除，已移除该任务")
                    if t.spec in self.manual_specs:
                        self.manual_specs.remove(t.spec)
                    continue
                t.files = keep_files
                t.infos = [i for i in t.infos if i.path in keep_files]
                t.duration = sum(i.duration for i in t.infos)
                t.size = t.total_size()
                if t.spec is not None:
                    t.spec["files"] = list(keep_files)
                say(f"  任务「{t.name}」剔除 {len(dropped)} 个问题片段，剩 {len(keep_files)} 片")
                kept.append(t)
            self.tasks = kept

        def _drop_bad(self, bad):
            """把有问题的片段从任务里剔除；剔空的任务一并移除（界面线程用）"""
            self._drop_files({os.path.normcase(os.path.abspath(p)) for p, _ in bad})
            self._fill_tree()

        def _fill_tree(self):
            for row in self.tree.get_children():
                self.tree.delete(row)
            self.total_dur = self.done_dur = 0.0
            for i, t in enumerate(self.tasks, 1):
                self.total_dur += t.duration
                self.tree.insert("", "end", iid=str(i), values=(
                    i, t.name, len(t.files), fmt_dur(t.duration), t.status or "待处理"))
            if self.tasks:
                self.var_stat.set(f"共 {len(self.tasks)} 个成品，"
                                  f"{sum(len(t.files) for t in self.tasks)} 个片段，"
                                  f"总时长 {fmt_dur(self.total_dur)}")
            else:
                self.var_stat.set("已没有可合并的任务")

        def check_tasks(self):
            """深度体检：把每个片段完整解码一遍，专门抓"中段数据损坏"的片子"""
            if self.running:
                return
            if self._scanning:
                self._check_after_scan = True
                self.var_stat.set("正在读取片段信息，读完自动开始体检…")
                return
            if not self.tasks:
                messagebox.showinfo(APP_NAME, "先扫描出任务再体检", parent=self)
                return
            if not self.ffmpeg:
                messagebox.showwarning(APP_NAME, "未找到 ffmpeg.exe，请点击[引擎]指定", parent=self)
                return
            idx = self._selected_task_index()
            targets = [self.tasks[idx]] if idx >= 0 else list(self.tasks)
            files = [f for t in targets for f in t.files]
            dur = sum(t.duration for t in targets)
            tip = (f"将对 {len(files)} 个片段做完整解码检查（共 {fmt_dur(dur)} 素材）。\n"
                   "耗时大致等于把这些视频完整播一遍，可能要几分钟。\n\n继续？")
            if not self._skip_confirm and not messagebox.askyesno(APP_NAME, tip, parent=self):
                return
            self.running = True
            self.cancel.clear()          # 必须清掉上一次点过“停止”留下的置位
            self._set_busy(True)         # 体检期间“停止”按钮可用
            self.log(f"开始体检 {len(files)} 个片段（完整解码）…")
            threading.Thread(target=self._check_worker, args=(files,), daemon=True).start()

        def _check_worker(self, files):
            bad = []
            total = len(files)
            done = 0
            stopped = False
            for n, f in enumerate(files, 1):
                if self.cancel.is_set():
                    stopped = True
                    break
                try:
                    ok, msg = check_clip(self.ffmpeg, f, True, self.cancel)
                except Cancelled:
                    stopped = True
                    break
                done += 1
                if not ok:
                    bad.append((f, msg))
                    self.q.put(("log", f"  [{n}/{total}] 有问题：{os.path.basename(f)} —— {msg[:100]}"))
                elif n % 20 == 0 or n == total:
                    self.q.put(("log", f"  体检进度 {n}/{total}…"))
                if self.cancel.is_set():
                    stopped = True
                    break
            self.q.put(("check_done", bad, stopped, done, total))

        def scan(self):
            try:
                self._scan_impl()
            except Exception as e:  # noqa: BLE001
                import traceback
                self.log(f"扫描出错：{e}")
                _write_debug_log(traceback.format_exc())
                messagebox.showerror(APP_NAME, f"扫描出错：{e}", parent=self)

        def _scan_impl(self):
            if self.running or self._scanning:
                self.log("正在处理中，等这一轮跑完再扫描")
                return
            root = self.var_root.get().strip()
            if not self.ffmpeg:
                messagebox.showwarning(APP_NAME, "未找到 ffmpeg.exe，请点击[引擎]指定", parent=self)
                return
            opts = self._ui_options()
            if root and os.path.isdir(root):
                self.tasks = build_tasks(opts)
            elif self.manual_specs:
                self.tasks = []
            else:
                messagebox.showwarning(APP_NAME, "请先选择有效的源目录", parent=self)
                return
            self._append_manual_tasks(opts)
            dedupe_out_paths(self.tasks, opts)
            if opts.skipped:
                self.log(f"已跳过 {opts.skipped} 个本工具成品/临时文件（*_合并.mp4、*_抢救.mp4、*.part.mp4）")
            if opts.ignored_ts:
                self.log(f"已忽略 {opts.ignored_ts} 个不是视频流的 .ts 文件（如 TypeScript 源码）")
            for row in self.tree.get_children():
                self.tree.delete(row)
            self.total_dur = self.done_dur = 0.0
            self._scan_seq += 1
            if not self.tasks:
                self.var_stat.set("选定范围内没有找到视频文件")
                return
            jobs = [f for t in self.tasks for f in t.files]
            self._scanning = True
            self.cancel.clear()
            self._set_busy(True)
            self.var_stat.set(f"正在读取 {len(jobs)} 个片段的时长…")
            self.log(f"扫描到 {len(self.tasks)} 个成品 / {len(jobs)} 个片段，正在读取信息…")
            threading.Thread(target=self._scan_worker, args=(self._scan_seq, jobs),
                             daemon=True).start()

        def _scan_worker(self, seq, jobs):
            """后台并行探测：界面不冻结，可点停止取消"""
            from concurrent.futures import (ThreadPoolExecutor, as_completed,
                                            CancelledError as FutureCancelled)
            infos: dict[str, MediaInfo] = {}
            total = len(jobs)
            done = 0
            last_log = 0.0
            workers = min(8, max(2, (os.cpu_count() or 4)))
            ex = ThreadPoolExecutor(max_workers=workers)
            try:
                futs = {ex.submit(probe, self.ffmpeg, self.ffprobe, p, self.cancel): p
                        for p in jobs}
                for fut in as_completed(futs):
                    p = futs[fut]
                    try:
                        inf = fut.result()
                    except (Cancelled, FutureCancelled):
                        continue
                    except Exception:  # noqa: BLE001
                        inf = MediaInfo(path=p)
                    infos[p] = inf
                    done += 1
                    now = time.monotonic()
                    if done == total or now - last_log >= 0.8:
                        last_log = now
                        self.q.put(("scan_progress", seq, done, total))
                    if self.cancel.is_set():
                        for x in futs:
                            x.cancel()
            finally:
                ex.shutdown(wait=True, cancel_futures=True)
            self.q.put(("scan_done", seq, infos, self.cancel.is_set()))

        def _precheck_worker(self, files):
            bad = []
            try:
                bad = self._check_files(files, deep=False, cancel=self.cancel,
                                        logf=lambda m: self.q.put(("log", m)))
            except Cancelled:
                bad = []
            self.q.put(("precheck_done", bad, self.cancel.is_set(), len(files)))

        def _begin_merge(self, rescue):
            if self._closing:
                return
            self.cancel.clear()
            self.running = True
            self._set_busy(True)
            self.done_dur = 0.0
            self.log("开始合并…")
            threading.Thread(target=self._worker,
                             args=(self._merge_opts or self._ui_options(), rescue),
                             daemon=True).start()

        def start(self):
            if self.running or self._closing:
                return
            if self._scanning:
                self._start_after_scan = True
                self.log("正在读取片段信息，读完自动开始合并…")
                return
            if not self.tasks:
                self.scan()
                return
            if not self.ffmpeg:
                messagebox.showwarning(APP_NAME, "未找到 ffmpeg.exe，请点击[引擎]指定", parent=self)
                return
            if self.var_delete.get() and not self._skip_confirm:
                if not messagebox.askyesno(APP_NAME, "合并成功后会删除原始片段，且不可恢复。确认继续？",
                                            parent=self):
                    return
            self._save_settings()
            self.running = True
            self.cancel.clear()
            self._set_busy(True)
            self._merge_opts = self._ui_options()
            self.pb["value"] = 0
            files = [f for t in self.tasks for f in t.files]
            if files and self.var_precheck.get():
                self.var_stat.set("合并前体检片段…")
                self.log(f"合并前体检 {len(files)} 个片段…")
                threading.Thread(target=self._precheck_worker, args=(files,),
                                 daemon=True).start()
            else:
                self._begin_merge([])

        def _replace_files(self, old, new):
            """把任务里对某片段的引用换成抢救后的副本"""
            for t in self.tasks:
                if old in t.files:
                    t.files = [new if f == old else f for f in t.files]
                    t.infos = [probe(self.ffmpeg, self.ffprobe, f) for f in t.files]
                    t.duration = sum(x.duration for x in t.infos)
                    t.size = t.total_size()
                if t.spec is not None and old in t.spec.get("files", []):
                    t.spec["files"] = [new if f == old else f for f in t.spec["files"]]

        def stop(self):
            if self.running:
                self.cancel.set()
                self.log("已请求停止，等待当前步骤收尾…")
            elif self._scanning:
                self.cancel.set()
                self.var_stat.set("正在取消读取…")

        def _worker(self, opts: Options, rescue=()):
            ok = fail = cancelled = 0
            if rescue:
                self.q.put(("log", f"===== 开始抢救 {len(rescue)} 个问题片段 ====="))
                failed = []
                fixed = 0
                for k, (p, _msg) in enumerate(rescue, 1):
                    if self.cancel.is_set():
                        break
                    name = os.path.basename(p)
                    self.q.put(("log", f"[抢救 {k}/{len(rescue)}] {name}"))
                    info = probe(self.ffmpeg, self.ffprobe, p)
                    self.q.put(("log", "  正在定位损坏时间段（每 20 秒试解一段）…"))
                    try:
                        ranges = scan_damage(self.ffmpeg, p, info.duration, 20.0,
                                             self.cancel,
                                             lambda m: self.q.put(("log", m)))
                    except Exception as e:  # noqa: BLE001
                        ranges = []
                        self.q.put(("log", f"  定位出错（改为整体抢救）：{e}"))
                    if ranges:
                        self.q.put(("log", "  这些时间段会切掉，只保留完好画面"))
                    base = os.path.splitext(p)[0]
                    new = base + "_抢救.mp4"
                    i = 2
                    while os.path.exists(new):
                        new = f"{base}_抢救_{i}.mp4"
                        i += 1
                    try:
                        rescue_clip(self.ffmpeg, p, new, cut_ranges=ranges,
                                    duration=info.duration, cancel=self.cancel,
                                    log=lambda m: self.q.put(("log", m)),
                                    quality=opts.quality)
                        nd = _duration_of(self.ffmpeg, self.ffprobe, new)
                        if nd < 0.5:
                            raise RuntimeError(f"只救出 {fmt_dur(nd)}，没有可用画面")
                        self.q.put(("log", f"  抢救成功：{os.path.basename(new)}  {fmt_dur(nd)}"
                                           f"（原片标称 {fmt_dur(info.duration)}）"))
                        self._replace_files(p, new)
                        fixed += 1
                    except Cancelled:
                        self.q.put(("log", "  抢救已取消"))
                        break
                    except Exception as e:  # noqa: BLE001
                        failed.append(p)
                        self.q.put(("log", f"  抢救失败：{e}"))
                self.q.put(("log", f"抢救结束：{fixed}/{len(rescue)} 个救回"))
                if failed:
                    self.q.put(("log", f"  {len(failed)} 个救不回来，已从任务中剔除"))
                    self._drop_files({os.path.normcase(os.path.abspath(p)) for p in failed},
                                     lambda m: self.q.put(("log", m)))
                self.q.put(("refresh",))
                if not self.tasks:
                    self.q.put(("finish", 0, 0, 0))
                    return
            ref = Counter(os.path.normcase(os.path.abspath(f))
                          for t in self.tasks for f in t.files)

            def release(files, remove: bool):
                """扣减引用计数；只有没人再用这个片段时才真的删掉"""
                kept = 0
                for f in files:
                    key = os.path.normcase(os.path.abspath(f))
                    ref[key] -= 1
                    if ref[key] > 0:
                        kept += 1
                        continue
                    if remove:
                        try:
                            os.remove(f)
                        except OSError:
                            pass
                return kept
            for i, t in enumerate(self.tasks, 1):
                if self.cancel.is_set():
                    cancelled += 1
                    self.q.put(("row", i, t.name, len(t.files), t.duration, "已取消"))
                    continue
                self.q.put(("row", i, t.name, len(t.files), t.duration, "合并中…"))
                self.q.put(("log", f"[{i}/{len(self.tasks)}] {t.name}（{len(t.files)} 片，"
                                    f"{fmt_dur(t.duration)}）"))
                base = self.done_dur
                try:
                    infos = t.infos or [probe(self.ffmpeg, self.ffprobe, f) for f in t.files]
                    if any(x.duration <= 0 for x in infos):
                        self.q.put(("log", "  注意：部分片段读不到时长，进度可能不准"))

                    def cb(p, base=base, dur=t.duration):
                        self.q.put(("pct", base + p / 100.0 * dur))

                    merge_group(self.ffmpeg, infos, t.out_path, opts, cb,
                                self.cancel, lambda m: self.q.put(("log", m)))
                    if not os.path.exists(t.out_path) or os.path.getsize(t.out_path) == 0:
                        raise RuntimeError("未生成有效成品文件")
                    out_dur = _duration_of(self.ffmpeg, self.ffprobe, t.out_path)
                    size = os.path.getsize(t.out_path) if os.path.exists(t.out_path) else 0
                    short = t.duration > 2 and out_dur < t.duration * 0.95
                    note = ""
                    if short:
                        note = f"（成品 {fmt_dur(out_dur)}，短于合计时长，请抽查）"
                    self.done_dur = base + t.duration
                    self.q.put(("row", i, t.name, len(t.files), t.duration,
                                f"完成 {fmt_dur(out_dur)} {fmt_size(size)}{note}"))
                    self.q.put(("log", f"  → {t.out_path}  {fmt_dur(out_dur)} {fmt_size(size)}{note}"))
                    ok += 1
                    if opts.delete_src and short:
                        # 成品明显短于合计时长：不动源片段，先让用户抽查
                        release(t.files, False)
                        self.q.put(("log", "  成品时长偏短，为安全起见本次不删除源片段，请先抽查成品"))
                    elif opts.delete_src:
                        kept = release(t.files, True)
                        self.q.put(("log", "  已删除源片段" +
                                    (f"（{kept} 个还被其它任务占用，已保留）" if kept else "")))
                    else:
                        release(t.files, False)
                except Cancelled:
                    release(t.files, False)
                    cancelled += 1
                    self.q.put(("row", i, t.name, len(t.files), t.duration, "已取消"))
                    self.q.put(("log", "  已取消（未完成的临时文件已清理）"))
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    release(t.files, False)
                    self.done_dur = base + t.duration
                    self.q.put(("row", i, t.name, len(t.files), t.duration, "失败"))
                    self.q.put(("log", f"  失败：{e}"))
                    # 失败后立刻对这几片做完整解码，直接点名是谁的问题（响应停止，日志走队列）
                    self.q.put(("log", "  正在定位问题片段（完整解码这几片，稍等）…"))
                    bad = []
                    if not self.cancel.is_set():
                        try:
                            bad = self._check_files(
                                t.files, deep=True, cancel=self.cancel,
                                logf=lambda m: self.q.put(("log", m)))
                        except Cancelled:
                            bad = []
                        except Exception:  # noqa: BLE001
                            bad = []
                    t.bad_files = bad
                    if self.cancel.is_set():
                        self.q.put(("log", "  已停止定位问题片段"))
                    elif bad:
                        self.q.put(("log", f"  问题片段共 {len(bad)} 个："))
                        for p, m in bad:
                            self.q.put(("log", f"    · {os.path.basename(p)} —— {m[:120]}"))
                        self.q.put(("log", "  可在列表选中该任务点[编辑所选]把这些片段去掉，再重新合并"))
                    else:
                        self.q.put(("log", "  各片段单独都能解码，问题可能出在拼接参数或磁盘空间上"))
                self.q.put(("pct", self.done_dur))
            self.q.put(("finish", ok, fail, cancelled))

        def _poll(self):
            if not self.winfo_exists():
                return
            try:
                while True:
                    item = self.q.get_nowait()
                    kind = item[0]
                    if kind == "log":
                        self.log(item[1])
                    elif kind == "refresh":
                        self._fill_tree()
                    elif kind == "row":
                        _, idx, name, cnt, dur, status = item
                        if 1 <= idx <= len(self.tasks):
                            self.tasks[idx - 1].status = status
                        if self.tree.exists(str(idx)):
                            self.tree.item(str(idx), values=(idx, name, cnt, fmt_dur(dur), status))
                    elif kind == "pct":
                        p = item[1]
                        overall = p / self.total_dur * 100 if self.total_dur else 0
                        self.pb["value"] = max(0, min(100, overall))
                        self.var_stat.set(f"总进度 {overall:5.1f}%（{fmt_dur(p)} / {fmt_dur(self.total_dur)}）")
                    elif kind == "scan_progress":
                        _, seq, done, total = item
                        if seq == self._scan_seq and self._scanning:
                            self.var_stat.set(f"正在读取片段信息 {done}/{total}…")
                    elif kind == "scan_done":
                        _, seq, infos, stopped = item
                        if seq != self._scan_seq:
                            continue
                        self._scanning = False
                        self._set_busy(False)
                        if stopped:
                            self.var_stat.set("已取消读取片段信息")
                            self.log("已取消扫描")
                            self._start_after_scan = False
                            self._check_after_scan = False
                            continue
                        for t in self.tasks:
                            t.infos = [infos.get(f) or MediaInfo(path=f) for f in t.files]
                            t.duration = sum(x.duration for x in t.infos)
                            t.size = t.total_size()
                            t.status = "待处理"
                        self._fill_tree()
                        self.log(f"扫描完成：{len(self.tasks)} 个成品 / "
                                 f"{sum(len(t.files) for t in self.tasks)} 个片段 / {fmt_dur(self.total_dur)}")
                        zero = sum(1 for t in self.tasks for x in t.infos if x.duration <= 0)
                        if zero:
                            self.log(f"注意：{zero} 个片段读不出时长（可能损坏或不是视频），建议先点【体检】")
                        if self._start_after_scan:
                            self._start_after_scan = False
                            self.after(10, self.start)
                        elif self._check_after_scan:
                            self._check_after_scan = False
                            self.after(10, self.check_tasks)
                    elif kind == "precheck_done":
                        bad, stopped, total = item[1], item[2], item[3]
                        if self._closing:
                            self.running = False
                            self._set_busy(False)
                            self.after(10, self._poll_close)
                            continue
                        if stopped:
                            self._finish_idle("已取消（尚未开始合并）")
                            self.log("已取消合并")
                            continue
                        if bad:
                            names = "\n".join(f"· {os.path.basename(p)}：{m[:70]}" for p, m in bad[:8])
                            more = f"\n…… 另有 {len(bad) - 8} 个" if len(bad) > 8 else ""
                            self.log(f"体检发现 {len(bad)} 个问题片段：")
                            for p, m in bad:
                                self.log(f"  · {p} —— {m[:120]}")
                            tips = (f"发现 {len(bad)} 个片段有问题（直接合进去大概率整组失败）：\n\n"
                                    f"{names}{more}\n\n"
                                    "【是】先抢救这些片段：容错重编码，能解出的画面都保留，"
                                    "损坏处可能花屏，也可能只救得出一部分，然后照常合并\n"
                                    "【否】跳过这些片段，只用正常的片段合并\n"
                                    "【取消】先不合并，回到列表")
                            ans = True if self._skip_confirm else messagebox.askyesnocancel(
                                APP_NAME, tips, parent=self)
                            if ans is None:
                                self._finish_idle(f"已取消：{len(bad)} 个问题片段待处理")
                                self.log("已取消合并")
                                continue
                            if ans:
                                self._begin_merge(bad)
                            else:
                                self._drop_bad(bad)
                                if not self.tasks:
                                    self._finish_idle("剔除后没有可合并的片段")
                                    messagebox.showinfo(APP_NAME, "剔除后没有可合并的片段了",
                                                        parent=self)
                                    continue
                                self._begin_merge([])
                        else:
                            self.log(f"体检通过：{total} 个片段都能正常读取")
                            self._begin_merge([])
                    elif kind == "check_done":
                        bad, stopped = item[1], item[2]
                        done = item[3] if len(item) > 3 else None
                        total = item[4] if len(item) > 4 else None
                        self.running = False
                        self._set_busy(False)
                        if self._closing:
                            self.after(10, self._poll_close)
                            continue
                        if stopped:
                            self.var_stat.set(f"体检已停止：已查 {done}/{total}，发现 {len(bad)} 个问题")
                            self.log(f"体检已停止（已查 {done}/{total} 个），已发现 {len(bad)} 个问题片段")
                            for p, m in bad:
                                self.log(f"  · {os.path.basename(p)} —— {m[:120]}")
                            continue
                        self.var_stat.set(f"体检结束：{len(bad)} 个片段有问题"
                                          if bad else "体检结束：全部正常")
                        self.log(f"体检结束：{'全部正常' if not bad else f'{len(bad)} 个片段有问题'}")
                        if self.auto:
                            print(f"AUTO_CHECK bad={len(bad)}", flush=True)
                            self.after(500, self.destroy)
                        elif not bad:
                            messagebox.showinfo(APP_NAME, "体检完成：所有片段都能正常解码", parent=self)
                        else:
                            names = "\n".join(f"· {os.path.basename(p)}：{m[:70]}"
                                              for p, m in bad[:10])
                            more = f"\n…… 另有 {len(bad) - 10} 个" if len(bad) > 10 else ""
                            if messagebox.askyesno(
                                    APP_NAME,
                                    f"{len(bad)} 个片段有问题（详见日志）：\n\n{names}{more}\n\n"
                                    "是否把这些片段从任务里剔除？", parent=self):
                                self._drop_bad(bad)
                    elif kind == "finish":
                        ok, fail = item[1], item[2]
                        cancelled = item[3] if len(item) > 3 else 0
                        self.running = False
                        self._set_busy(False)
                        if fail == 0 and cancelled == 0 and ok > 0:
                            self.pb["value"] = 100
                        if self._closing:
                            self.destroy()
                            return
                        parts = [f"成功 {ok}", f"失败 {fail}"]
                        if cancelled:
                            parts.append(f"取消 {cancelled}")
                        summary = "，".join(parts)
                        if ok == 0 and fail == 0 and cancelled == 0:
                            self.var_stat.set("结束：没有可合并的内容")
                            self.log("全部结束：没有可合并的内容")
                        else:
                            self.var_stat.set(f"结束：{summary}")
                            self.log(f"全部结束：{summary}")
                        if self.auto:
                            print(f"AUTO_RESULT ok={ok} fail={fail}", flush=True)
                            self.after(500, self.destroy)
                        else:
                            messagebox.showinfo(APP_NAME, f"合并结束\n{summary}", parent=self)
            except queue.Empty:
                pass
            try:
                self.after(120, self._poll)
            except Exception:  # noqa: BLE001  窗口已关
                pass

        def open_out(self):
            target = ""
            if self.tasks:
                target = os.path.dirname(self.tasks[0].out_path)
            if self.var_outmode.get() and self.ent_out.get().strip():
                target = self.ent_out.get().strip()
            if target and os.path.isdir(target):
                os.startfile(target)  # noqa: S606
            else:
                messagebox.showinfo(APP_NAME, "还没有输出目录", parent=self)

        def _open_task_output(self, _event=None):
            idx = self._selected_task_index()
            if idx < 0:
                return
            p = self.tasks[idx].out_path
            if os.path.exists(p):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
            else:
                d = os.path.dirname(p)
                if os.path.isdir(d):
                    os.startfile(d)  # noqa: S606
                else:
                    messagebox.showinfo(APP_NAME, "成品和所在文件夹都还不存在", parent=self)

        def _open_task_folder(self):
            idx = self._selected_task_index()
            if idx < 0:
                return
            d = os.path.dirname(self.tasks[idx].out_path)
            if os.path.isdir(d):
                os.startfile(d)  # noqa: S606
            else:
                messagebox.showinfo(APP_NAME, "输出文件夹还不存在", parent=self)

        def _copy_task_path(self):
            idx = self._selected_task_index()
            if idx < 0:
                return
            try:
                self.clipboard_clear()
                self.clipboard_append(self.tasks[idx].out_path)
                self.log(f"已复制成品路径：{self.tasks[idx].out_path}")
            except Exception:  # noqa: BLE001
                pass

        # -------- 手动挑选片段 / 编辑任务
        def _on_tree_dbl(self, event):
            row = self.tree.identify_row(event.y)
            if not row:
                return
            self.tree.selection_set(row)
            # 双击“状态”列：成品已生成就直接打开；其它列进编辑
            if self.tree.identify_column(event.x) == "#5":
                idx = self._selected_task_index()
                if 0 <= idx < len(self.tasks):
                    p = self.tasks[idx].out_path
                    if os.path.exists(p):
                        try:
                            os.startfile(p)  # noqa: S606
                        except OSError:
                            pass
                        return
            self.edit_selected()

        def _selected_task_index(self):
            sel = self.tree.selection()
            if not sel:
                return -1
            try:
                idx = int(sel[0]) - 1
            except ValueError:
                return -1
            return idx if 0 <= idx < len(self.tasks) else -1

        def _rename_out_path(self, task, name):
            base = os.path.dirname(task.out_path) or task.src_dir
            stem = _safe_name(name) + self._ui_options().suffix
            p = os.path.join(base, stem + ".mp4")
            if not self._ui_options().overwrite:
                i = 2
                while os.path.exists(p):
                    p = os.path.join(base, f"{stem}_{i}.mp4")
                    i += 1
            task.out_path = p

        def add_clips(self):
            if self.running:
                return
            start = self.var_root.get().strip() or self.last_dir or os.path.expanduser("~")
            self.log("打开片段挑选窗口…")
            dlg = ClipPicker(self, start, self.ffmpeg, self.ffprobe)
            self.wait_window(dlg)
            if not dlg.result:
                self.log("未挑选片段")
                return
            files, name = dlg.result
            self.manual_specs.append({"name": name, "files": files})
            self.log(f"新增手动任务：{name}（{len(files)} 片）")
            self.scan()

        def edit_selected(self):
            if self.running or self._scanning:
                self.log("正在处理中，等这一轮结束再编辑任务")
                return
            idx = self._selected_task_index()
            if idx < 0:
                messagebox.showinfo(APP_NAME, "请先在列表里点选一个成品", parent=self)
                return
            task = self.tasks[idx]
            dlg = TaskEdit(self, task)
            self.wait_window(dlg)
            if not dlg.result:
                return
            self._apply_edit(task, dlg.result[0], dlg.result[1])

        def _apply_edit(self, task, name, files):
            """把编辑结果落到任务上：infos 必须按新顺序重排（只按路径过滤会保留旧顺序）。"""
            old_name = task.name
            task.name = name
            task.files = list(files)
            task.infos = reorder_infos(
                task.infos, task.files,
                probe_fn=lambda f: probe(self.ffmpeg, self.ffprobe, f))
            task.duration = sum(i.duration for i in task.infos)
            task.status = "待处理"
            if task.spec is not None:
                task.spec["name"] = name
                task.spec["files"] = list(files)
            if name != old_name:
                self._rename_out_path(task, name)
            dedupe_out_paths(self.tasks, self._ui_options())
            self._fill_tree()
            self.log(f"已更新任务：{name}（{len(files)} 片）")
            if task.spec is None:
                self.log("  提示：这项是自动分组出来的，重新【扫描预览】会恢复成整个文件夹；"
                         "想长期只保留选中片段，请用【选片段…】建一个手动任务")

        def remove_selected(self):
            if self.running or self._scanning:
                self.log("正在处理中，等这一轮结束再移除任务")
                return
            idx = self._selected_task_index()
            if idx < 0:
                return
            task = self.tasks[idx]
            self.tasks.pop(idx)
            if task.spec is not None and task.spec in self.manual_specs:
                self.manual_specs.remove(task.spec)
            # 统一重建列表：逐行删除再重编号会留下错位/重复行
            self._fill_tree()
            self.log(f"已移除任务：{task.name}")

        def open_selected(self):
            self._open_task_output(None)

        def _append_manual_tasks(self, opts: Options):
            if not self.manual_specs:
                return
            alive = []
            for spec in self.manual_specs:
                files = [f for f in spec["files"] if os.path.isfile(f)]
                spec["files"] = files
                if not files:
                    continue
                alive.append(spec)
                src_dir = os.path.dirname(files[0])
                t = Task(name=spec["name"], files=files, out_path="",
                         src_dir=src_dir, spec=spec)
                t.out_path = build_out_path(spec["name"], src_dir, opts)
                self.tasks.append(t)
            self.manual_specs = alive

    app = App()
    app.mainloop()


# ------------------------------------------------------------------ 入口

def main():
    argv = sys.argv[1:]
    if "--cli" in argv:
        argv = [a for a in argv if a != "--cli"]
        sys.exit(run_cli(argv))
    if argv:
        first = argv[0].strip('"')
        if os.path.isdir(first):  # 支持把文件夹拖到 exe/脚本 上直接打开
            run_gui(first, os.environ.get("VMERGE_AUTOSTART") == "1")
            return
        if os.path.isfile(first):  # 拖上来的是单个视频：打开它所在目录
            run_gui(os.path.dirname(first), os.environ.get("VMERGE_AUTOSTART") == "1")
            return
        sys.exit(run_cli(argv))
    run_gui()


if __name__ == "__main__":
    main()







