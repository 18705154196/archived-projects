# -*- coding: utf-8 -*-
"""本地网页界面：只监听 127.0.0.1，随机 token 鉴权。

启动：
  python webui.py            # 自动开浏览器
  set MEDIA_NO_BROWSER=1     # 不开浏览器
"""
import csv
import hashlib
import io
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import paths, scanner  # noqa: E402
from core.runner import Runner  # noqa: E402
from core.store import Store  # noqa: E402
from core import extract as extract_mod  # noqa: E402
from core import dedupe, delutil  # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("MEDIA_EXTRACT_PORT", "8791"))
TOKEN = secrets.token_hex(8)
THUMB_DIR = os.path.join(paths.DATA, "thumbs")

_runner = None
_thread = None
_lock = threading.Lock()
_logs = []
_store = None


def store():
    """全局共用一个 Store（内部有锁），避免每请求重新开库。"""
    global _store
    if _store is None:
        _store = Store()
    return _store


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    with _lock:
        _logs.append(line)
        if len(_logs) > 300:
            del _logs[:100]
    print(line, flush=True)


DRIVE_NAMES = {}

# 允许搬运的档位白名单。前端勾选项、命令行 --tiers、手工调接口都只能落在这三档里。
VALID_TIERS = ("adult", "edge", "suspect")
TIER_LABEL = {"adult": "成人向", "edge": "擦边", "suspect": "疑似"}


def describe_tiers(raw):
    """把外部传来的档位原始值渲染成一行给人看的话（用于拒绝提示）。"""
    try:
        shown = json.dumps(raw, ensure_ascii=False)
    except Exception:
        shown = repr(raw)
    if shown is None:
        shown = "null"
    if len(shown) > 120:
        shown = shown[:117] + "..."
    return shown


def normalize_tiers(raw, strict=False):
    """把外部传入的档位参数白名单化，永不抛异常。

    接受三种形态：
      · None / 缺省      -> 三档全开（显式未指定，保持旧行为）
      · 字符串           -> "adult,edge" 或 "adult"
      · 列表/元组/集合    -> ["adult", "edge"]，元素内也可用逗号分隔

    非法值（拼错、大小写、空串、非字符串）直接丢弃并记日志。
    过滤后一个有效档位都不剩时的行为由 strict 决定：
      · strict=False（只读预估 /api/plan）—— 宽容回退成三档全开，并记日志，
        返回第二项 True 表示发生了回退，调用方要把实际档位回给前端；
      · strict=True（真正搬运 /api/extract）—— 不回退，返回 ([], True)，
        由调用方直接拒绝请求。剪切（move）模式不可逆，宁可不搬也不能全搬。
    返回 (档位列表, 是否发生了回退)。
    """
    if raw is None:
        return list(VALID_TIERS), False
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = []
        for it in raw:
            items.extend(it.split(",") if isinstance(it, str) else [it])
    else:
        items = [raw]

    wanted = set()
    dropped = []
    for it in items:
        if not isinstance(it, str):
            dropped.append(repr(it))
            continue
        t = it.strip().lower()
        if not t:
            continue                      # 空串是常态（"?tiers=" 之类的空参数），不算非法
        if t in VALID_TIERS:
            wanted.add(t)
        else:
            dropped.append(it)
    if dropped:
        log(f"档位参数里有无法识别的值，已忽略：{'、'.join(dropped)}")
    if not wanted:
        if strict:
            log(f"档位参数无效或为空（收到的原始值：{describe_tiers(raw)}），"
                "拒绝本次搬运，一个文件都没搬")
            return [], True
        log("档位参数为空，回退为三档全开（adult/edge/suspect）")
        return list(VALID_TIERS), True
    # 固定按 adult -> edge -> suspect 的顺序输出，日志和界面显示才稳定
    return [t for t in VALID_TIERS if t in wanted], False


def tier_names(tiers):
    """给日志用的中文档位串，例如「成人向」。"""
    return "、".join(TIER_LABEL.get(t, t) for t in tiers)


def pending_summary(s):
    """三档各自还有多少条「未搬运」（extracted=0），外加合计与一句人话提示。

    界面要在搬运面板上显示「本次所选档位里还有 X 个待搬运 / 0 个」，
    三个档位都算出来，前端勾哪一档都能直接取用，不必再单独请求。
    这里只做 count，不碰磁盘，也不区分是不是视频缩略图（精确体积在 /api/plan）。
    """
    by_tier = {t: 0 for t in VALID_TIERS}
    try:
        with s._lock:
            rows = s.conn.execute(
                "select tier, count(*) from files"
                " where extracted=0 and tier in (?,?,?) group by tier",
                VALID_TIERS).fetchall()
        for t, n in rows:
            if t in by_tier:
                by_tier[t] = n
    except Exception as e:
        log(f"统计待搬运数量失败：{type(e).__name__}: {e}")
    total = sum(by_tier.values())
    if total:
        msg = f"还有 {total:,} 个待搬运（" + "、".join(
            f"{TIER_LABEL[t]} {by_tier[t]:,}" for t in VALID_TIERS) + "）"
    else:
        msg = "0 个待搬运，三档都已搬过；换地方重搬需先清标记（见使用说明）"
    return {"by_tier": by_tier, "total": total, "msg": msg}


def current_state():
    st = {
        "drives": scanner.list_drives(),
        "out_default": paths.OUT,
        "root": paths.ROOT,
        "logs": _logs[-80:],
    }
    if _runner is not None:
        st["run"] = _runner.snapshot()
    else:
        st["run"] = {"running": False, "phase": "idle", "done": 0, "total": 0,
                     "hits": 0, "errors": 0, "speed": 0, "tiers": {
                         "adult": 0, "edge": 0, "suspect": 0, "none": 0}}
    try:
        s = store()
        st["db"] = s.stats()
        st["db_total"] = s.count()
        st["pending"] = pending_summary(s)
    except Exception as e:
        st["db"] = {}
        st["db_err"] = str(e)
        st["pending"] = {"by_tier": {t: 0 for t in VALID_TIERS}, "total": 0,
                         "msg": "统计待搬运数量失败"}
    return st


def start_run(payload):
    global _runner, _thread
    with _lock:
        if _runner is not None and _runner.snapshot().get("running"):
            return {"ok": False, "msg": "已有任务在跑"}
        roots = payload.get("roots") or []
        if not roots:
            return {"ok": False, "msg": "没有选择任何盘或目录"}
        out = payload.get("out") or paths.OUT
        mode = payload.get("mode") or "link"
        no_extract = bool(payload.get("no_extract"))
        limit = int(payload.get("limit") or 0)
        workers = int(payload.get("workers") or 2)
        skip = [paths.ROOT, out]
        _runner = Runner(out_root=out, mode=mode, workers=workers,
                         do_extract=not no_extract, log=log)
        _runner.stop_flag.clear()

        def _go():
            _runner.run(roots, skip_paths=skip, resume=True, limit=limit)
        _thread = threading.Thread(target=_go, daemon=True)
        _thread.start()
    log(f"开始：{roots} -> {out}（{mode}{'，只判定' if no_extract else ''}，{workers} 路并行）")
    return {"ok": True}


def stop_run():
    if _runner is not None:
        _runner.stop()
        log("已请求停止，当前文件处理完后停下")
        return {"ok": True}
    return {"ok": False, "msg": "没有在跑的任务"}


def do_extract(payload):
    """对已判定的命中项执行搬运（剪切模式用于把内容从本机剥离）。

    dedupe=True 时先按内容认亲：同一份内容只搬一份；
    剪切模式下多余的副本直接删源（它们内容完全一致，删掉不丢内容）。
    """
    mode = payload.get("mode") or "copy"
    out = payload.get("out") or paths.OUT
    raw_tiers = payload.get("tiers")
    # strict=True：档位参数无效/为空时绝不回退三档。剪切模式删源不可逆，
    # 宁可回一句「没搬任何文件」，也不能因为少打一个字就把三档全搬走。
    tiers, _fallback = normalize_tiers(raw_tiers, strict=True)
    if not tiers:
        return {"ok": False, "tiers": [], "count": 0,
                "msg": ("没识别到有效档位（收到的原始值：" + describe_tiers(raw_tiers)
                        + "）。档位只接受 adult / edge / suspect 三种取值"
                        "（多个用逗号分隔，例如 adult,edge）。"
                        "为避免剪切模式下误搬，本次已中止：没有搬任何文件，"
                        "也没有改任何「已搬运」标记。")}
    use_dedupe = bool(payload.get("dedupe"))
    log(f"本次只搬运：{tier_names(tiers)}")
    s = store()
    rows = s.pending_tiers(tiers)
    if not rows:
        # 「三档都搬过、用户只勾成人向」是最容易让人以为程序坏掉的情形，
        # 所以这里不回一句干巴巴的「没有待搬运」，而是告诉他卡在哪、下一步敲什么。
        pend = pending_summary(s)
        others = [t for t in VALID_TIERS
                  if t not in tiers and pend["by_tier"].get(t)]
        if others:
            tail = ("其它档位还有未搬运的：" + "、".join(
                f"{TIER_LABEL[t]} {pend['by_tier'][t]:,}"
                for t in others) + "，把对应档位勾上再点搬运即可。")
        elif pend["total"] == 0:
            tail = ("三档都已搬过（0 个待搬运）。想换个目录重新搬，"
                    "先在命令行清标记（只清标记，不动任何文件）："
                    " python\\python.exe tools\\extract_hits.py --reset --tiers "
                    + " ".join(tiers) + " --yes")
        else:
            tail = "所选档位在库里没有待搬运记录。"
        return {"ok": False, "pending": pend,
                "msg": f"没有待搬运的命中项（本次选的是：{tier_names(tiers)}）。{tail}"}
    # 视频缩略图去冗余：配对视频也在清单里时，缩略图不单独搬（内容重复、视频本体更完整）
    rows, mirror = extract_mod.drop_mirror_thumbs(rows)
    if mirror:
        log(f"其中 {len(mirror)} 张是视频缩略图（对应视频已收录），不单独搬运")
    if not rows:
        return {"ok": False, "msg": "清单里只有视频缩略图，对应视频本次未命中，无需搬运"}
    log(f"开始搬运 {len(rows)} 个文件，方式={mode}"
        + ("，按内容去重" if use_dedupe else ""))

    def _go():
        ok = fail = 0
        dup_skipped = 0
        moved_bytes = 0
        st = Store()
        plan = [(p, t, "keep") for p, t, _sc in rows]
        if use_dedupe:
            by_tier = {}
            for p, t, _sc in rows:
                by_tier.setdefault(t, []).append(p)
            dup_of = {}
            for t, ps in by_tier.items():
                try:
                    for g in dedupe.group_duplicates(ps, log):
                        keeper = dedupe.pick_keeper(g)
                        for p in g:
                            if p != keeper:
                                dup_of[p] = keeper
                except Exception as e:
                    log(f"去重计算失败（改为全部搬运）：{type(e).__name__}: {e}")
            if dup_of:
                log(f"其中 {len(dup_of)} 个是重复副本，只保留一份")
                plan = [(p, t, "dup" if p in dup_of else "keep") for p, t, _sc in rows]

        for path, tier, act in plan:
            if act == "dup":
                if mode == "move":
                    # 内容与保留项完全一致，删掉不丢内容
                    if delutil.rm_file(path):
                        st.mark_extracted(path, True)
                        dup_skipped += 1
                    else:
                        fail += 1
                        log(f"重复副本删除失败：{path}")
                else:
                    st.mark_extracted(path, True)   # 复制/链接模式不动源文件
                    dup_skipped += 1
                continue
            try:
                dst, how = extract_mod.place(path, out, tier, mode)
                if dst:
                    st.mark_extracted(path, True)
                    ok += 1
                    try:
                        moved_bytes += os.path.getsize(dst)
                    except OSError:
                        pass
                else:
                    fail += 1
            except Exception as e:
                fail += 1
                log(f"失败 {path}: {e}")
        st.close()
        log(f"搬运结束：成功 {ok}，重复副本 {dup_skipped}，失败 {fail}，"
            f"共 {moved_bytes/2**30:.2f} GB")

    threading.Thread(target=_go, daemon=True).start()
    return {"ok": True, "count": len(rows), "tiers": tiers}


# ---------------------------------------------------------------- 缩略图
def _thumb_cache_path(path):
    h = hashlib.md5(path.encode("utf-8", "surrogatepass")).hexdigest()
    return os.path.join(THUMB_DIR, h + ".jpg")


def make_thumb(path, side=320):
    """生成或命中缓存的小图。只为库里已有的文件服务。"""
    cp = _thumb_cache_path(path)
    if os.path.exists(cp):
        with open(cp, "rb") as f:
            return f.read()
    from PIL import Image, ImageOps
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        im.thumbnail((side, side), Image.BILINEAR)
        os.makedirs(THUMB_DIR, exist_ok=True)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=78)
        raw = buf.getvalue()
    try:
        with open(cp, "wb") as f:
            f.write(raw)
    except OSError:
        pass
    return raw


def video_poster(path, side=320, at=0.25):
    """视频取一张封面帧当缩略图。"""
    cp = _thumb_cache_path(path + f"|v{at}")
    if os.path.exists(cp):
        with open(cp, "rb") as f:
            return f.read()
    from core import video as V
    from PIL import Image
    im = V.grab_at(path, at, max_side=max(side, 480))
    if im is None:
        return None
    im = im.convert("RGB").copy()
    im.thumbnail((side, side), Image.BILINEAR)
    os.makedirs(THUMB_DIR, exist_ok=True)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=78)
    raw = buf.getvalue()
    try:
        with open(cp, "wb") as f:
            f.write(raw)
    except OSError:
        pass
    return raw


class Handler(BaseHTTPRequestHandler):
    server_version = "MediaExtract/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:
            pass

    def _auth(self, q):
        return q.get("t", [""])[0] == TOKEN

    def _known_path(self, p):
        """只允许访问库里登记过的路径，防止任意文件读取。"""
        try:
            with store()._lock:
                r = store().conn.execute(
                    "select 1 from files where path=? limit 1", (p,)).fetchone()
            return bool(r)
        except Exception:
            return False

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(paths.ROOT, "web", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html")
        if u.path == "/api/config":
            return self._send(200, json.dumps({"token": TOKEN, "port": PORT,
                                               "out": paths.OUT}, ensure_ascii=False))
        if not self._auth(q):
            return self._send(403, json.dumps({"ok": False, "msg": "token 无效"}))

        if u.path == "/api/state":
            return self._send(200, json.dumps(current_state(), ensure_ascii=False))

        if u.path == "/api/hits":
            tier = q.get("tier", [""])[0]
            tiers = [tier] if tier else ["adult", "edge", "suspect"]
            offset = int(q.get("offset", ["0"])[0] or 0)
            limit = min(200, int(q.get("limit", ["60"])[0] or 60))
            order = q.get("order", ["score"])[0]
            s = store()
            rows = s.hits(tiers, offset, limit, order)
            total = s.count_hits(tiers)
            out = []
            for path, t, reason, kind, size, sc, frames, extracted, err in rows:
                out.append({
                    "path": path, "name": os.path.basename(path),
                    "tier": t, "reason": reason, "kind": kind,
                    "size": size, "frames": frames,
                    "extracted": bool(extracted), "err": err or "",
                    "scores": json.loads(sc) if sc else {},
                })
            return self._send(200, json.dumps(
                {"ok": True, "total": total, "offset": offset, "items": out},
                ensure_ascii=False))

        if u.path in ("/thumb", "/preview"):
            p = unquote(q.get("p", [""])[0])
            if not p or not self._known_path(p):
                return self._send(404, json.dumps({"ok": False, "msg": "未知路径"}))
            try:
                if os.path.splitext(p)[1].lower() in scanner.VID_EXT:
                    raw = video_poster(p, 320 if u.path == "/thumb" else 900)
                elif u.path == "/thumb":
                    raw = make_thumb(p, 320)
                else:
                    raw = make_thumb(p, 1400)
                if raw is None:
                    return self._send(404, json.dumps({"ok": False, "msg": "无法生成预览"}))
                return self._send(200, raw, "image/jpeg")
            except Exception as e:
                return self._send(500, json.dumps(
                    {"ok": False, "msg": f"{type(e).__name__}: {e}"}, ensure_ascii=False))

        if u.path == "/api/plan":
            return self._plan(q)

        if u.path == "/api/export":
            return self._export(q)

        return self._send(404, json.dumps({"ok": False, "msg": "not found"}))

    def _plan(self, q):
        """搬运前算账：所选档位待搬运的数量和体积，以及目标盘剩余空间够不够。

        口径要点：
          · tiers 走与 /api/extract 同一套白名单（只算这次真要搬的档位），
            否则「算出来 30k、实际搬 2k」会让人以为漏搬了；
          · 剔除「配对视频也在清单里」的缩略图，与真正搬运的口径一致。
          · 这是只读预估，档位参数无效时保持宽容（回退三档），但回退后
            必须把实际参与计算的档位（tiers 字段）和是否回退（tiers_fallback）
            一并返回，前端和日志都能看出「按哪几档算的」。
        """
        tiers, fallback = normalize_tiers(q.get("tiers"))
        if fallback:
            log(f"预估档位按三档全开计算：{tier_names(tiers)}")
        s = store()
        rows = []
        with s._lock:
            qs = ",".join("?" * len(tiers))
            rows = s.conn.execute(
                f"select path,tier,size from files"
                f" where tier in ({qs}) and extracted=0", tuple(tiers)).fetchall()
        keep, mirror = extract_mod.drop_mirror_thumbs(rows)
        out = {t: {"n": 0, "bytes": 0} for t in tiers}
        for _p, t, sz in keep:
            if t in out:
                out[t]["n"] += 1
                out[t]["bytes"] += sz or 0
        need = sum(v["bytes"] for v in out.values())
        pend_all = pending_summary(s)
        hint = ""
        if not keep and pend_all["total"] == 0:
            hint = ("本次所选档位已经是 0 个待搬运，三档都搬过了。"
                    "想换个目录重新搬，先在命令行执行："
                    "tools\\extract_hits.py --reset --tiers "
                    + " ".join(tiers) + " --yes（只清标记，不动文件）")
        target = q.get("out", [""])[0]
        free = None
        if target:
            drv = os.path.splitdrive(os.path.abspath(target))[0].upper()
            for d in scanner.list_drives():
                if d["drive"].upper() == drv.replace(":", ""):
                    free = int(d["free_gb"] * 2 ** 30)
                    break
        return self._send(200, json.dumps({
            "ok": True, "by_tier": out, "tiers": tiers,
            "tiers_fallback": fallback,
            "pending": len(keep), "need_bytes": need,
            "pending_all": pend_all["total"],
            "pending_all_by_tier": pend_all["by_tier"],
            "hint": hint,
            "mirror_skipped": len(mirror),
            "target": target, "target_free": free,
            "enough": None if free is None else (free >= need),
        }, ensure_ascii=False))

    def _export(self, q):
        tier = q.get("tier", [""])[0]
        tiers = [tier] if tier else ["adult", "edge", "suspect"]
        s = store()
        rows = s.hits(tiers, 0, 10 ** 9, "path")
        buf = io.StringIO()
        buf.write("\ufeff")          # BOM，Excel 打开不乱码
        w = csv.writer(buf)
        w.writerow(["档位", "判定依据", "类型", "大小MB", "文件路径", "NSFW成人分",
                    "NSFW擦边分", "CLIP成人分", "CLIP擦边分", "画面版式"])
        label = {"adult": "成人向", "edge": "擦边", "suspect": "疑似"}
        for path, t, reason, kind, size, sc, frames, extracted, err in rows:
            d = json.loads(sc) if sc else {}

            def g(k):
                v = d.get(k)
                return "" if v is None else round(float(v), 3)
            w.writerow([label.get(t, t), reason, kind,
                        round((size or 0) / 2 ** 20, 2), path,
                        g("nsfw_adult"), g("nsfw_edge"),
                        g("clip_adult"), g("clip_edge"), d.get("stage1") or ""])
        raw = buf.getvalue().encode("utf-8")
        fn = f"hitlist-{time.strftime('%Y%m%d-%H%M')}.csv"
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{fn}"')
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:
            pass

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._auth(q):
            return self._send(403, json.dumps({"ok": False, "msg": "token 无效"}))
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            payload = {}
        if u.path == "/api/start":
            return self._send(200, json.dumps(start_run(payload), ensure_ascii=False))
        if u.path == "/api/stop":
            return self._send(200, json.dumps(stop_run(), ensure_ascii=False))
        if u.path == "/api/extract":
            return self._send(200, json.dumps(do_extract(payload), ensure_ascii=False))
        if u.path == "/api/mark":
            p = payload.get("path") or ""
            tier = payload.get("tier") or "none"
            if not p:
                return self._send(200, json.dumps({"ok": False, "msg": "缺少 path"}))
            store().mark_manual(p, tier, payload.get("note") or "web")
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        return self._send(404, json.dumps({"ok": False, "msg": "not found"}))


def main():
    paths.ensure_dirs()
    os.makedirs(THUMB_DIR, exist_ok=True)
    store()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}/?t={TOKEN}"
    print("=" * 62)
    print("  媒体提取器 已启动")
    print(f"  打开浏览器访问：{url}")
    print("  只监听本机 127.0.0.1，不对外网开放")
    print("=" * 62, flush=True)
    if not os.environ.get("MEDIA_NO_BROWSER"):
        threading.Thread(target=lambda: (time.sleep(0.8),
                                         webbrowser.open(url)), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
