#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
webtools — LocalChat 的"手脚"
================================
1. search(query)    多引擎检索（Bing RSS 为主，360 / 搜狗 兜底），纯标准库、无需 key
2. fetch_text(url)  抓一个网页并抽正文（给模型当资料读）
3. download(url)    固定用 aria2c（GitHub 自动走 gh-proxy / ghfast 镜像），后台任务 + 进度
4. detect(text)     用户这句话是要"搜索 / 下载 / 读网页"还是普通聊天

设计前提：本机跑的是 Qwen2.5-1.5B，让它自己决定调工具（function calling）不可靠，
所以这里全部用**确定性规则**判定意图、**固定**引擎与下载器，模型只负责把结果讲成人话。
"""
import os
import re
import json
import time
import uuid
import ssl
import threading
import subprocess
import urllib.parse
import urllib.request
from html.parser import HTMLParser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE_DIR, "net.json")
DL_DIR = os.environ.get("LC_DL_DIR", r"C:\本地模型区\downloads")
ARIA = os.environ.get("LC_ARIA", r"C:\软件安装包\Aria下载器\aria2c.exe")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36")

GH_HOSTS = {
    "github.com", "raw.githubusercontent.com", "gist.githubusercontent.com",
    "gist.github.com", "codeload.github.com", "objects.githubusercontent.com",
    "github.githubassets.com", "avatars.githubusercontent.com",
}
MIRRORS = ["https://gh-proxy.com/", "https://ghfast.top/"]

# ---------------------------------------------------------------- 开关状态

NET = {"search": False, "download": False}      # 默认全关，必须手动打开
_NET_LOCK = threading.Lock()


def load_net():
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        for k in ("search", "download"):
            if k in d:
                NET[k] = bool(d[k])
    except Exception:
        pass
    return dict(NET)


def set_net(d):
    with _NET_LOCK:
        for k in ("search", "download"):
            if k in d:
                NET[k] = bool(d[k])
        try:
            with open(CFG_PATH, "w", encoding="utf-8") as f:
                json.dump(NET, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return dict(NET)


load_net()


# ---------------------------------------------------------------- HTTP 基础

def _get(url, timeout=12, referer=None):
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if referer:
        h["Referer"] = referer
    req = urllib.request.Request(url, headers=h)
    # 这个便携版 python 没带完整 CA 包，部分站点会 CERTIFICATE_VERIFY_FAILED；
    # 和 aria2 一样关掉证书校验（只读网页/搜索，不涉及登录凭据）。
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        raw = r.read()
        ctype = r.headers.get("Content-Type", "") or ""
        final = r.geturl()
    enc = "utf-8"
    m = re.search(r"charset=([\w\-]+)", ctype, re.I)
    if m:
        enc = m.group(1)
    else:
        head = raw[:2048].decode("latin-1", "ignore")
        m = re.search(r'charset=["\']?([\w\-]+)', head, re.I)
        if m:
            enc = m.group(1)
        elif raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            enc = "utf-16"
    try:
        text = raw.decode(enc, "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    return text, final


def _clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = (s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " ")
          .replace("&ensp;", " ").replace("&mdash;", "—").replace("&hellip;", "…"))
    s = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _host(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


# ---------------------------------------------------------------- 搜索引擎

def _bing_rss(q, n=8):
    """Bing 的 RSS 出口，最稳、最干净，中文结果也正常。"""
    url = "https://cn.bing.com/search?q=%s&format=rss&count=%d" % (
        urllib.parse.quote_plus(q), max(n, 10))
    xml, _ = _get(url, timeout=12)
    out = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S)[:n + 4]:
        t = re.search(r"<title>(.*?)</title>", it, re.S)
        l = re.search(r"<link>(.*?)</link>", it, re.S)
        d = re.search(r"<description>(.*?)</description>", it, re.S)
        if not l:
            continue
        out.append({
            "title": _clean(t.group(1)) if t else "",
            "url": (l.group(1) or "").strip(),
            "snippet": _clean(d.group(1))[:280] if d else "",
            "engine": "bing",
        })
    return out


def _so_html(q, n=8):
    """360 搜索 HTML（Bing 结果太少时的第一备胎）。"""
    url = "https://www.so.com/s?q=" + urllib.parse.quote_plus(q)
    html, _ = _get(url, timeout=12)
    out = []
    for blk in re.findall(r'<li class="res-list.*?</li>', html, re.S)[:n + 4]:
        m = re.search(r'<h3[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        desc = re.search(r'<p class="res-desc"[^>]*>(.*?)</p>', blk, re.S) or \
               re.search(r'class="res-rich[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        out.append({
            "title": _clean(m.group(2)),
            "url": m.group(1),
            "snippet": _clean(desc.group(1))[:280] if desc else "",
            "engine": "360",
        })
    return out


def _sogou(q, n=8):
    """搜狗 HTML（第二备胎，链接是跳转链）。"""
    url = "https://sogou.com/web?query=" + urllib.parse.quote_plus(q)
    html, _ = _get(url, timeout=12, referer="https://sogou.com/")
    out = []
    for blk in re.findall(r'<div class="vrwrap">(.*?)</div>\s*</div>', html, re.S)[:n + 4]:
        m = re.search(r'<h3[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        href = m.group(1)
        if href.startswith("/"):
            href = "https://sogou.com" + href
        d = re.search(r'class="(?:text-layout|fz-mid|space-txt)[^"]*"[^>]*>(.*?)</', blk, re.S)
        out.append({
            "title": _clean(m.group(2)),
            "url": href,
            "snippet": _clean(d.group(1))[:280] if d else "",
            "engine": "sogou",
        })
    return out


_NOISE_PREFIX = ("请问", "麻烦", "帮我", "今天", "今日", "现在", "目前", "最近的")


def _norm_query(q):
    """把"今天的 AI 新闻""上海今天天气"这种口语词去掉再送搜索引擎，
    否则 Bing 会当成查日历/查景点（真实踩过的坑）。"""
    s = q.strip()
    changed = True
    while changed:
        changed = False
        for w in _NOISE_PREFIX:
            if s.startswith(w) and len(s) - len(w) >= 2:
                s = s[len(w):].lstrip("的 ")
                changed = True
    # 中间夹的"今天/今日/现在"直接抠掉（"上海今天天气" -> "上海天气"）
    for w in ("今天", "今日", "现在", "目前", "当前"):
        if w in s and len(s) - len(w) >= 2:
            s = s.replace(w, " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s or q.strip()


def search(q, n=6):
    """多引擎检索，去重后返回 [{title,url,snippet,engine}]。"""
    q = (q or "").strip()
    if not q:
        return []
    q = _norm_query(q)
    engines = [("bing", _bing_rss), ("360", _so_html), ("sogou", _sogou)]
    got, seen, tried = [], set(), []
    for name, fn in engines:
        if len(got) >= n:
            break
        try:
            tried.append(name)
            for r in fn(q, n):
                key = (r["url"] or "").split("#")[0]
                title = r["title"].strip()
                if not key or not title:
                    continue
                if key in seen or any(title == x["title"] for x in got):
                    continue
                seen.add(key)
                got.append(r)
                if len(got) >= n:
                    break
        except Exception:
            continue
        time.sleep(0.2)
    for r in got:
        r["site"] = _host(r["url"])
    return got[:n]


def format_results(results, limit=5):
    """把检索结果压成给 1.5B 看的短文本（别喂太多，模型会跑偏）。"""
    lines = []
    for i, r in enumerate(results[:limit], 1):
        sn = (r.get("snippet") or "")[:200]
        lines.append("[%d] %s（%s）\n%s\n%s" % (i, r.get("title", ""), r.get("site", ""), sn, r.get("url", "")))
    return "\n\n".join(lines)


# ---------------------------------------------------------------- 抓网页

class _TextExtractor(HTMLParser):
    """用标准库 HTMLParser 抽正文，比正则稳（百度那种把 CSS 塞进 script 的页也能扛）。"""
    SKIP = {"script", "style", "noscript", "svg", "head", "iframe", "template", "form"}
    BLOCK = {"p", "div", "br", "li", "tr", "td", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "pre", "blockquote", "ul", "ol", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buf = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip > 0:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.buf.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)


def fetch_text(url, limit=1800):
    html, final = _get(url, timeout=15)
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        pass
    raw = "".join(p.buf)
    lines = []
    for ln in raw.split("\n"):
        ln = re.sub(r"[ \t\u3000]+", " ", ln).strip()
        if len(ln) < 2:
            continue
        if ln in lines[-1:]:
            continue
        lines.append(ln)
    text = "\n".join(lines)
    return {"url": final, "text": text[:limit], "len": len(text)}


# ---------------------------------------------------------------- 下载（aria2）

JOBS = {}                 # id -> job dict
_JOBS_LOCK = threading.Lock()


def _is_gh(url):
    return _host(url) in GH_HOSTS


def _candidates(url):
    if not _is_gh(url):
        return [("直连", url)]
    return [(m.split("//")[1].split(".")[0], m + url) for m in MIRRORS] + [("直连", url)]


def _guess_name(url, jid=""):
    p = urllib.parse.urlparse(url)
    name = os.path.basename(urllib.parse.unquote(p.path)).strip()
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    if not name or name in (".", ".."):
        name = "download_" + time.strftime("%Y%m%d_%H%M%S") + ("_" + jid if jid else "")
    return name


def _run_aria(url, outdir, outname, job):
    cmd = [ARIA, "-x", "16", "-s", "16", "--min-split-size=1M",
           "--max-tries=3", "--retry-wait=2", "--connect-timeout=15", "--timeout=30",
           "--file-allocation=none", "--check-certificate=false",
           "--console-log-level=warn", "--summary-interval=1",
           "--show-console-readout=true", "--auto-file-renaming=false",
           "--allow-overwrite=false", "-c", "-d", outdir]
    if outname:
        cmd += ["-o", outname]
    cmd.append(url)

    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         bufsize=0)
    buf = b""
    while True:
        chunk = p.stdout.read(2048)
        if not chunk:
            break
        buf += chunk
        tail = buf[-400:].decode("utf-8", "replace")
        m = re.search(r"\((\d{1,3})%\)", tail)
        if m:
            job["pct"] = int(m.group(1))
        m = re.search(r"DL:([\d.]+\w+)", tail)
        if m:
            job["speed"] = m.group(1) + "/s"
        m = re.search(r"SIZE:([\d.]+\w+)/([\d.]+\w+)", tail)
        if m:
            job["size"] = m.group(2)
    p.wait()
    return p.returncode


def start_download(url, outdir=None, outname=None):
    outdir = outdir or DL_DIR
    os.makedirs(outdir, exist_ok=True)
    jid = uuid.uuid4().hex[:8]
    fname = outname or _guess_name(url, jid)
    job = {"id": jid, "url": url, "file": fname,
           "dir": outdir, "status": "running", "pct": 0, "speed": "",
           "size": "", "engine": "", "error": "", "t0": time.time(), "t1": None}
    with _JOBS_LOCK:
        JOBS[jid] = job

    def work():
        try:
            for label, real in _candidates(url):
                job["engine"] = label
                rc = _run_aria(real, outdir, fname, job)
                if rc == 0:
                    job.update(status="done", pct=100, t1=time.time(),
                               error="", speed="")
                    return
                job["error"] = "退出码 %d" % rc
            job.update(status="failed", t1=time.time())
        except FileNotFoundError:
            job.update(status="failed", error="找不到 aria2c：%s" % ARIA, t1=time.time())
        except Exception as e:
            job.update(status="failed", error="%s: %s" % (type(e).__name__, e), t1=time.time())

    threading.Thread(target=work, daemon=True).start()
    return job


def jobs_snapshot(limit=8, keep_sec=180):
    """返回最近的任务；已完成超过 keep_sec 的不再返回，免得网页托盘一直挂着旧记录。"""
    now = time.time()
    with _JOBS_LOCK:
        vals = [j for j in JOBS.values()
                if j["status"] == "running" or (now - (j["t1"] or now)) < keep_sec]
        js = sorted(vals, key=lambda x: x["t0"], reverse=True)[:limit]
        return [dict(j) for j in js]


# ---------------------------------------------------------------- 意图识别

_URL_RE = re.compile(r"https?://[^\s，,。；;）)\]】\"'<>]+")

_SEARCH_VERBS = ("搜一下", "搜搜", "搜索一下", "搜索", "搜", "查一下", "查查", "查询",
                 "帮我查", "帮我搜", "找一下", "网上查", "联网查")
# 出现这些词=明显在问"要查的东西"，而不是闲聊
_HARD_WORDS = ("最新", "新闻", "价格", "多少钱", "汇率", "股价", "天气", "比分",
               "官网", "版本", "排名", "推荐", "发布", "是什么", "有哪些", "怎么样",
               "教程", "下载地址", "报价", "参数", "评测")
# 出现这些词=更像闲聊/创作，不自动联网
_CHAT_WORDS = ("心情", "感觉", "开心", "难过", "无聊", "晚安", "早安", "爱你",
               "想你", "笑话", "写首诗", "讲故事", "安慰我", "陪我聊")
_FILLER = ("帮我", "麻烦你", "请", "一下", "好吗", "谢谢", "能不能", "可以帮我",
           "搜索", "搜", "查询", "查", "找")


def _strip_query(t):
    q = t.strip(" \t\r\n，,。.？?！!：:；;")
    for w in _SEARCH_VERBS:
        if q.startswith(w):
            q = q[len(w):]
            break
    for w in ("一下", "下"):
        if q.startswith(w):
            q = q[len(w):]
            break
    return q.strip(" 的了吗呢啊，,。.？?！!")


def detect(text):
    """返回 (kind, arg) —— kind ∈ search / fetch / download / None"""
    t = (text or "").strip()
    low = t.lower()

    m = _URL_RE.search(t)
    url = m.group(0).rstrip(".,;:)]}\u3002\uff0c") if m else None

    if low.startswith("/dl ") or low.startswith("/download "):
        return ("download", url or t.split(None, 1)[1].strip())
    if url and any(k in t for k in ("下载", "下下来", "下拉", "帮我下", "存下来", "拉到本地")):
        return ("download", url)
    if url and any(k in t for k in ("读一下", "读读", "看看这个", "总结这个", "打开这个",
                                    "这个页面", "这文章", "帮我看看这")):
        return ("fetch", url)
    if low.startswith("/s ") or low.startswith("/search "):
        return ("search", t.split(None, 1)[1].strip())
    for pre in ("搜:", "搜：", "搜索:", "搜索：", "查:", "查："):
        if t.startswith(pre):
            return ("search", t[len(pre):].strip())

    if len(t) <= 80 and any(w in t for w in _SEARCH_VERBS):
        q = _strip_query(t)
        if len(q) >= 2:
            return ("search", q)

    if len(t) <= 70 and not any(c in t for c in _CHAT_WORDS):
        if any(w in t for w in _HARD_WORDS):
            q = _strip_query(t)
            if len(q) >= 2:
                return ("search", q)
    return (None, None)
