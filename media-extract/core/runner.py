# -*- coding: utf-8 -*-
"""调度：扫描 -> 判定 -> 提取，支持断点续跑与实时进度。"""
import os
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageFile

# 半截的 JPEG（下载中断、磁盘坏块）默认会直接抛异常被跳过，
# 打开容错后能把能解的部分读出来照常判定，避免漏判。
ImageFile.LOAD_TRUNCATED_IMAGES = True

from . import extract, judge as judge_mod, paths, scanner, video
from .store import Store

IMAGE_OPEN_MAX = 12000 * 12000     # 超大图跳过，避免解爆内存
IMAGE_DRAFT_PX = 4000 * 4000       # 超过这个像素数先降采样再解码，压住内存尖峰
# Pillow 不认、但可能靠 ffmpeg 兜底解出来的格式
FFMPEG_FALLBACK_EXT = {".heic", ".heif", ".jxl"}


def _agg_video(frame_results):
    """视频聚合：任一帧命中即命中（宁可错杀），并记录最强证据。"""
    tiers = [f.get("tier", "none") for f in frame_results]
    best = {"nsfw_adult": 0.0, "nsfw_edge": 0.0,
            "clip_adult": 0.0, "clip_edge": 0.0}
    for f in frame_results:
        for k in best:
            v = f.get(k)
            if isinstance(v, (int, float)) and v > best[k]:
                best[k] = v
    if "adult" in tiers:
        tier, reason = "adult", "video_frame_adult"
    elif "edge" in tiers:
        tier, reason = "edge", "video_frame_edge"
    elif "suspect" in tiers:
        tier, reason = "suspect", "video_frame_suspect"
    else:
        tier, reason = "none", "video_clean"
    best["hit_frames"] = sum(1 for t in tiers if t != "none")
    best["total_frames"] = len(tiers)
    return tier, reason, best


class Runner:
    def __init__(self, out_root=None, mode="link", threads=4, log=None,
                 do_extract=True, workers=2):
        self.out_root = out_root or paths.OUT
        self.mode = mode
        self.do_extract = do_extract
        self.threads = threads
        self.workers = max(1, int(workers or 1))
        self.store = Store()
        self.judge = judge_mod.Judge(threads, self.workers)
        self.log = log or (lambda *a: None)
        self.stop_flag = threading.Event()
        self.state = {
            "running": False, "done": 0, "total": 0, "hits": 0,
            "errors": 0, "skipped": 0, "speed": 0.0,
            "started": 0.0, "current": "", "phase": "idle",
            "tiers": {"adult": 0, "edge": 0, "suspect": 0, "none": 0},
            "bytes_hit": 0,
        }
        self._lock = threading.Lock()

    # -- 单文件判定
    def _judge_one(self, path, kind):
        if kind == "image":
            try:
                if os.path.getsize(path) < judge_mod.MIN_BYTES:
                    return {"tier": "none", "reason": "tiny_file",
                            "scores": {}, "frames": 0}
                with Image.open(path) as im:
                    # 先看文件头里的像素数，别急着 load —— load() 会按原尺寸
                    # 一次性铺满内存，一张 1.4 亿像素的图就是 400+MB，
                    # 四个线程同时撞上就直接 bad allocation（实测 20 分钟 26 次）。
                    w, h = im.size
                    px = w * h
                    if px > IMAGE_OPEN_MAX:
                        return {"tier": "none", "reason": "too_large",
                                "scores": {}, "frames": 0}
                    if px > IMAGE_DRAFT_PX:
                        if (im.format or "").upper() == "JPEG":
                            # JPEG 可以让解码器直接吐小图，内存降一个数量级
                            im.draft("RGB", (1600, 1600))
                            im.load()
                            r = self.judge.judge_pil(im)
                        else:
                            # PNG/BMP 之类不支持 draft，交给 ffmpeg 解码成小图，
                            # Python 侧内存始终只有一张 1024 的小图
                            im2 = video.image_via_ffmpeg(path, 1024)
                            if im2 is None:
                                return {"tier": "none", "reason": "too_large",
                                        "scores": {}, "frames": 0,
                                        "err": "超大图且 ffmpeg 解码失败"}
                            r = self.judge.judge_pil(im2)
                    else:
                        im.draft("RGB", (1600, 1600))
                        im.load()
                        r = self.judge.judge_pil(im)
            except Exception as e:
                # 有些格式 Pillow 不认（HEIC/HEIF/JXL），先用 ffmpeg 兜一次；
                # 还是不行就明确记成「格式不支持」，不要在统计里无声消失。
                ext = os.path.splitext(path)[1].lower()
                if ext in FFMPEG_FALLBACK_EXT:
                    im2 = video.image_via_ffmpeg(path, 480)
                    if im2 is not None:
                        try:
                            r = self.judge.judge_pil(im2)
                            scores = {k: v for k, v in r.items()
                                      if isinstance(v, (int, float, str)) and k != "tier"}
                            return {"tier": r["tier"], "reason": r["reason"] + "+ffmpeg",
                                    "scores": scores, "frames": 1, "err": ""}
                        except Exception:
                            pass
                    return {"tier": "none", "reason": "format_unsupported",
                            "scores": {}, "frames": 0,
                            "err": f"{ext} 无法解码，需另外处理"}
                return {"tier": "none", "reason": "open_error",
                        "scores": {}, "frames": 0,
                        "err": f"{type(e).__name__}: {e}"}
            scores = {k: v for k, v in r.items()
                      if isinstance(v, (int, float, str)) and k != "tier"}
            return {"tier": r["tier"], "reason": r["reason"],
                    "scores": scores, "frames": 1, "err": ""}
        # 视频
        frames = video.extract_frames(path, n=12)
        if not frames:
            return {"tier": "none", "reason": "no_frames",
                    "scores": {}, "frames": 0, "err": "frame_extract_failed"}
        results = []
        for im in frames:
            try:
                results.append(self.judge.judge_pil(im))
            except Exception:
                continue
        if not results:
            return {"tier": "none", "reason": "frames_unjudgeable",
                    "scores": {}, "frames": len(frames), "err": ""}
        tier, reason, best = _agg_video(results)
        return {"tier": tier, "reason": reason, "scores": best,
                "frames": len(frames), "err": ""}

    # -- 落库与计数（主线程串行调用）
    def _commit(self, path, size, kind, r, skipped=False, mtime=0.0,
                already_extracted=False):
        self.state["current"] = path
        if not skipped:
            self.store.save(path, size, mtime, kind, r["tier"], r["reason"],
                            r["scores"], r["frames"], r.get("err", ""))
        t = r["tier"]
        with self._lock:
            self.state["done"] += 1
            if skipped:
                self.state["skipped"] += 1
            self.state["tiers"][t] = self.state["tiers"].get(t, 0) + 1
            if t != "none":
                if not skipped:
                    self.state["hits"] += 1
                    self.state["bytes_hit"] += size
            if r.get("err"):
                self.state["errors"] += 1
            el = time.time() - self.state["started"]
            self.state["speed"] = round(self.state["done"] / el, 1) if el > 1 else 0
        if t != "none" and not already_extracted:
            self._extract(path, t)

    # -- 主流程
    def run(self, roots, skip_paths=(), resume=True, limit=0, on_tick=None):
        with self._lock:
            self.state.update({
                "running": True, "done": 0, "total": 0, "hits": 0,
                "errors": 0, "skipped": 0, "speed": 0.0, "started": time.time(),
                "phase": "scanning",
                "tiers": {"adult": 0, "edge": 0, "suspect": 0, "none": 0},
                "bytes_hit": 0,
            })
        run_id = self.store.start_run(roots, self.mode)
        t0 = time.time()
        n = 0
        try:
            # 先枚举一遍拿总数（仅统计，不判定），让进度条有意义
            self.state["phase"] = "scanning"
            all_files = []
            for path, kind, size, mtime in scanner.walk(roots, skip_paths):
                all_files.append((path, kind, size, mtime))
                n_seen = len(all_files)
                if limit and n_seen >= limit:
                    break
                if n_seen % 500 == 0:
                    self.state["total"] = n_seen
                    self.state["current"] = os.path.dirname(path)
                if n_seen % 20000 == 0:
                    self.log(f"扫描中…已发现 {n_seen:,} 个媒体文件")
                if self.stop_flag.is_set():
                    self.state["phase"] = "stopped"
                    self.log(f"扫描被中止（已发现 {n_seen:,} 个）")
                    break
            self.state["total"] = len(all_files)
            if self.stop_flag.is_set():
                self.state["phase"] = "stopped"
            else:
                self.log(f"扫描完成：{len(all_files):,} 个媒体文件")

            self.state["phase"] = "judging" if not self.stop_flag.is_set() else "stopped"
            if not self.stop_flag.is_set():
                n = self._judge_loop(all_files, resume, on_tick)
        except Exception:
            self.log("运行异常：\n" + traceback.format_exc())
            self.state["phase"] = "error"
        finally:
            with self._lock:
                self.state["running"] = False
                if self.state["phase"] not in ("stopped", "error"):
                    self.state["phase"] = "done"
            stats = {"done": self.state["done"], "hits": self.state["hits"],
                     "elapsed": round(time.time() - t0, 1)}
            self.store.finish_run(run_id, stats)
            self.log(f"结束：判定 {stats['done']:,} 个，命中 {stats['hits']:,} 个，"
                     f"用时 {stats['elapsed']:.0f} 秒")
        return self.snapshot()

    def _judge_loop(self, all_files, resume, on_tick):
        """滑动窗口并行判定。

        解码/推理分给工作线程，落库与搬运仍在主线程串行，
        保证状态计数、SQLite 写入、文件搬运都不竞争。
        all_files: [(path, kind, size, mtime)]
        返回处理条数。
        """
        window = max(1, self.workers) * 3
        pool = ThreadPoolExecutor(max_workers=max(1, self.workers))
        inflight = deque()
        idx = 0
        n = 0
        total_files = len(all_files)
        try:
            while idx < total_files or inflight:
                if self.stop_flag.is_set():
                    self.state["phase"] = "stopped"
                    break
                # 填充窗口
                while idx < total_files and len(inflight) < window:
                    path, kind, size, mtime = all_files[idx]
                    idx += 1
                    prev = self.store.judged(path) if resume else None
                    if prev and prev[0]:
                        self._commit(path, size, kind, {
                            "tier": prev[0], "reason": "skipped",
                            "scores": {}, "frames": prev[2] or 0, "err": ""},
                            skipped=True, mtime=mtime,
                            already_extracted=bool(prev[4]))
                        continue
                    inflight.append((pool.submit(self._judge_one, path, kind),
                                     path, size, mtime, kind))
                if not inflight:
                    continue
                fut, path, size, mtime, kind = inflight.popleft()
                try:
                    r = fut.result()
                except Exception as e:
                    r = {"tier": "none", "reason": "worker_error", "scores": {},
                         "frames": 0, "err": f"{type(e).__name__}: {e}"}
                n += 1
                self._commit(path, size, kind, r, mtime=mtime)
                if on_tick and n % 20 == 0:
                    on_tick(self.snapshot())
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return n

    def run_items(self, items, on_tick=None, title="重判失败项"):
        """对给定清单直接判定，不枚举目录。

        用于「把上次判定失败的文件重跑一遍」——失败记录已被清掉，
        所以这里 resume=False，无条件重新判定。
        items: [(path, kind, size, mtime)]
        """
        with self._lock:
            self.state.update({
                "running": True, "done": 0, "total": len(items), "hits": 0,
                "errors": 0, "skipped": 0, "speed": 0.0, "started": time.time(),
                "phase": "judging",
                "tiers": {"adult": 0, "edge": 0, "suspect": 0, "none": 0},
                "bytes_hit": 0,
            })
        run_id = self.store.start_run([title], self.mode)
        t0 = time.time()
        try:
            self.log(f"开始重判 {len(items):,} 个文件")
            self._judge_loop(items, resume=False, on_tick=on_tick)
        except Exception:
            self.log("重判异常：\n" + traceback.format_exc())
            self.state["phase"] = "error"
        finally:
            with self._lock:
                self.state["running"] = False
                if self.state["phase"] not in ("stopped", "error"):
                    self.state["phase"] = "done"
            stats = {"done": self.state["done"], "hits": self.state["hits"],
                     "elapsed": round(time.time() - t0, 1)}
            self.store.finish_run(run_id, stats)
            self.log(f"重判结束：{stats['done']:,} 个，命中 {stats['hits']:,} 个，"
                     f"用时 {stats['elapsed']:.0f} 秒")
        return self.snapshot()

    def _extract(self, path, tier):
        if not self.do_extract:
            return
        try:
            dst, how = extract.place(path, self.out_root, tier, self.mode)
            if dst:
                self.store.mark_extracted(path, True)
            if self.mode == "move" and "moved" not in str(how):
                self.log(f"剪切未完成（保留源文件）：{path} -> {how}")
        except Exception as e:
            self.log(f"提取失败 {path}: {type(e).__name__}: {e}")

    # -- 外部接口
    def snapshot(self):
        with self._lock:
            return dict(self.state)

    def stop(self):
        self.stop_flag.set()

    def retier(self):
        """改规则后只重算档位，不重跑模型（预留）。"""
        pass
