# -*- coding: utf-8 -*-
"""
多线程视频缓存 · 通用版 v4.0
用法：双击桌面「多线程视频缓存」快捷方式，粘贴任意一种地址：
  1) 视频直链       mp4 / mkv / ts 等（或 Kazumi 日志里 "Playing: https://..." 那行）
  2) m3u8 直链      自动展开分片、并发下载、按顺序拼成 .ts，再无损转 MP4
  3) maccms 播放页   如 bdddy.com/p/xxx.html，自动读 player_aaaa 里的 url
  4) 云解析播放页    如 7sefun/lmm22（DOU3_ 加密），走 yunbox 解析链
  5) 其他站点        B站/YouTube 等，交给 yt-dlp 提取直链
解析不出来时不会退出，会在同一窗口提示粘贴直链。
下载完成后不关窗口，直接贴下一个地址就能继续缓存。

v4.0 更新（2026-12-20）：
  - m3u8 真正断点续传：按任务分目录保存分片，重跑只补缺失分片，不再清空重下；
  - 多轮自动重试 + 严格分片校验；没下完绝不生成半成品 .ts/.mp4；
  - 连续缓存：下完一个后留在窗口继续贴下一个，不用关掉重开；
  - 体验打磨：彩色状态、实时进度条 / 速度 / 剩余时间、清晰的完成与未完成提示；
  - 兼容旧版遗留的扁平 _hls_tmp，可自动接管继续下载。

v4.1 优化（2026-12-20）：
  - 同名完整文件防误覆盖：先问「回车跳过 / y 重新下载」，重下前旧文件先备份，
    失败自动还原；已拼好的 .ts 跳过下载直接转封装；
  - B站等音视频分离流（DASH）：改由 yt-dlp 下载合并，不再只取到一条流；
    yt-dlp 优先尝试读取 Chrome 登录 Cookie，失败自动退回无 Cookie；
  - 试看片段识别：实际时长明显短于原片时提醒（B站未登录/非大会员）；
  - 文件名自动清洗 Windows 非法字符；直链预检带上 Referer；
  - 启动时提示 _hls_tmp 里遗留的未完成任务，方便接着续传。
"""
import os
import re
import sys
import json
import time
import shutil
import base64
import hashlib
import datetime
import subprocess
import tempfile
import urllib.parse
import urllib.request
import urllib.error
import gzip
import http.cookiejar

VERSION = "v4.1"
ARIA2 = r"C:\软件安装包\Aria下载器\aria2c.exe"
CHROME = r"C:\Users\Administrator\AppData\Local\Google\Chrome\Bin\chromex.exe"
YTDLP = r"D:\Tools\yt-dlp.exe"
FFMPEG = r"D:\Tools\ffmpeg\bin\ffmpeg.exe"
FFPROBE = r"D:\Tools\ffmpeg\bin\ffprobe.exe"
JS_DIR = r"D:\Tools\js"
OUT_DIR = r"D:\视频缓存"
WORK_ROOT = os.path.join(OUT_DIR, "_hls_tmp")
CONNECTIONS = 16
DRY_RUN = "--dry-run" in sys.argv

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36")
_COOKIEJAR = http.cookiejar.CookieJar()
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_COOKIEJAR))


# ---------------- 终端显示 ----------------
def _enable_vt():
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ok = False
        for std in (-11, -12):
            handle = kernel32.GetStdHandle(std)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                    ok = True
        return ok
    except Exception:
        return False


VT = _enable_vt() and sys.stdout.isatty()


def paint(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if VT else text


def tag(text, code):
    return paint("[" + text + "]", code)


def say(text):
    print(text, flush=True)


def human_size(n):
    n = float(n or 0)
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024 ** 3)
    if n >= 1024 ** 2:
        return "%.1f MB" % (n / 1024 ** 2)
    if n >= 1024:
        return "%.0f KB" % (n / 1024)
    return "%d B" % n


def human_speed(bps):
    return human_size(bps) + "/s"


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *("COM%d" % i for i in range(1, 10)),
                 *("LPT%d" % i for i in range(1, 10))}


def clean_filename(name):
    """清洗成合法的 Windows 文件名（非法字符换成下划线，去掉末尾点/空格）。"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "").strip().rstrip(". ")
    if not name:
        return ""
    stem, ext = os.path.splitext(name)
    stem = stem.strip().rstrip(". ")
    if not stem:
        return ""
    if stem.upper() in _WIN_RESERVED:
        stem = "_" + stem
    if len(stem) > 80:
        stem = stem[:80].rstrip(". ")
    return stem + ext


def existing_complete(path):
    """判断已存在的文件是否为完整视频（只读检查，不动文件）。"""
    try:
        if not os.path.isfile(path):
            return False
        size = os.path.getsize(path)
        if size < 1024 * 1024:
            return False
        with open(path, "rb") as handle:
            head = handle.read(64)
    except OSError:
        return False
    return (b"ftyp" in head or head[:1] == b"\x47" or head[:4] == b"\x1a\x45\xdf\xa3"
            or head[:3] == b"FLV"
            or (head[:4] == b"RIFF" and head[8:12] == b"AVI "))


def human_time(sec):
    try:
        if sec is None or sec != sec or sec < 0 or sec > 360000:
            return "--:--"
        sec = int(sec)
    except Exception:
        return "--:--"
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    return "%02d:%02d" % (sec // 60, sec % 60)


def _bar(done, total, width=24):
    total = max(1, total or 1)
    ratio = max(0.0, min(1.0, float(done) / total))
    filled = int(round(ratio * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def seg_progress_line(done, total, bytes_done, speed):
    pct = (done / total * 100.0) if total else 0.0
    line = "  %s %d/%d %5.1f%%" % (_bar(done, total), done, total, pct)
    if speed and speed > 0:
        line += "  %s" % human_speed(speed)
        if done > 0:
            avg = bytes_done / done
            line += "  ETA %s" % human_time((total - done) * avg / speed)
    return line


def byte_progress_line(done, total, speed):
    if total and total > 0:
        pct = min(100.0, done / float(total) * 100.0)
        line = "  %s %s / %s %5.1f%%" % (
            _bar(done, total), human_size(done), human_size(total), pct,
        )
        if speed and speed > 0:
            line += "  %s  ETA %s" % (
                human_speed(speed), human_time(max(0, total - done) / speed),
            )
        return line
    line = "  已下载 %s" % human_size(done)
    if speed and speed > 0:
        line += "  %s" % human_speed(speed)
    return line


class Bar:
    """单行刷新的进度条；非交互环境（管道/日志）自动静默。"""

    def __init__(self):
        self.last_len = 0
        self.tty = sys.stdout.isatty()
        self.last_at = 0.0

    def line(self, text, force=False):
        if not self.tty:
            return
        now = time.time()
        if not force and now - self.last_at < 0.25:
            return
        self.last_at = now
        pad = max(0, self.last_len - len(text))
        sys.stdout.write("\r" + text + " " * pad)
        sys.stdout.flush()
        self.last_len = len(text)

    def finish(self):
        if self.tty and self.last_len:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.last_len = 0


def run_logged(cmd, log_path, on_tick=None, tick=0.3):
    """运行外部命令，输出写入日志，避免 aria2 刷屏。"""
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        try:
            while proc.poll() is None:
                if on_tick:
                    try:
                        on_tick()
                    except Exception:
                        pass
                time.sleep(tick)
        except KeyboardInterrupt:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise
        if on_tick:
            try:
                on_tick()
            except Exception:
                pass
        return proc.returncode


def log_tail(path, lines=3, limit=220):
    try:
        raw = open(path, "rb").read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", "ignore")
        rows = [x.strip() for x in text.splitlines() if x.strip()]
        return " | ".join(rows[-lines:])[:limit]
    except Exception:
        return ""


# ---------------- 输入与地址处理 ----------------
def read_clipboard():
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=6,
        )
        return proc.stdout or ""
    except Exception:
        return ""


def pick_url(text):
    text = text or ""
    # Kazumi 日志里可能有多条 Playing，取最后一条
    playing = re.findall(r'Playing:\s*(https?://[^\s<>"\'（）)\]}]+)', text)
    if playing:
        return playing[-1].rstrip(".,;:，。；)]}")
    match = re.search(r'https?://[^\s<>"\'（）)\]}]+', text)
    if not match:
        return None
    return match.group(0).rstrip(".,;:，。；)]}")


def fetch_bytes(url, ref=None, timeout=20):
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if ref:
        headers["Referer"] = ref
    resp = _OPENER.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    raw = resp.read()
    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    return raw, resp.geturl(), resp.headers


def fetch_text(url, ref=None):
    raw, final, _ = fetch_bytes(url, ref=ref)
    try:
        return raw.decode("utf-8"), final
    except UnicodeDecodeError:
        return raw.decode("gb18030", "ignore"), final


def parse_player(html):
    block = re.search(r"var player_aaaa=(\{.*?\})</script>", html, re.S)
    if not block:
        return None
    try:
        return json.loads(block.group(1))
    except Exception:
        return None


def chrome_getc(token):
    """在浏览器环境里执行混淆脚本，得到 yunbox 解析接口需要的 token。"""
    if not os.path.isfile(CHROME) or not os.path.isdir(JS_DIR):
        return None
    html = (
        '<!doctype html><meta charset="utf-8"><body><div id="o">x</div>'
        '<script src="a.js"></script><script src="b.js"></script>'
        "<script>try{o.textContent='GETC='+getc(" + json.dumps(token) +
        ")}catch(e){o.textContent='ERR='+e}</script></body>"
    )
    page = os.path.join(JS_DIR, "_getc_tmp.html")
    with open(page, "w", encoding="utf-8") as handle:
        handle.write(html)
    profile = os.path.join(JS_DIR, "_chrome_tmp")
    command = [
        CHROME, "--headless", "--disable-gpu", "--no-sandbox", "--no-first-run",
        "--user-data-dir=" + profile, "--virtual-time-budget=8000",
        "--dump-dom", "file:///" + page.replace("\\", "/"),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        match = re.search(r"GETC=([0-9a-f]+)", result.stdout)
        return match.group(1) if match else None
    except Exception:
        return None


# ---------------- 解析：DOU3 加密 -> yunbox ----------------
def resolve_dou3(enc, real_page):
    """DOU3_ 加密 ID -> yunbox/ecvod.php -> 视频直链。"""
    try:
        iframe = (
            "https://yun.92cj.com/404.php?host=4khls&vid="
            + urllib.parse.quote(enc, safe="=&+")
            + "&referer=" + urllib.parse.quote(real_page, safe="")
        )
        html3, final_url = fetch_text(iframe, ref=real_page)
        vid_m = re.search(r'var vid = "([^"]+)"', html3)
        t_m = re.search(r'var t = "([^"]+)"', html3)
        token_m = re.search(r'var token = "([^"]+)"', html3)
        if not (vid_m and t_m and token_m):
            return None, "云解析页没给出 vid/token"
        gotc = chrome_getc(token_m.group(1))
        if not gotc:
            return None, "token 解密失败"
        payload = urllib.parse.urlencode({
            "vid": vid_m.group(1), "t": t_m.group(1),
            "token": gotc, "act": "0", "play": "1",
        }).encode()
        post_base = final_url.rsplit("/", 1)[0] + "/"
        post_url = urllib.parse.urljoin(post_base, "ecvod.php")
        req = urllib.request.Request(
            post_url, data=payload,
            headers={
                "User-Agent": UA, "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": final_url,
            },
        )
        try:
            resp = _OPENER.open(req, timeout=20)
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            body = raw.decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")
        try:
            info = json.loads(body)
            if info.get("code") == 200 and info.get("url"):
                return info["url"], "云解析成功（%s）" % info.get("ext", "mp4")
        except Exception:
            pass
        if "失效" in body:
            return None, "云解析线路已失效"
        return None, "云解析接口没返回地址"
    except Exception as exc:
        return None, "云解析失败：%s" % str(exc)[:70]


# ---------------- 解析：maccms 播放页 ----------------
def resolve_maccms_page(url):
    """读 player_aaaa；返回 (直链或 None, 说明, 是否云解析)。"""
    try:
        html, _ = fetch_text(url)
    except Exception as exc:
        return None, "页面打不开：%s" % str(exc)[:60], False
    data = parse_player(html)
    if not data or not data.get("url"):
        return None, "页面里没有 player_aaaa/url", False
    enc = data["url"]
    # 有时 url 是 base64 包了一层真实播放页（7sefun 那种）
    if not enc.lower().startswith(("http://", "https://")) and "/" not in enc[:20]:
        try:
            enc = urllib.parse.unquote(base64.b64decode(enc + "===").decode())
        except Exception:
            pass
    low = enc.lower()
    if low.startswith(("http://", "https://")):
        # 真实播放页 -> 再取一层 player_aaaa
        if ".html" in low or "/play/" in low or "/vodplay/" in low:
            return resolve_maccms_page(enc)
        if "m3u8" in low or low.endswith((".mp4", ".mkv", ".ts", ".flv")):
            return enc, "页面给出直链", False
        return enc, "页面给出地址", False
    if enc.startswith("DOU3_"):
        say("    识别 DOU3 加密，走云解析链……")
        direct, info = resolve_dou3(enc, url)
        return direct, info, True
    return None, "未识别的 url 字段：%s" % enc[:60], False


# ---------------- 解析：yt-dlp 兜底 ----------------
def _parse_ytdlp_print(stdout):
    urls, dur = [], None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(("http://", "https://")):
            urls.append(line)
        elif dur is None:
            try:
                dur = float(line)
            except ValueError:
                pass
    return urls, dur


def resolve_ytdlp(url):
    """用 yt-dlp 解析；返回 (直链或 None, 说明, meta)。
    meta: {"duration": 秒或 None, "multi": 是否音视频分离流（需 yt-dlp 合并下载）}。"""
    if not os.path.isfile(YTDLP):
        return None, "yt-dlp 未安装", {}
    base = ["--print", "%(duration)s", "--print", "urls"]
    last_err = "yt-dlp 未取到地址"
    for with_cookie in (True, False):
        args = [YTDLP, "--no-warnings", "--no-check-certificates"] + base
        if with_cookie:
            args += ["--cookies-from-browser", "chrome"]
        try:
            proc = subprocess.run(
                args + [url], capture_output=True, text=True,
                encoding="utf-8", errors="ignore", timeout=90,
            )
        except Exception as exc:
            last_err = "yt-dlp 失败：%s" % str(exc)[:60]
            continue
        urls, dur = _parse_ytdlp_print(proc.stdout or "")
        if urls:
            multi = len(urls) > 1
            meta = {"duration": dur, "multi": multi}
            extra = "音视频分离流，改由 yt-dlp 合并下载" if multi else "单流直链"
            if dur:
                extra += "，原片 %s" % human_time(dur)
            return urls[0], "yt-dlp 解析成功（%s）" % extra, meta
        errs = [x for x in (proc.stderr or "").strip().splitlines() if x.strip()]
        if errs:
            last_err = "yt-dlp: " + errs[-1][:90]
    return None, last_err, {}


def _last_log_line(path, needle):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 1500))
            raw = handle.read()
    except OSError:
        return ""
    for part in reversed(re.split(rb"[\r\n]+", raw)):
        text = re.sub(r"\s+", " ", part.decode("utf-8", "ignore")).strip()
        if needle in text:
            return text
    return ""


# ---------------- 下载校验 ----------------
def validate_file(path):
    size = os.path.getsize(path)
    if size < 1024 * 1024:
        return False, "只有 %.2f MB，明显不是完整视频" % (size / 1024 / 1024)
    with open(path, "rb") as handle:
        head = handle.read(4096)
    if (b"ftyp" in head[:64] or head.lstrip().startswith(b"#EXTM3U")
            or head[:1] == b"\x47" or head[:4] == b"\x1a\x45\xdf\xa3"
            or head[:3] == b"FLV" or (head[:4] == b"RIFF" and head[8:12] == b"AVI ")):
        return True, ""
    return False, "文件内容不像视频（可能是网页），已删除"


def preflight(url, ref=None):
    """直链预检；返回 (是否通过, 说明, 总字节数, 是否其实为 HLS 播放列表)。"""
    try:
        headers = {"Range": "bytes=0-2047", "User-Agent": UA}
        if ref:
            headers["Referer"] = ref
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            head = resp.read(2048)
            ctype = resp.headers.get("Content-Type", "")
            code = resp.status
            total = 0
            cr = resp.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            elif code == 200:
                cl = resp.headers.get("Content-Length", "")
                if cl.isdigit():
                    total = int(cl)
        low = head[:300].lstrip().lower()
        if low.startswith((b"<!doctype", b"<html", b"<head", b"<?xml")):
            return False, "返回的是网页 HTML（不是视频直链）", 0, False
        if "text/html" in ctype.lower():
            return False, "返回类型是 text/html（不是视频）", 0, False
        if low.startswith(b"#extm3u"):
            return True, "HLS 播放列表（m3u8）", 0, True
        if b"ftyp" in head[:64] or head[:1] == b"\x47":
            return True, "视频文件，HTTP %s" % code, total, False
        return True, "未识别类型（%s），继续尝试" % (ctype or "HTTP %s" % code), total, False
    except Exception as exc:
        return True, "预检跳过（%s）" % str(exc)[:60], 0, False


# ---------------- 下载：普通直链 ----------------
def download_direct(url, name, ref=None, total=0):
    os.makedirs(OUT_DIR, exist_ok=True)
    target = os.path.join(OUT_DIR, name)
    cmd = [
        ARIA2, "-x", str(CONNECTIONS), "-s", str(CONNECTIONS), "-k", "10M",
        "--file-allocation=none", "--continue=true",
        "--console-log-level=warn", "--summary-interval=0",
        "--max-tries=3", "--retry-wait=2",
        "--user-agent=" + UA,
    ]
    if ref:
        cmd.append("--referer=" + ref)
    cmd += ["-d", OUT_DIR, "-o", name, url]

    if DRY_RUN:
        say("[测试模式] 下载命令：")
        say(" ".join('"%s"' % c if " " in c else c for c in cmd))
        return target, True

    say("  开始下载（%d 线程）→ %s" % (CONNECTIONS, target))
    log_path = os.path.join(tempfile.gettempdir(), "video_cache_aria2.log")
    bar = Bar()
    try:
        initial = os.path.getsize(target) if os.path.isfile(target) else 0
    except OSError:
        initial = 0
    start = time.time()

    def tick():
        try:
            done = os.path.getsize(target)
        except OSError:
            done = 0
        elapsed = max(0.2, time.time() - start)
        speed = max(0.0, (done - initial) / elapsed)
        bar.line(byte_progress_line(done, total, speed))

    code = run_logged(cmd, log_path, tick)
    tick()
    bar.finish()

    if code == 0 and os.path.isfile(target):
        good, why = validate_file(target)
        if good:
            return target, True
        say("  " + tag("校验失败", "31") + " " + why)
        for p in (target, target + ".aria2"):
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        return target, False

    say("  " + tag("下载中断", "33") + " aria2 退出码 %s。" % code)
    tail = log_tail(log_path, 2)
    if tail:
        say("  aria2：%s" % tail)
    say("  断点已保留，再次运行并输入同一个文件名可续传。")
    return target, False


def probe_duration(path):
    """用 ffprobe 读实际时长（秒）；拿不到返回 None。"""
    if not os.path.isfile(FFPROBE):
        return None
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float((proc.stdout or "").strip().splitlines()[0])
    except Exception:
        return None


def download_ytdlp(url, name):
    """交给 yt-dlp 下载并合并音视频（B站等 DASH 分离流必需）；优先试浏览器 Cookie。"""
    os.makedirs(OUT_DIR, exist_ok=True)
    stem = os.path.splitext(name)[0]
    target = os.path.join(OUT_DIR, name)
    template = os.path.join(OUT_DIR, stem.replace("%", "%%") + ".%(ext)s")
    base = [
        "--newline", "--no-playlist",
        "-f", "bv*+ba/b", "--merge-output-format", "mp4",
        "--ffmpeg-location", os.path.dirname(FFMPEG),
        "-o", template,
    ]
    if DRY_RUN:
        say("[测试模式] yt-dlp 合并下载 → %s" % target)
        return target, True

    log_path = os.path.join(tempfile.gettempdir(), "video_cache_ytdlp.log")
    start = time.time()
    code = None
    for with_cookie in (True, False):
        cmd = [YTDLP, "--no-warnings", "--no-check-certificates"]
        if with_cookie:
            cmd += ["--cookies-from-browser", "chrome"]
        cmd += base + [url]
        bar = Bar()

        def tick():
            line = _last_log_line(log_path, "[download]")
            if line:
                bar.line("  " + line[:110])

        try:
            code = run_logged(cmd, log_path, tick)
        except KeyboardInterrupt:
            bar.finish()
            raise
        tick()
        bar.finish()
        if code == 0:
            break
        if with_cookie:
            say("  " + tag("重试", "33") + " yt-dlp（带 Cookie）退出码 %s，去掉 Cookie 再试……" % code)
            time.sleep(1.0)

    if code != 0:
        tail = log_tail(log_path, 2, 200)
        if tail:
            say("  yt-dlp：%s" % tail)
        say("  已下载的 .part 会保留，重新运行同一地址可续传。")
        return target, False

    produced = None
    if os.path.isfile(target) and os.path.getsize(target) > 0:
        produced = target
    else:
        exts = (".mp4", ".mkv", ".webm", ".mov", ".ts", ".flv")
        newest = 0.0
        try:
            for fn in os.listdir(OUT_DIR):
                low = fn.lower()
                if not fn.startswith(stem + ".") or low.endswith((".part", ".ytdl", ".bak")):
                    continue
                if not low.endswith(exts):
                    continue
                full = os.path.join(OUT_DIR, fn)
                mt = os.path.getmtime(full)
                if mt > newest:
                    newest, produced = mt, full
        except OSError:
            produced = None
    if not produced or not os.path.isfile(produced):
        say("  " + tag("未完成", "31") + " yt-dlp 没有产出可用文件。")
        return target, False
    good, why = validate_file(produced)
    if not good:
        say("  " + tag("校验失败", "31") + " " + why)
        try:
            os.remove(produced)
        except OSError:
            pass
        return produced, False
    say("  " + tag("合并完成", "32") + " yt-dlp → %s（%.1f 秒）" % (
        os.path.basename(produced), time.time() - start))
    return produced, True


# ---------------- 下载：m3u8 分片（支持断点续传） ----------------
def expand_m3u8(url, seen=None):
    """展开 m3u8（可能多层 master）-> 分片 URL 列表。"""
    if seen is None:
        seen = set()
    if url in seen:
        return None, "m3u8 循环引用"
    seen.add(url)
    raw, final, _ = fetch_bytes(url)
    if raw.lstrip()[:7] != b"#EXTM3U":
        return None, "返回内容不是 m3u8（可能是普通视频直链）"
    text = raw.decode("utf-8", "ignore")
    if "EXT-X-KEY" in text and "AES-128" in text.upper():
        return None, "该 m3u8 使用了 AES-128 加密，当前工具暂不支持"
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    streams = [x for x in lines if x and not x.startswith("#")]
    if not streams:
        return None, "m3u8 里没有分片"
    # master playlist：选带宽最高的子列表
    if any(x.startswith("#EXT-X-STREAM-INF") for x in lines):
        best = None
        best_bw = -1
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                bw = int(m.group(1)) if m else 0
                nxt = ""
                for j in range(i + 1, len(lines)):
                    if not lines[j].startswith("#"):
                        nxt = lines[j]
                        break
                if nxt and bw >= best_bw:
                    best_bw = bw
                    best = urllib.parse.urljoin(final, nxt)
        if not best:
            return None, "master 里没找到子播放列表"
        say("  主播放列表 → 选最高码率：%s" % best.rsplit("/", 1)[-1])
        return expand_m3u8(best, seen)
    segs = [urllib.parse.urljoin(final, x) for x in streams if not x.startswith("#")]
    return segs, ""


def seg_ok(path):
    """完整 TS 分片：未被 aria2 锁定、整 188 字节对齐、0x47 同步字节。"""
    try:
        if not os.path.isfile(path):
            return False
        if os.path.isfile(path + ".aria2"):
            return False
        size = os.path.getsize(path)
        if size < 188 or size % 188 != 0:
            return False
        with open(path, "rb") as handle:
            return handle.read(1) == b"\x47"
    except OSError:
        return False


def _seg_signature(segs):
    return hashlib.sha1("\n".join(segs).encode("utf-8")).hexdigest()


def _read_list_urls(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return [line.strip() for line in handle
                    if line.strip().startswith(("http://", "https://"))]
    except OSError:
        return []


def _safe_task_name(name):
    stem = os.path.splitext(os.path.basename(name))[0]
    stem = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip(" .")
    return stem or "video"


def prepare_work_dir(target_name, segs, m3u8_url):
    """每个任务独立分片目录；可接管 v3.1 遗留的扁平 _hls_tmp。"""
    os.makedirs(WORK_ROOT, exist_ok=True)
    work = os.path.join(WORK_ROOT, _safe_task_name(target_name))
    sig = _seg_signature(segs)
    meta_path = os.path.join(work, "meta.json")
    if os.path.isdir(work):
        meta = None
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                meta = json.load(handle)
        except Exception:
            pass
        if meta and meta.get("sig") != sig:
            say("  " + tag("提示", "33") + " 同名断点属于另一个视频，清空重下。")
            shutil.rmtree(work, ignore_errors=True)
        elif not meta and os.listdir(work):
            shutil.rmtree(work, ignore_errors=True)

    if not os.path.isdir(work):
        legacy_list = os.path.join(WORK_ROOT, "list.txt")
        if os.path.isfile(legacy_list) and _read_list_urls(legacy_list) == segs:
            os.makedirs(work, exist_ok=True)
            moved_ts = 0
            for entry in list(os.scandir(WORK_ROOT)):
                if entry.is_file() and entry.name.endswith(".ts"):
                    shutil.move(entry.path, os.path.join(work, entry.name))
                    moved_ts += 1
                elif entry.is_file() and entry.name == "list.txt":
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
            if moved_ts:
                say("  " + tag("续传", "36") + " 接管了上次留下的 %d 个分片。" % moved_ts)

    os.makedirs(work, exist_ok=True)
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump({"sig": sig, "m3u8": m3u8_url, "count": len(segs)},
                  handle, ensure_ascii=False)
    return work


def cleanup_work(work):
    shutil.rmtree(work, ignore_errors=True)
    try:
        if os.path.isdir(WORK_ROOT) and not os.listdir(WORK_ROOT):
            os.rmdir(WORK_ROOT)
    except OSError:
        pass


def show_leftovers():
    """启动时提示 _hls_tmp 里遗留的未完成任务。"""
    if not os.path.isdir(WORK_ROOT):
        return
    rows = []
    try:
        entries = sorted(os.listdir(WORK_ROOT))
    except OSError:
        return
    for name in entries:
        path = os.path.join(WORK_ROOT, name)
        meta_path = os.path.join(path, "meta.json")
        if not os.path.isdir(path) or not os.path.isfile(meta_path):
            continue
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                meta = json.load(handle)
            total_n = int(meta.get("count") or 0)
        except Exception:
            continue
        done = 0
        size = 0
        try:
            for fn in os.listdir(path):
                full = os.path.join(path, fn)
                if not fn.endswith(".ts") or not os.path.isfile(full):
                    continue
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    continue
                size += sz
                if seg_ok(full):
                    done += 1
        except OSError:
            continue
        rows.append((name, done, total_n, size))
    if not rows:
        return
    say("")
    for name, done, total_n, size in rows:
        say("  " + tag("待续", "36") + " 发现未完成任务「%s」：%d/%d 个分片（%s）" % (
            name, done, total_n, human_size(size)))
        say("       想要继续的话，粘贴原地址、文件名填「%s」即可接着下。" % name)


def alternate_target(path):
    """目标文件被占用（例如正在播放器里打开）时的备用文件名。"""
    stem, ext = os.path.splitext(path)
    cand = "%s(完整)%s" % (stem, ext)
    if not os.path.exists(cand):
        return cand
    for i in range(2, 100):
        cand = "%s(完整%d)%s" % (stem, i, ext)
        if not os.path.exists(cand):
            return cand
    return "%s_complete%s" % (stem, ext)


def remux_ts_to_mp4(ts_path):
    """TS 无损转封装成 MP4（-c copy，不重编码）。成功返回 mp4 路径，否则 None。"""
    if not os.path.isfile(FFMPEG):
        return None
    mp4_path = os.path.splitext(ts_path)[0] + ".mp4"
    say("  FFmpeg 无损转封装为 MP4（不重编码）……")
    t0 = time.time()
    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-fflags", "+genpts", "-i", ts_path,
        "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart",
        mp4_path,
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="ignore", timeout=1800,
        )
    except Exception as exc:
        say("  转封装启动失败：%s" % str(exc)[:70])
        return None
    ok = False
    if proc.returncode == 0 and os.path.isfile(mp4_path):
        try:
            with open(mp4_path, "rb") as handle:
                ok = os.path.getsize(mp4_path) > 188 and b"ftyp" in handle.read(64)
        except OSError:
            ok = False
    if ok:
        try:
            os.remove(ts_path)  # 转好了就删中间 ts
        except OSError:
            pass
        say("  " + tag("转封装完成", "32") + " %s（%.1f 秒）" % (
            os.path.basename(mp4_path), time.time() - t0))
        return mp4_path
    say("  " + tag("提示", "33") + " 转封装未成功，保留 .ts 文件（照样能播）。")
    err = (proc.stderr or "").strip().splitlines()
    if err:
        say("  ffmpeg：%s" % err[-1][:160])
    if os.path.isfile(mp4_path):
        try:
            os.remove(mp4_path)
        except OSError:
            pass
    return None


def download_hls(m3u8_url, name):
    segs, err = expand_m3u8(m3u8_url)
    if not segs:
        say("  " + tag("失败", "31") + " m3u8 展开失败：%s" % err)
        return None, False
    total_segs = len(segs)
    ts_name = name if name.lower().endswith(".ts") else os.path.splitext(name)[0] + ".ts"
    os.makedirs(OUT_DIR, exist_ok=True)
    target = os.path.join(OUT_DIR, ts_name)

    if DRY_RUN:
        say("[测试模式] %d 个分片，首个：%s" % (total_segs, segs[0][:120]))
        say("[测试模式] 将拼接为 %s" % target)
        say("[测试模式] 检测到 FFmpeg，将自动转封装为 MP4"
            if os.path.isfile(FFMPEG) else "[测试模式] 未找到 FFmpeg，保留 .ts")
        return target, True

    work = prepare_work_dir(ts_name, segs, m3u8_url)
    existing = [i for i in range(total_segs)
                if seg_ok(os.path.join(work, "%05d.ts" % i))]
    known = set(existing)
    known_bytes = 0
    for i in existing:
        try:
            known_bytes += os.path.getsize(os.path.join(work, "%05d.ts" % i))
        except OSError:
            pass

    if existing:
        say("  " + tag("续传", "36") + " 已有 %d/%d 个分片，本次只需补 %d 个。" % (
            len(existing), total_segs, total_segs - len(existing)))
    else:
        say("  共 %d 个分片，开始并发下载。" % total_segs)

    # 旧版失败时留下的半成品会误导，先清掉（被播放器占用则最后另存新名）
    for stale in (target, target + ".building"):
        if os.path.isfile(stale):
            try:
                os.remove(stale)
                say("  已清理上次留下的不完整文件：%s" % os.path.basename(stale))
            except OSError:
                say("  " + tag("提示", "33") + " %s 正被其他程序占用，完整版将另存新文件名。" %
                    os.path.basename(stale))

    log_path = os.path.join(work, "_aria2.log")
    max_rounds = 4
    last_code = 0
    for attempt in range(1, max_rounds + 1):
        missing = [i for i in range(total_segs) if i not in known]
        if not missing:
            break
        if attempt > 1:
            say("  " + tag("重试", "33") + " 第 %d 轮，补下 %d 个缺失分片……" % (
                attempt, len(missing)))
            time.sleep(1.5)
        list_path = os.path.join(work, "_dl_list.txt")
        with open(list_path, "w", encoding="utf-8") as handle:
            for i in missing:
                part = os.path.join(work, "%05d.ts" % i)
                # 坏文件且无断点控制文件 -> 清掉让 aria2 重下；有 .aria2 则保留续传
                if os.path.isfile(part) and not os.path.isfile(part + ".aria2"):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                handle.write(segs[i] + "\n  out=%05d.ts\n" % i)
        cmd = [
            ARIA2, "-j", "8", "-x", "4", "-s", "4", "-k", "1M",
            "--file-allocation=none", "--continue=true",
            "--max-tries=3", "--retry-wait=2",
            "--console-log-level=warn", "--summary-interval=0",
            "--user-agent=" + UA,
            "-d", work, "-i", list_path,
        ]
        bar = Bar()
        start = time.time()
        start_bytes = known_bytes

        def tick():
            nonlocal known_bytes
            for i in missing:
                if i in known:
                    continue
                part = os.path.join(work, "%05d.ts" % i)
                if seg_ok(part):
                    known.add(i)
                    try:
                        known_bytes += os.path.getsize(part)
                    except OSError:
                        pass
            elapsed = max(0.2, time.time() - start)
            speed = max(0.0, (known_bytes - start_bytes) / elapsed)
            bar.line(seg_progress_line(len(known), total_segs, known_bytes, speed))

        try:
            last_code = run_logged(cmd, log_path, tick)
        except KeyboardInterrupt:
            bar.finish()
            raise
        tick()
        bar.line(seg_progress_line(len(known), total_segs, known_bytes, 0), force=True)
        bar.finish()
        if len(known) >= total_segs:
            break

    still = [i for i in range(total_segs)
             if not seg_ok(os.path.join(work, "%05d.ts" % i))]
    if still:
        shown = ", ".join(str(x) for x in still[:8]) + ("…" if len(still) > 8 else "")
        say("  " + tag("未完成", "31") + " 还缺 %d/%d 个分片（%s）。" % (
            len(still), total_segs, shown))
        if last_code not in (0, None):
            say("  aria2 退出码 %s。" % last_code)
        tail = log_tail(log_path, 2)
        if tail:
            say("  日志：%s" % tail)
        say("  已下载的分片保留在：%s" % work)
        say("  重新运行并输入同一个文件名（%s），只会补缺失分片。" %
            os.path.splitext(ts_name)[0])
        return target, False

    building = target + ".building"
    total_bytes = 0
    try:
        with open(building, "wb") as out:
            for i in range(total_segs):
                part = os.path.join(work, "%05d.ts" % i)
                with open(part, "rb") as src:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                total_bytes += os.path.getsize(part)
        if os.path.getsize(building) != total_bytes or total_bytes < 188:
            raise IOError("拼接后大小不一致")
        try:
            os.replace(building, target)
        except OSError:
            alt = alternate_target(target)
            os.replace(building, alt)
            say("  " + tag("提示", "33") + " 原文件被占用，完整版另存为：%s" %
                os.path.basename(alt))
            target = alt
    except Exception as exc:
        say("  " + tag("失败", "31") + " 分片拼接失败：%s" % exc)
        if os.path.isfile(building):
            try:
                os.remove(building)
            except OSError:
                pass
        return target, False

    say("  " + tag("拼接完成", "32") + " %d 个分片 → %s（%s）" % (
        total_segs, os.path.basename(target), human_size(total_bytes)))
    cleanup_work(work)
    final = remux_ts_to_mp4(target)
    return (final or target), True


# ---------------- 主流程 ----------------
STATE = {"partial": False}


def close_enough_video(url):
    low = url.lower().split("?")[0]
    return low.endswith((".mp4", ".mkv", ".m4v", ".ts", ".flv", ".avi", ".webm", ".m3u8"))


def pause():
    try:
        input()
    except EOFError:
        pass


def print_banner():
    say(paint("=" * 64, "36"))
    say("  " + paint("多线程视频缓存", "1;36") + "  " + paint(VERSION, "90")
        + "  断点续传 · 连续缓存")
    say(paint("  直链 / m3u8 / 播放页  自动识别分派，解析不出去可贴直链兜底", "90"))
    say(paint("=" * 64, "36"))


def ask_initial_urls():
    urls = []
    for arg in sys.argv[1:]:
        if arg.startswith("--"):
            continue
        found = pick_url(arg)
        if found:
            urls.append(found)
    if urls:
        return urls
    clip = pick_url(read_clipboard())
    if clip:
        say("")
        say("  " + tag("剪贴板", "36") + " " + clip)
        try:
            ans = input("  直接回车使用这个地址，或粘贴新地址：").strip()
        except EOFError:
            ans = ""
        if not ans:
            return [clip]
        if ans.lower() in ("q", "quit", "exit"):
            return []
        found = pick_url(ans)
        return [found] if found else []
    say("")
    try:
        ans = input("  粘贴视频地址（直链 / m3u8 / 播放页）：").strip()
    except EOFError:
        ans = ""
    found = pick_url(ans)
    return [found] if found else []


def ask_next_url(last_url):
    say("")
    say(paint("-" * 64, "90"))
    clip = pick_url(read_clipboard())
    if clip and clip != last_url:
        say("  " + tag("剪贴板", "36") + " " + clip)
        try:
            ans = input("  回车缓存这个 / 粘贴其它地址 / q 退出：").strip()
        except EOFError:
            return None
        if ans.lower() in ("q", "quit", "exit"):
            return None
        if not ans:
            return clip
        return pick_url(ans)
    try:
        ans = input("  继续缓存下一个？粘贴地址（直接回车或 q 退出）：").strip()
    except EOFError:
        return None
    if not ans or ans.lower() in ("q", "quit", "exit"):
        return None
    return pick_url(ans)


def process_url(url):
    STATE["partial"] = False
    say("")
    say(tag("任务", "1;36") + " " + url[:130])
    kind = None
    direct = None
    ref_header = None
    ytdlp_multi = False
    expected_dur = None

    if close_enough_video(url):
        kind = "m3u8" if ".m3u8" in url.lower().split("?")[0] else "file"
        direct = url
        say("  " + tag("1/3 识别", "36") + " " +
            ("HLS m3u8 直链" if kind == "m3u8" else "视频直链"))
    else:
        say("  " + tag("1/3 识别", "36") + " 播放页，尝试自动解析……")
        direct, info, _ = resolve_maccms_page(url)
        say("    " + info)
        if not direct:
            say("    再试 yt-dlp（B站 / YouTube 等）……")
            direct, info, ymeta = resolve_ytdlp(url)
            say("    " + info)
            if ymeta:
                expected_dur = ymeta.get("duration")
                ytdlp_multi = bool(ymeta.get("multi"))
            if direct:
                ref_header = url
        if direct:
            low = direct.lower()
            kind = "m3u8" if ".m3u8" in low.split("?")[0] else "file"
            say("    " + tag("解析成功", "32") + " " + direct[:120])
            if ytdlp_multi:
                say("    " + tag("提示", "36") + " 检测到音视频分离流（DASH），将交给 yt-dlp 合并下载。")
        elif ytdlp_multi:
            say("    " + tag("解析成功", "32") + " 交给 yt-dlp 下载并合并音视频")
        else:
            say("    " + tag("自动解析未成功", "33") +
                " 请播放这一集，复制日志里 'Playing: https://...' 那行：")
            try:
                answer = input("    直链> ").strip()
            except EOFError:
                answer = ""
            candidate = pick_url(answer)
            if candidate and candidate.lower().startswith("http"):
                direct = candidate
                kind = "m3u8" if ".m3u8" in candidate.lower().split("?")[0] else "file"
            else:
                say("    " + tag("放弃", "31") + " 没拿到有效地址。")
                return None, False

    say("  " + tag("2/3 保存", "36") + " 设置文件名")
    default_ext = (".mp4" if (kind == "m3u8" and os.path.isfile(FFMPEG))
                   else (".ts" if kind == "m3u8" else ".mp4"))
    default_name = datetime.datetime.now().strftime("视频_%Y%m%d-%H%M" + default_ext)
    try:
        typed = input("    文件名（直接回车用 %s）：" % default_name).strip()
    except EOFError:
        typed = ""
    name = clean_filename(typed) or default_name
    if typed and name != typed:
        say("    " + tag("提示", "33") + " 文件名含非法字符，已改为：%s" % name)
    if kind == "m3u8":
        if not name.lower().endswith((".ts", ".mp4", ".mkv")):
            name += ".ts"
    else:
        if not name.lower().endswith((".mp4", ".mkv", ".m4v", ".ts", ".flv")):
            name += ".mp4"

    say("  " + tag("3/3 下载", "36"))

    # 已有完整成品：默认保留，输入 y 才重新下载（旧文件先备份，失败自动还原）
    backed = []
    if not DRY_RUN:
        base = os.path.splitext(name)[0]
        if kind == "m3u8":
            candidates = [os.path.join(OUT_DIR, base + ".mp4"),
                          os.path.join(OUT_DIR, base + ".ts")]
        else:
            candidates = [os.path.join(OUT_DIR, name)]
        kept = next((c for c in candidates if existing_complete(c)), None)
        if kept:
            say("    " + tag("已有文件", "36") + " %s（%s）" % (
                os.path.basename(kept), human_size(os.path.getsize(kept))))
            try:
                ans_keep = input("    回车保留原文件跳过 / 输入 y 重新下载：").strip().lower()
            except EOFError:
                ans_keep = ""
            if ans_keep != "y":
                say("    " + tag("跳过", "36") + " 保留原文件，不重新下载。")
                if kept.lower().endswith(".ts") and os.path.isfile(FFMPEG):
                    final = remux_ts_to_mp4(kept)
                    return (final or kept), True
                return kept, True
            for c in candidates:
                if existing_complete(c):
                    bak = c + ".bak"
                    try:
                        if os.path.exists(bak):
                            os.remove(bak)
                        os.replace(c, bak)
                        backed.append(bak)
                    except OSError:
                        say("    " + tag("提示", "33") +
                            " 旧文件被占用或无法备份：%s" % os.path.basename(c))
            if backed:
                say("    " + tag("备份", "36") + " 旧文件暂改名 %s（下载失败会自动还原）" %
                    os.path.basename(backed[0]))

    if ytdlp_multi:
        target, ok = download_ytdlp(url, name)
    elif kind == "m3u8":
        target, ok = download_hls(direct, name)
    else:
        ok_pre, info, total, is_hls = preflight(direct, ref=ref_header)
        if not ok_pre:
            say("    " + tag("预检失败", "31") + " " + info)
            target, ok = None, False
        else:
            say("    预检通过：%s" % info)
            if is_hls:
                target, ok = download_hls(direct, name)
            else:
                target, ok = download_direct(direct, name, ref=ref_header, total=total)

    for bak in backed:
        if ok:
            try:
                os.remove(bak)
            except OSError:
                pass
        else:
            orig = bak[:-4]
            if not os.path.isfile(orig):
                try:
                    os.replace(bak, orig)
                    say("    " + tag("已还原", "36") + " 旧文件恢复为 %s" % os.path.basename(orig))
                except OSError:
                    pass

    if ok and expected_dur and target and os.path.isfile(target):
        actual = probe_duration(target)
        if actual and actual < expected_dur * 0.6:
            STATE["partial"] = True
            say("    " + tag("注意", "33") + " 实际只有 %s，原片 %s —— 拿到的是试看片段。" % (
                human_time(actual), human_time(expected_dur)))
            say("           多半是 B站未登录 / 非大会员限制；工具已尝试读 Chrome 登录态，")
            say("           完整版需在浏览器登录（大会员）后重试。")
    return target, ok


def main():
    os.system("chcp 65001 >nul")
    print_banner()
    show_leftovers()
    if not os.path.isfile(ARIA2):
        say(tag("错误", "31") + " 找不到 aria2c：%s" % ARIA2)
        pause()
        return

    queue = ask_initial_urls()
    if not queue:
        say("")
        say(tag("提示", "33") + " 没有拿到有效地址，已退出。")
        return

    last_url = None
    try:
        while queue:
            url = queue.pop(0)
            if not url or not url.lower().startswith(("http://", "https://")):
                say(tag("跳过", "33") + " 无效地址：%s" % (url or ""))
                continue
            last_url = url
            target, ok = process_url(url)
            say("")
            if DRY_RUN:
                say(tag("测试模式", "35") + " 流程走完，未实际下载。")
                break
            if ok and target and os.path.isfile(target):
                if STATE["partial"]:
                    say(tag("部分完成", "1;33") + " " + target + "  (" +
                        human_size(os.path.getsize(target)) + ")")
                    say(paint("       只拿到了试看片段（见上方时长提示），不是完整内容。", "33"))
                else:
                    say(tag("完成", "1;32") + " " + target + "  (" +
                        human_size(os.path.getsize(target)) + ")")
                    say(paint("       可以直接播放了。", "90"))
            else:
                say(tag("未完成", "1;31") + " 本次没有拿到完整文件。")
                if target:
                    say("       重新运行并填同一个文件名，会自动从已下载的分片继续。")
            if queue:
                continue
            nxt = ask_next_url(last_url)
            if not nxt:
                break
            queue.append(nxt)
    except KeyboardInterrupt:
        say("")
        say(tag("已中断", "33") + " 进度已保留，下次同一个任务会自动续传。")
        return
    say("")
    say(paint("已退出。", "90"))


if __name__ == "__main__":
    main()
