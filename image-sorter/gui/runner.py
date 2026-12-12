# -*- coding: utf-8 -*-
"""分类执行器：给 GUI 用的封装，复用 tools/ 里已验证的模型与判定逻辑。

设计要点：
- 父进程独占数据库写入；子进程只做推理，避免 SQLite 多进程写冲突。
- 看门狗：连续 N 秒没有新结果就重建进程池，从数据库断点续跑。
- 模型路径在子进程初始化时注入，保证打包后不依赖硬编码的绝对路径。
"""
import os
import sys
import time
import threading
import multiprocessing as mp

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

STALL_SEC = 600
STALL_FLOOR = 120
MAX_RESTARTS = 5
QUARANTINE_N = 300
CHUNK_NOTE = 100


def apply_model_paths(models_dir):
    """把三个模型模块里的路径常量指到实际目录（打包后目录会变）。"""
    import rating
    import clip_zero_shot
    import faces

    nsfw = os.path.join(models_dir, "nsfw")
    clip = os.path.join(models_dir, "clip-b32")
    rating.MODELS = models_dir
    rating.ANIME_ONNX = os.path.join(nsfw, "anime_rating.onnx")
    rating.ANIME_META = os.path.join(nsfw, "meta.json")
    rating.PHOTO_DIR = nsfw
    rating.PHOTO_ONNX = os.path.join(nsfw, "model.onnx")
    rating.PHOTO_CFG = os.path.join(nsfw, "config.json")
    rating.PHOTO_PP = os.path.join(nsfw, "preprocessor_config.json")

    clip_zero_shot.MODEL_DIR = clip
    clip_zero_shot.ORT_FP32 = os.path.join(clip, "model.onnx")
    clip_zero_shot.ORT_FILE = os.path.join(clip, "model_quantized.onnx")
    clip_zero_shot.TOK_FILE = os.path.join(clip, "tokenizer.json")

    faces.MODEL = os.path.join(models_dir, "yunet.onnx")


def _child_init(threads, models_dir):
    apply_model_paths(models_dir)
    import sort_all
    sort_all._init_worker(threads)


def _child_run(item):
    import sort_all
    return sort_all._process(item)


def auto_config():
    """按物理核数和可用内存给出保守的并发建议。

    实测：6 物理核时 2 workers x 3 threads 最稳；每 worker 峰值约 1.5GB。
    """
    try:
        import psutil
        phys = psutil.cpu_count(logical=False) or 2
        avail = psutil.virtual_memory().available / 2 ** 30
    except Exception:
        phys, avail = 4, 4.0
    threads = 3
    by_cpu = max(1, phys // threads)
    by_mem = max(1, int(avail // 1.6))
    workers = max(1, min(by_cpu, by_mem, 4))
    return workers, threads


class Classifier:
    def __init__(self, db_path, cand_csv, models_dir, workers, threads,
                 on_log=None, on_progress=None, on_result=None):
        self.db_path = db_path
        self.cand_csv = cand_csv
        self.models_dir = models_dir
        self.workers = workers
        self.threads = threads
        self.on_log = on_log or (lambda s: None)
        self.on_progress = on_progress or (lambda *a: None)
        self.on_result = on_result or (lambda r: None)
        self._stop = threading.Event()
        self.total = 0
        self.done = 0
        self.rate = 0.0
        self.error = None

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------------
    def prepare(self):
        """注入路径并载入待办清单，返回（总任务, 已完成, 本次待处理）。"""
        import sort_all
        apply_model_paths(self.models_dir)
        sort_all.DB = self.db_path
        sort_all.CAND = self.cand_csv
        sort_all.OUT = os.path.join(os.path.dirname(self.db_path), "分类结果")

        conn = sort_all.db_open()
        # 上次因内存/模型加载失败被误判为损坏的，删掉重算
        cur = conn.execute(
            "DELETE FROM files WHERE cat='98_损坏' AND (err LIKE '%Memory%' "
            "OR err LIKE '%allocation%' OR err LIKE '%Load model%' "
            "OR err LIKE '%RUNTIME_EXCEPTION%')")
        if cur.rowcount:
            conn.commit()
            self.on_log(f"清理上次内存失败记录 {cur.rowcount} 条，将重新计算")

        todo = sort_all.load_todo()
        todo, skipped = sort_all.filter_done(conn, todo)
        conn.close()
        self.total = len(todo)
        return len(todo) + skipped, skipped, len(todo)

    # ------------------------------------------------------------------
    def run_blocking(self):
        """在调用线程里跑完（GUI 会用子线程调它）。"""
        import sort_all
        import sqlite3

        conn = sqlite3.connect(self.db_path, timeout=30)
        cols = ["path", "size", "mtime", "ext", "source", "w", "h", "alpha", "phash",
                "face_n", "face_score", "style", "photo_json", "anime_json",
                "clip_top", "clip_prob", "clip_json", "adult", "edge", "cat", "conf", "err", "ts"]
        sql = (f"INSERT OR REPLACE INTO files({','.join(cols)}) "
               f"VALUES({','.join('?' * len(cols))})")

        todo = sort_all.load_todo()
        todo, _ = sort_all.filter_done(conn, todo)
        self.total = len(todo)
        if not todo:
            self.on_log("没有待处理的图片（全部已完成）")
            conn.close()
            return 0

        t0 = time.time()
        left = list(todo)
        restarts = 0
        stall_sec = STALL_SEC

        while left and not self._stop.is_set():
            state = {"last": time.time()}
            stop_wd = threading.Event()
            pool = mp.Pool(self.workers, initializer=_child_init,
                           initargs=(self.threads, self.models_dir),
                           maxtasksperchild=300)

            def watchdog(pool=pool, stop=stop_wd, state=state, stall_sec=stall_sec):
                tick = min(10, max(1, stall_sec // 4))
                while not stop.wait(tick):
                    if self._stop.is_set():
                        return
                    if time.time() - state["last"] > stall_sec:
                        self.on_log(f"[看门狗] 已 {stall_sec} 秒没有新结果，强制重建进程池")
                        try:
                            pool.terminate()
                        except Exception:
                            pass
                        return

            wd = threading.Thread(target=watchdog, daemon=True)
            wd.start()

            got = set()
            batch = []
            try:
                for rec in pool.imap_unordered(_child_run, left, chunksize=4):
                    if self._stop.is_set():
                        break
                    state["last"] = time.time()
                    got.add(rec["path"])
                    batch.append([rec[c] for c in cols])
                    self.done += 1
                    self.on_result(rec)
                    if len(batch) >= CHUNK_NOTE:
                        conn.executemany(sql, batch)
                        conn.commit()
                        batch.clear()
                    el = time.time() - t0
                    self.rate = self.done / el * 60 if el else 0
                    self.on_progress(self.done, self.total, self.rate, el)
            except Exception as e:
                self.on_log(f"[进程池异常] {type(e).__name__}: {e}")
                self.error = str(e)
            finally:
                stop_wd.set()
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

            if self._stop.is_set():
                break
            left = [t for t in left if t[0] not in got]
            if not left:
                break

            restarts += 1
            if restarts > MAX_RESTARTS:
                window = left[:QUARANTINE_N]
                rows = [[t[0], t[1], t[2], t[3], t[4], 0, 0, 0, "", 0, 0.0, "", "", "",
                         "", 0.0, "", 0, 0, "00_待人工", 0.0,
                         "stall: 反复卡死已跳过", time.time()] for t in window]
                conn.executemany(sql, rows)
                conn.commit()
                self.on_log(f"[隔离] 连续 {MAX_RESTARTS} 次卡死，先跳过 {len(window)} 张，"
                            f"剩余 {len(left) - len(window)} 张继续")
                left = left[QUARANTINE_N:]
                restarts = 0
                stall_sec = STALL_SEC
                continue

            stall_sec = max(STALL_FLOOR, stall_sec // 2)
            try:
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception as e:
                self.on_log(f"[提示] WAL 落盘跳过（{type(e).__name__}），不影响续跑")
            self.on_log(f"[恢复] 还剩 {len(left)} 张，重建进程池继续（第 {restarts} 次）")

        conn.commit()
        conn.close()
        return self.done
