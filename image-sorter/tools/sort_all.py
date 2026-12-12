# -*- coding: utf-8 -*-
"""
全量细致分类（离线、可中断续跑、多进程）。

设计要点：
  - SQLite 缓存每个文件的全部中间结果，跑一半断电也能续，不会重算
  - 多进程：每个进程只加载一次模型
  - 只读原图：分类结果写到独立目录，原图不动
  - 分批提交，随时可 Ctrl+C

用法：
  python sort_all.py --plan-only                 # 只算分类方案，不建目录
  python sort_all.py                             # 分类 + 建硬链接视图
  python sort_all.py --limit 500                 # 先小规模验证
  python sort_all.py --workers 3 --threads 4
"""
import os
import sys
import csv
import json
import time
import math
import sqlite3
import argparse
import collections
import multiprocessing as mp
import threading

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

# 防解压炸弹：超大图先降采样，避免单个文件把 worker 撑爆
Image.MAX_IMAGE_PIXELS = 120_000_000
PIXEL_CAP = 40_000_000

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BASE = r"D:\image-sorter"
DB = os.path.join(BASE, "index.db")
CAND = os.path.join(BASE, "report", "candidates.csv")
OUT = os.path.join(BASE, "分类结果")
SKIP_SOURCES = {"微信视频缩略图", "其他"}
# 只处理用户自己的图片，软件安装资源/我的项目产物一律排除
EXCLUDE_SUBSTR = ("\\qq-video-collector\\", "\\image-sorter\\", "\\arcgis",
                  "\\tencent\\qq\\qqapp\\", "\\appdata\\", "\\cad2014\\",
                  "\\crystaldiskinfo", "\\xnviewmp", "\\_backup",
                  "\\__macosx\\",
                  # QQ 程序自带资源（系统表情包/在线状态图标/视频缩略图/频道数据/
                  # 自定义表情缓存/网页缓存），不是用户的图片。实测共 2225 张。
                  "\\客户端本地数据目录\\emoji\\", "\\客户端本地数据目录\\onlinestatus\\",
                  "\\客户端本地数据目录\\video\\", "\\qqguild\\客户端本地数据目录\\",
                  "\\all users\\qq\\misc\\", "\\appwebcache\\",
                  "\\tencent files\\753151208\\video\\",
                  "\\tencent files\\[QQ号已脱敏]\\video\\")

ADULT_THRESH = 0.60
ADULT_ANIME_THRESH = 0.75
EDGE_THRESH = 0.60
EDGE_ANIME_THRESH = 0.75
FACE_THRESH = 0.80
CONF_MIN = 0.30

# ---------------- CLIP 内容分类（英文提示词，原版 CLIP 分词器只认英文）
CONTENT_PROMPTS = {
    "anime_single": ["an anime illustration of one character",
                     "a single anime girl portrait",
                     "one anime character standing alone"],
    "anime_multi": ["an anime illustration of several characters",
                    "a group of anime characters",
                    "two or more anime girls together"],
    "anime_scene": ["an anime landscape background",
                    "an anime scenery illustration with no characters",
                    "an anime style room or city view"],
    "photo_single": ["a photograph of one person",
                     "a portrait photograph of a real person",
                     "a selfie of a single person"],
    "photo_multi": ["a photograph of several people together",
                    "a group photo of real people"],
    "photo_nature": ["a photograph of nature scenery or landscape",
                     "a photo of sky, mountains or water"],
    "photo_animal": ["a photograph of an animal or pet"],
    "photo_food": ["a photograph of food or a meal"],
    "photo_object": ["a photograph of an object, product or vehicle"],
    "sticker": ["a sticker or meme picture with text",
                "an emoji style cartoon face",
                "a funny meme image with caption"],
    "screenshot": ["a screenshot of a phone or computer interface",
                   "a screenshot of a chat conversation"],
    "document": ["a scanned document, form or receipt",
                 "a photo of a printed page with text and tables"],
    "icon": ["an icon or logo on a plain background",
             "a flat design symbol or app icon"],
}

CAT_NAME = {
    "anime_single": "01_二次元_单人",
    "anime_multi": "02_二次元_多人",
    "anime_scene": "03_二次元_场景",
    "photo_single": "05_真人_单人",
    "photo_multi": "06_真人_多人",
    "photo_nature": "12_风景动物食物",
    "photo_animal": "12_风景动物食物",
    "photo_food": "12_风景动物食物",
    "photo_object": "12_风景动物食物",
    "sticker": "08_表情包_梗图",
    "screenshot": "09_截图_界面",
    "document": "10_文档_票据",
    "icon": "11_图标_素材",
}

ALL_CATS = ["01_二次元_单人", "02_二次元_多人", "03_二次元_场景", "04_二次元_其它",
            "05_真人_单人", "06_真人_多人", "07_真人_其他",
            "08_表情包_梗图", "09_截图_界面", "10_文档_票据", "11_图标_素材",
            "12_风景动物食物", "90_成人向",
            "96_疑似重复", "97_重复图", "98_损坏", "99_无法识别", "00_待人工"]


# ============================================================ 数据库
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    path TEXT PRIMARY KEY,
    size INTEGER, mtime INTEGER, ext TEXT, source TEXT,
    w INTEGER, h INTEGER, alpha INTEGER,
    phash TEXT,
    face_n INTEGER, face_score REAL,
    style TEXT,
    photo_json TEXT, anime_json TEXT,
    clip_top TEXT, clip_prob REAL, clip_json TEXT,
    adult INTEGER, edge INTEGER,
    cat TEXT, conf REAL,
    err TEXT, ts REAL
);
CREATE INDEX IF NOT EXISTS idx_cat ON files(cat);
CREATE INDEX IF NOT EXISTS idx_phash ON files(phash);
"""


def db_open():
    conn = sqlite3.connect(DB, timeout=30)
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    return conn


# ============================================================ 感知哈希
_DCT = None


def _dct_matrix(n=32):
    c = np.zeros((n, n))
    for k in range(n):
        a = (1.0 / n) ** 0.5 if k == 0 else (2.0 / n) ** 0.5
        for x in range(n):
            c[k, x] = a * math.cos(math.pi * (2 * x + 1) * k / (2 * n))
    return c


def phash_of(im):
    global _DCT
    if _DCT is None:
        _DCT = _dct_matrix(32)
    g = im.convert("L").resize((32, 32), Image.BILINEAR)
    a = np.asarray(g, dtype=np.float32)
    d = _DCT @ a @ _DCT.T
    low = d[:8, :8].flatten()
    med = np.median(low[1:])
    val = 0
    for b in (low > med).astype(np.uint8):
        val = (val << 1) | int(b)
    return f"{val:016x}"


# ============================================================ 单图处理
_W = None  # worker 内的模型句柄


def _init_worker(threads):
    """每个子进程初始化一次模型。"""
    global _W
    from rating import Rater
    from clip_zero_shot import Clip, ORT_FP32
    _W = {"rater": Rater(threads), "clip": Clip(threads, ORT_FP32),
          "prompt_keys": list(CONTENT_PROMPTS.keys())}


def _process(item):
    """item = (path, size, mtime, ext, source)。返回 dict，不抛异常。"""
    path, size, mtime, ext, source = item
    rec = {"path": path, "size": size, "mtime": mtime, "ext": ext, "source": source,
           "w": 0, "h": 0, "alpha": 0, "phash": "", "face_n": 0, "face_score": 0.0,
           "style": "", "photo_json": "", "anime_json": "",
           "clip_top": "", "clip_prob": 0.0, "clip_json": "",
           "adult": 0, "edge": 0, "cat": "", "conf": 0.0, "err": ""}
    try:
        with Image.open(path) as im0:
            rec["w"], rec["h"] = im0.size          # 原尺寸（draft 之前取）
            # 关键省内存：JPEG 在解码阶段就按 1/2、1/4 降采样，
            # 几千万像素的大图不会先整张铺满内存再缩
            try:
                im0.draft("RGB", (1600, 1600))
            except Exception:
                pass
            alpha = (im0.mode in ("RGBA", "LA", "PA")
                     or "transparency" in (im0.info or {}))
            im = ImageOps.exif_transpose(im0)
            # 模型最大只吃 640，统一降到 1600 以内再送
            if max(im.size) > 1600:
                im.thumbnail((1600, 1600), Image.BILINEAR)
            im = im.convert("RGB")
            rec["alpha"] = 1 if alpha else 0

            rater = _W["rater"]
            pp, pdet = rater.rate_photo(im)
            ap, adet = rater.rate_anime(im)
            rec["photo_json"] = json.dumps({k: round(v, 4) for k, v in pp.items()})
            rec["anime_json"] = json.dumps({k: round(v, 4) for k, v in ap.items()})

            style = "anime" if pdet == "drawings" else "photo"
            try:
                fn, fs = rater.face().count(im)
                rec["face_n"], rec["face_score"] = fn, round(fs, 2)
                if fs >= FACE_THRESH:
                    style = "photo"
            except Exception:
                pass
            rec["style"] = style

            # CLIP 内容分类
            clip = _W["clip"]
            emb = clip.embed_pil(im)[0]
            keys = _W["prompt_keys"]
            scores = []
            for k in keys:
                tv = clip.text_embeds(CONTENT_PROMPTS[k]).mean(axis=0)
                tv = tv / np.linalg.norm(tv)
                scores.append(float(emb @ tv))
            scores = np.array(scores)
            e = np.exp(scores * 100 - (scores * 100).max())
            probs = e / e.sum()
            bi = int(probs.argmax())
            rec["clip_top"] = keys[bi]
            rec["clip_prob"] = round(float(probs[bi]), 4)
            rec["clip_json"] = json.dumps({k: round(float(p), 4) for k, p in zip(keys, probs)})

            rec["phash"] = phash_of(im)

            rec["adult"], rec["edge"] = _adult_rule(pp, ap, style, rec["clip_top"])
            # 标记 ViT 是否塌缩，供 _fuse 判断该不该采信 style
            rec["sat"] = int(_saturated(pp))

            cat, conf = _fuse(rec)
            rec["cat"], rec["conf"] = cat, conf
    except UnidentifiedImageError as e:
        # 常见于 __MACOSX/._xxx.png 这类 AppleDouble 存根，写着 .png 其实不是图片
        rec["cat"] = "99_无法识别"
        rec["err"] = f"{type(e).__name__}: {e}"[:160]
    except Exception as e:
        rec["cat"] = "98_损坏"
        rec["err"] = f"{type(e).__name__}: {e}"[:160]
    rec["ts"] = time.time()
    return rec


def _saturated(p):
    """判断一次 softmax 是否整体塌缩：一类接近 1，其余全部接近 0。

    实测证据（3377 张真实图）：ViT 对白底扫描件输出
    drawings=0.000 hentai=1.000 neutral=0.000 porn=0.000 sexy=0.000，
    动漫评分模型对表情包输出 safe=0.000 r15=0.001 r18=0.999。
    这类输出是推理失败，不是识别到内容，必须排除。
    """
    if not p:
        return False
    vs = sorted(p.values(), reverse=True)
    return len(vs) > 1 and vs[0] >= 0.95 and vs[1] <= 0.015


def _adult_rule(pp, ap, style, clip_top):
    """成人向 / 边缘判定。返回 (adult, edge) 的 0/1。

    全库统计：porn>=0.6 的记录为 0 条，而 hentai>=0.95 的有 142 条且 porn 全为 0
    —— 说明 porn 通道不误报，是可靠的正向门；hentai 通道会凭空饱和。

    因此规则统一为「必须有 porn 实质证据」，并把塌缩输出一律排除；
    动漫向额外允许一条 hentai 通道，但要求 porn 有实质值兜底。
    """
    porn = pp.get("porn", 0.0)
    hentai = pp.get("hentai", 0.0)
    sat_p = _saturated(pp)
    sat_a = _saturated(ap)

    ui_like = clip_top in ("screenshot", "document", "sticker", "icon")
    floor = 0.85 if ui_like else ADULT_THRESH

    if not sat_p and porn >= floor:
        adult = True
    elif style == "anime" and not sat_p and not sat_a:
        adult = (hentai >= 0.85 and porn >= 0.10 and ap.get("r18", 0.0) >= 0.75)
    else:
        adult = False

    if not sat_p and pp.get("sexy", 0.0) >= EDGE_THRESH:
        edge = True
    elif style == "anime" and not sat_a and ap.get("r15", 0.0) >= EDGE_ANIME_THRESH:
        edge = True
    else:
        edge = False
    return int(adult), int(edge)


def _fuse(rec):
    """规则融合：成人向优先，其次按画风 + CLIP 内容 + 版式规则。"""
    if rec["adult"]:
        return "90_成人向", 1.0
    top, p = rec["clip_top"], rec["clip_prob"]
    w, h = rec["w"], rec["h"]
    long_side = max(w, h) if w and h else 0

    # 透明底小图 / 极小图 -> 素材
    if rec["alpha"] and long_side <= 800:
        return "11_图标_素材", 0.9
    if long_side and long_side <= 200 and top in ("icon", "sticker"):
        return "11_图标_素材", 0.8

    # 版式类优先于画风判断：截图/文档是"这是什么东西"，与画风无关。
    # 实测踩坑：土地利用规划图、彩色表单这类图会被 ViT 判成 drawings，
    # 走进 anime 分支后 clip_top=screenshot 无处可去，最终兜底成 04_二次元_其它
    # （3,350 张，含大量报批图、工程图）。这里先按版式收走。
    if top in ("screenshot", "document") and p >= 0.60:
        return CAT_NAME[top], p

    if rec["style"] == "anime":
        if top in ("anime_single", "anime_multi", "anime_scene"):
            return CAT_NAME[top], p
        if top == "sticker":
            return "08_表情包_梗图", p
        return "04_二次元_其它", max(p, 0.35)
    else:
        # style 判成 photo，但 CLIP 明确说是二次元 —— 两者冲突。
        # 实测根因：ViT 对大量二次元图输出**塌缩**概率
        # （sexy 或 hentai ≈ 0.999x，其余精确 0.0000），
        # style = "anime" if pdet=="drawings" else "photo" 就被塌缩的 top 带偏；
        # 人脸检测一旦达标又会强制改回 photo。两个信号都不该压过 CLIP 的细分类。
        # 处理：CLIP 把握大时改判二次元；中等把握交人工；很弱就维持原判。
        if top in ("anime_single", "anime_multi", "anime_scene"):
            if p >= 0.75 or (rec.get("sat") and p >= 0.60):
                return CAT_NAME[top], round(p * 0.9, 3)
            if p >= 0.45:
                return "00_待人工", p
            # 把握很弱：不在这里下结论，落回常规流程（含 CONF_MIN 兜底）
        if top in ("screenshot", "document"):
            return CAT_NAME[top], p
        if top in ("photo_single", "photo_multi"):
            # 人脸数与 CLIP 交叉校验：检不出脸但说是单人照，降级到「其他」
            if rec["face_n"] == 0 and p < 0.55:
                return "00_待人工", p
            return CAT_NAME[top], p
        if top in ("photo_nature", "photo_animal", "photo_food", "photo_object", "icon", "sticker"):
            return CAT_NAME[top], p
        if p < CONF_MIN:
            return "00_待人工", p
        return "07_真人_其他", p


# ============================================================ 主流程
def load_todo(limit=0, sources=None):
    rows = []
    with open(CAND, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["source"] in SKIP_SOURCES:
                continue
            low = r["path"].lower()
            if any(s in low for s in EXCLUDE_SUBSTR):
                continue
            if sources and r["source"] not in sources:
                continue
            if r["ext"].lower() in (".psd", ".svg"):
                continue
            rows.append((r["path"], int(r["size"]), int(r["mtime"]),
                         r["ext"].lower(), r["source"]))
    if limit:
        rows = rows[:limit]
    return rows


def filter_done(conn, todo):
    done = {}
    for p, s, m in conn.execute("SELECT path,size,mtime FROM files"):
        done[p] = (s, m)
    out = [t for t in todo if done.get(t[0]) != (t[1], t[2])]
    return out, len(todo) - len(out)


STALL_SEC = 600          # 多久没有新结果就判定卡死（秒）
STALL_FLOOR = 120        # 收紧后的下限，避免误判导致频繁重启
MAX_RESTARTS = 5         # 最多自动恢复几次，超过就隔离一段继续
QUARANTINE_N = 300       # 卡死时一次隔离多少张，保证一定能往前走
CHUNK_NOTE = 100
# 每个 worker 处理多少张后换新进程。原值 300 实测每 172 秒两个 worker
# 同时重建一次、空转约 20 秒（要重新加载 923MB 模型），白扔约 10% 吞吐。
# 内存采样 200 秒内稳定在 2.06~2.11GB 无上升趋势，说明没有泄漏，
# 因此放宽到 1500（约每 14 分钟重建一次，损失降到 2%），
# 仍由看门狗 + 启动自愈兜底。可用 QQVC_MAX_TASKS 覆盖。
MAX_TASKS_PER_CHILD = int(os.environ.get("QQVC_MAX_TASKS", "1500"))


def _skip_rows(chunk, cols, reason):
    """构造"跳过"记录，保证一定往前走，绝不原地打转。"""
    out = []
    for t in chunk:
        rec = {"path": t[0], "size": t[1], "mtime": t[2], "ext": t[3], "source": t[4],
               "w": 0, "h": 0, "alpha": 0, "phash": "", "face_n": 0, "face_score": 0.0,
               "style": "", "photo_json": "", "anime_json": "",
               "clip_top": "", "clip_prob": 0.0, "clip_json": "",
               "adult": 0, "edge": 0, "cat": "00_待人工", "conf": 0.0,
               "err": reason, "ts": time.time()}
        out.append([rec[c] for c in cols])
    return out


def run(workers, threads, limit):
    todo = load_todo(limit)
    conn = db_open()
    # 上次因内存/模型加载失败而误判为损坏的，删掉重算（自愈）
    cur = conn.execute(
        "DELETE FROM files WHERE cat='98_损坏' AND (err LIKE '%Memory%' "
        "OR err LIKE '%allocation%' OR err LIKE '%Load model%' "
        "OR err LIKE '%RUNTIME_EXCEPTION%')")
    if cur.rowcount:
        conn.commit()
        print(f"清理上次内存失败记录 {cur.rowcount:,} 条，将重新计算", flush=True)
    todo, skipped = filter_done(conn, todo)
    total = len(todo)
    print(f"总任务 {len(todo)+skipped:,}，已完成 {skipped:,}，本次待处理 {total:,}", flush=True)
    if not todo:
        return conn

    cols = ["path", "size", "mtime", "ext", "source", "w", "h", "alpha", "phash",
            "face_n", "face_score", "style", "photo_json", "anime_json",
            "clip_top", "clip_prob", "clip_json", "adult", "edge", "cat", "conf", "err", "ts"]
    sql = f"INSERT OR REPLACE INTO files({','.join(cols)}) VALUES({','.join('?'*len(cols))})"

    t0 = time.time()
    done = 0
    left = list(todo)
    restarts = 0
    stall_sec = STALL_SEC

    while left:
        state = {"last": time.time()}
        stop = threading.Event()
        pool = mp.Pool(workers, initializer=_init_worker, initargs=(threads,),
                       maxtasksperchild=MAX_TASKS_PER_CHILD)

        def watchdog(pool=pool, stop=stop, state=state, stall_sec=stall_sec):
            tick = min(10, max(1, stall_sec // 4))   # 轮询间隔随超时自适应
            while not stop.wait(tick):
                if time.time() - state["last"] > stall_sec:
                    print(f"\n  [看门狗] 已 {stall_sec} 秒没有新结果，强制重启进程池", flush=True)
                    try:
                        pool.terminate()
                    except Exception:
                        pass
                    return

        w = threading.Thread(target=watchdog, daemon=True)
        w.start()

        got = set()
        batch = []
        try:
            for rec in pool.imap_unordered(_process, left, chunksize=4):
                state["last"] = time.time()
                got.add(rec["path"])
                batch.append([rec[c] for c in cols])
                done += 1
                if len(batch) >= CHUNK_NOTE:
                    conn.executemany(sql, batch)
                    conn.commit()
                    batch.clear()
                if done % 200 == 0:
                    el = time.time() - t0
                    rate = done / el if el else 0
                    rem = (total - done) / rate / 60 if rate else 0
                    print(f"  {done:,}/{total:,}  {rate*60:.0f} 张/分  "
                          f"剩余约 {rem:.0f} 分钟", flush=True)
        except Exception as e:
            print(f"\n  [进程池异常] {type(e).__name__}: {e}", flush=True)
        finally:
            stop.set()
            if batch:
                try:
                    conn.executemany(sql, batch)
                    conn.commit()
                except Exception:
                    pass
            try:
                pool.terminate()
                pool.join()
            except Exception:
                pass

        left = [t for t in left if t[0] not in got]
        if not left:
            break

        restarts += 1
        if restarts > MAX_RESTARTS:
            # 只放弃一个有界窗口，绝不把剩下的几万张一次性废掉：
            # 坏文件通常是极少数，牺牲一小段换取确定的前进，代价可控。
            window = left[:QUARANTINE_N]
            rows = _skip_rows(window, cols, "stall: 反复卡死已跳过")
            conn.executemany(sql, rows)
            conn.commit()
            print(f"\n  [隔离] 连续 {MAX_RESTARTS} 次卡死，先跳过 {len(window):,} 张"
                  f"（标记为待人工），剩余 {len(left)-len(window):,} 张继续跑", flush=True)
            left = left[QUARANTINE_N:]
            restarts = 0
            stall_sec = STALL_SEC
            continue

        stall_sec = max(STALL_FLOOR, stall_sec // 2)   # 逐次收紧
        # 恢复前把 WAL 落盘。这里必须容错：连接可能仍持有锁，
        # 一旦这里抛异常，看门狗恢复路径自己就崩了（实测踩到过）
        try:
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as e:
            print(f"  [提示] WAL 落盘跳过（{type(e).__name__}），不影响续跑", flush=True)
        print(f"  [恢复] 还剩 {len(left):,} 张，重建进程池继续"
              f"（第 {restarts} 次恢复，看门狗收紧到 {stall_sec}s）", flush=True)

    el = time.time() - t0
    print(f"本轮完成 {done:,} 张，用时 {el/60:.1f} 分钟", flush=True)
    return conn


def mark_dups(conn):
    """调用独立去重模块（三层判定：SHA1 / 感知+像素复核 / 文档类只认 SHA1）。"""
    try:
        import dedup
    except ImportError:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import dedup
    return dedup.run_dedup(conn)


def export_plan(conn):
    p = os.path.join(BASE, "plan.csv")
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["类别", "路径", "来源", "画风", "人脸数", "CLIP判定", "置信度", "成人向", "边缘", "错误"])
        for r in conn.execute("SELECT cat,path,source,style,face_n,clip_top,conf,adult,edge,err "
                              "FROM files ORDER BY cat, path"):
            w.writerow(r)
    print(f"方案清单 {p}")


def build_shadow(conn, copy_cross=False):
    """按类别建视图。原图一律不动。

    - 同盘：os.link 硬链接，零字节开销，删链接不影响原图
    - 跨盘：硬链接在文件系统层面就不可能，默认只写清单文件，不复制
      （26.7GB 复制一份没有意义，等真正归档时再一次性移动）
    - dup_kind='dup'     只进 97_重复图，不再进原类别
    - dup_kind='suspect' 照常进原类别，并额外挂到 96_疑似重复 供人工核对
    """
    out_vol = os.path.splitdrive(os.path.abspath(OUT))[0].upper()
    rows = conn.execute(
        "SELECT path,cat,dup_kind FROM files "
        "WHERE cat!='' AND cat!='98_损坏' ORDER BY cat, path").fetchall()

    ok = copied = skipped_vol = 0
    extra = 0
    lists = collections.defaultdict(list)

    def put(i, path, cat):
        nonlocal ok, copied, skipped_vol, extra
        src_vol = os.path.splitdrive(os.path.abspath(path))[0].upper()
        if src_vol != out_vol and not copy_cross:
            lists[cat].append(path)
            skipped_vol += 1
            return
        d = os.path.join(OUT, cat)
        try:
            os.makedirs(d, exist_ok=True)
            dst = os.path.join(d, f"{i:06d}_{os.path.basename(path)}")
            if os.path.exists(dst):
                ok += 1
                return
            os.link(path, dst)
            ok += 1
        except OSError:
            try:
                import shutil
                shutil.copy2(path, dst)
                copied += 1
                extra += os.path.getsize(dst)
            except OSError:
                lists[cat].append(path)

    for i, (path, cat, kind) in enumerate(rows):
        if kind == "dup":
            put(i, path, "97_重复图")
        elif kind == "suspect":
            put(i, path, cat)
            put(i, path, "96_疑似重复")
        else:
            put(i, path, cat)

    # 跨盘的文件在每个类别目录里留一份清单，方便核对与后续归档
    for cat, ps in lists.items():
        d = os.path.join(OUT, cat)
        try:
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "_清单.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(ps))
        except OSError:
            pass

    print(f"硬链接 {ok:,} 个，复制 {copied:,} 个（额外 {extra/2**20:.0f} MB），"
          f"跨盘仅登记清单 {skipped_vol:,} 个")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--plan-only", action="store_true")
    ap.add_argument("--no-shadow", action="store_true")
    ap.add_argument("--log", default="", help="把日志写进文件（pythonw 无 stdout 时必须用）")
    args = ap.parse_args()

    # pythonw 下没有 stdout/stderr，所有输出都自己落盘，避免第一句 print 就崩
    if args.log:
        lf = open(args.log, "a", encoding="utf-8", buffering=1)

        class _Tee:
            def write(self, s):
                lf.write(s)
                return len(s)

            def flush(self):
                lf.flush()

            def isatty(self):
                return False

        sys.stdout = _Tee()
        sys.stderr = _Tee()

    try:
        conn = run(args.workers, args.threads, args.limit)
        if not args.limit:
            mark_dups(conn)
        export_plan(conn)
        if not args.plan_only and not args.no_shadow and not args.limit:
            build_shadow(conn)

        print("\n--- 类别分布 ---")
        total = 0
        for cat, n in conn.execute("SELECT cat, COUNT(*) FROM files GROUP BY cat ORDER BY cat"):
            total += n
            print(f"  {cat:16s} {n:>7,}")
        print(f"  {'合计':16s} {total:>7,}")
        print("\n全部完成")
    except Exception:
        import traceback
        print("\n[FAILED]\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
