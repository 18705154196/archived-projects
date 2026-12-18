# -*- coding: utf-8 -*-
"""core/content_filter.py —— 内容筛查（v2.9）：按「画面里是什么」删/挑素材。

为什么独立成一层：模型会换（今天是中文 CLIP，明天可能换成更准的），但
「从台账里挑候选 → 打分 → 按阈值判定 → 出清单/删/挪」这套流程不该跟着改。

契约（这才是「对接」的部分）
--------------------------------
主程序不 import 任何模型库，而是**拉起一个外部打分进程**：给它一个 JSON 任务文件，
它逐行吐 JSON（JSONL）到 stdout：

    {"path": "D:\\a.jpg", "scores": {"乌龟": 0.81, "鱼": 0.12}, "kind": "image"}
    {"progress": 12, "total": 300}          # 可选：进度行

于是换模型只要让新 worker 输出同样的 JSONL，主程序一行都不用动。
默认 worker 用本机的 MediaScout 引擎（中文 CLIP，离线），路径从规则文件里配。

规则文件（config/content_rules.json）::

    {
      "engine": {
        "type": "mediascout",
        "root": "<模型根目录>\\\\MediaScout",
        "python": "",                     # 留空自动找 runtime\\py312\\python.exe
        "model_dir": "<模型目录>",
        "quantized": true,
        "threads": 6,
        "tiles": 1,                        # 0=整图 1=+中心 2=+四宫格
        "frames": 12                       # 视频最多抽几帧
      },
      "classes": {
        "乌龟": {"prompts": ["一只乌龟", "龟缸里的乌龟"], "threshold": 0.72, "action": "delete"},
        "鱼":   {"prompts": ["一条鱼", "鱼缸里的鱼"],     "threshold": 0.72, "action": "delete"}
      }
    }

命令行::

    python cli.py content-scan --task 7 --rules config/content_rules.json            # 只出清单
    python cli.py content-scan --task 7 --rules config/content_rules.json --action delete --apply
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import common

__all__ = ["load_rules", "pick_python", "collect_candidates", "run", "EXAMPLE_RULES"]

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".avif", ".jfif", ".heic"}
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m4v", ".webm", ".mpg", ".mpeg", ".3gp"}

EXAMPLE_RULES: Dict[str, Any] = {
    "engine": {
        "type": "mediascout",
        "root": r"<模型根目录>\MediaScout",
        "python": "",
        "model_dir": r"<模型目录>",
        "quantized": True, "threads": 6, "tiles": 1, "frames": 12,
    },
    "classes": {
        "乌龟": {"prompts": ["一只乌龟", "水里的乌龟", "龟缸里的乌龟"], "threshold": 0.72, "action": "delete"},
        "鱼": {"prompts": ["一条鱼", "鱼缸里的鱼", "水族箱里的鱼"], "threshold": 0.72, "action": "delete"},
    },
}

#: 外部打分进程的源码。**内嵌在程序里**，运行时写到临时文件再执行：
#: 打包成单文件 exe 之后磁盘上没有 .py 可调，只有这样才能保证「换台机器也能跑」。
WORKER_SRC = r'''
import json, os, sys
spec = json.load(open(sys.argv[1], encoding="utf-8"))
sys.path.insert(0, spec["engine_root"])
from app.core import ClipOnnx, load_image, video_frames, aggregate_frames  # noqa: E402

classes = [(n, (c.get("prompts") or [n])) for n, c in spec["classes"].items()]
eng = ClipOnnx(model_dir=spec.get("model_dir") or None,
               quantized=bool(spec.get("quantized", True)),
               threads=spec.get("threads") or None)
eng.set_classes(classes)
tiles = int(spec.get("tiles", 1) or 0)
frames = int(spec.get("frames", 12) or 12)
IMG = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".avif", ".jfif", ".heic"}
paths = spec["paths"]
total = len(paths)
for i, p in enumerate(paths, 1):
    row = {"path": p, "scores": {}, "kind": "image"}
    try:
        ext = os.path.splitext(p)[1].lower()
        if ext in IMG:
            im = load_image(p)
            if im is None:
                raise ValueError("读不出图像")
            sc = eng.score([im], batch=1, tiles=tiles).max(axis=0)
        else:
            row["kind"] = "video"
            got = video_frames(p, n_frames=frames, long_edge=448)
            if not got:
                raise ValueError("抽不到帧")
            sc = aggregate_frames(eng.score([f for _, f in got], batch=4, tiles=tiles), k=2)
        row["scores"] = {eng.names[k]: round(float(sc[k]), 4) for k in range(len(eng.names))}
    except Exception as exc:
        row["error"] = "%s: %s" % (exc.__class__.__name__, str(exc)[:120])
    sys.stdout.write(json.dumps(row, ensure_ascii=False) + "\n")
    if i % 10 == 0 or i == total:
        sys.stdout.write(json.dumps({"progress": i, "total": total}) + "\n")
    sys.stdout.flush()
'''


def load_rules(path: str = "") -> Dict[str, Any]:
    """读规则文件；没给路径就用配置里的 content_filter.rules，再没有就用内置示例。

    打包后规则文件会被塞进 ``_internal``（单文件 exe 的临时解包目录），
    所以根目录找不到时再试着从 ``sys._MEIPASS`` 里找一份，免得「删了根目录那份就不能用」。
    """
    if not path:
        cfg = common.load_config()
        name = str((cfg.get("content_filter") or {}).get("rules") or "")
        if name:
            cand = name if os.path.isabs(name) else os.path.join(common.project_root(), name)
            if os.path.isfile(common.lp(cand)):
                path = cand
            else:
                meipass = getattr(sys, "_MEIPASS", "")
                alt = os.path.join(meipass, os.path.basename(name)) if meipass else ""
                if alt and os.path.isfile(common.lp(alt)):
                    path = alt
    if not path:
        return json.loads(json.dumps(EXAMPLE_RULES))
    with open(common.lp(path), "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not data.get("classes"):
        raise ValueError("规则文件里没有 classes")
    rules = json.loads(json.dumps(EXAMPLE_RULES))
    rules.update(data or {})
    rules["engine"] = {**EXAMPLE_RULES["engine"], **(data.get("engine") or {})}
    return rules


def pick_python(rules: Dict[str, Any]) -> str:
    """找一个**带 numpy/onnxruntime/PIL** 的解释器来跑打分进程。

    顺序：规则里写死的 → MediaScout 自带 runtime → 本机 Python → 当前解释器（非打包时）。
    打包后的 exe 是单文件，``sys.executable`` 指向 exe 自己，不能拿来跑脚本，所以放最后。
    """
    eng = rules.get("engine") or {}
    cands: List[str] = []
    if eng.get("python"):
        cands.append(str(eng["python"]))
    root = str(eng.get("root") or "")
    if root:
        cands += [os.path.join(root, "runtime", "py312", "python.exe"),
                  os.path.join(root, "runtime", "python", "python.exe")]
    cands += [r"<Python路径>\python.exe", r"<Python路径>\python.exe"]
    if not getattr(sys, "frozen", False):
        cands.append(sys.executable)
    for c in cands:
        if c and os.path.isfile(common.lp(c)):
            return c
    raise ValueError("找不到能跑模型的 Python：请在规则的 engine.python 里写明解释器路径")


def collect_candidates(store: Any, task_id: int, *, classes: Sequence[str] = (),
                       limit: int = 0, only_placed: bool = True) -> List[Dict[str, Any]]:
    """从台账挑候选：已落盘的图片/视频，路径按字符串排序（机械盘上能明显少跑随机读）。"""
    sql = ("SELECT id, dst_path, category, size, sha256 FROM files "
           "WHERE task_id=? AND dst_path<>'' AND state IN ('placed','dup_merged')")
    args: List[Any] = [int(task_id)]
    if classes:
        sql += " AND category IN (%s)" % ",".join("?" * len(classes))
        args += list(classes)
    rows = []
    for r in store.conn.execute(sql, args):
        p = str(r["dst_path"] or "")
        ext = os.path.splitext(p)[1].lower()
        if ext not in IMAGE_EXT and ext not in VIDEO_EXT:
            continue
        rows.append({"id": int(r["id"]), "path": p, "category": str(r["category"] or ""),
                     "size": int(r["size"] or 0), "ext": ext})
    rows.sort(key=lambda x: x["path"].lower())
    if limit and limit > 0:
        rows = rows[:limit]
    return rows


def _write_worker(tmpdir: str) -> str:
    path = os.path.join(tmpdir, "_cf_worker.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(WORKER_SRC)
    return path


def _score_paths(python: str, worker: str, spec: Dict[str, Any], tmpdir: str,
                 log: Callable[[str], None], total: int) -> Dict[str, Dict[str, Any]]:
    """跑打分进程，边读 JSONL 边回调进度；返回 {path: row}。"""
    spec_path = os.path.join(tmpdir, "_cf_spec.json")
    with open(spec_path, "w", encoding="utf-8") as fh:
        json.dump(spec, fh, ensure_ascii=False)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    out: Dict[str, Dict[str, Any]] = {}
    proc = subprocess.Popen([python, "-u", worker, spec_path], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=tmpdir)
    assert proc.stdout is not None
    last = 0.0
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if "path" in obj:
            out[str(obj["path"])] = obj
        elif "progress" in obj:
            if time.time() - last > 2:
                last = time.time()
                log(f"打分 {obj['progress']}/{obj.get('total') or total}")
    err = b""
    try:
        err = proc.stderr.read() if proc.stderr else b""
    except OSError:
        pass
    code = proc.wait()
    if code != 0 and not out:
        raise ValueError("打分进程异常退出（%s）：%s" % (code, err.decode("utf-8", "replace")[-400:]))
    return out


def run(task_id: int, *, db_path: str = "", rules_path: str = "", action: str = "list",
        apply: bool = False, limit: int = 0, classes: Sequence[str] = (),
        out_dir: str = "", log: Optional[Callable[[str], None]] = None) -> int:
    """执行一次内容筛查。

    Args:
        action: ``list`` 只出清单；``move`` 挪到 ``out\\_筛查\\<类>\\``；``delete`` 直接删文件。
        apply: ``move``/``delete`` 必须显式给 True 才动手（只出清单永远安全）。
    """
    say = log or (lambda m: print(m, flush=True))
    from . import store as store_mod
    from vendor import delutil

    st = store_mod.Store(db_path=db_path or os.path.join(common.project_root(), "data", "taskhub.db"))
    task = st.get_task(int(task_id))
    if not task:
        raise ValueError("任务不存在: %s" % task_id)
    rules = load_rules(rules_path)
    cls_cfg: Dict[str, Any] = dict(rules.get("classes") or {})
    if classes:
        want = [c for c in classes]
        cls_cfg = {k: v for k, v in cls_cfg.items() if k in want}
        if not cls_cfg:
            raise ValueError("--classes 里没有规则文件中的类别")
    out_root = str(task.get("out_root") or "")
    cands = collect_candidates(st, int(task_id), limit=int(limit or 0))
    if not cands:
        say("没有可筛查的图片/视频（先执行落盘）")
        return 0
    say(f"候选 {len(cands)} 个（图片/视频），类别 {list(cls_cfg)}；输出根 {out_root}")
    python = pick_python(rules)
    say(f"打分进程：{python}")
    tmpdir = tempfile.mkdtemp(prefix="cf_")
    try:
        worker = _write_worker(tmpdir)
        spec = {"engine_root": str((rules.get("engine") or {}).get("root") or ""),
                "model_dir": str((rules.get("engine") or {}).get("model_dir") or ""),
                "quantized": bool((rules.get("engine") or {}).get("quantized", True)),
                "threads": (rules.get("engine") or {}).get("threads"),
                "tiles": (rules.get("engine") or {}).get("tiles", 1),
                "frames": (rules.get("engine") or {}).get("frames", 12),
                "classes": cls_cfg,
                "paths": [c["path"] for c in cands]}
        t0 = time.time()
        scored = _score_paths(python, worker, spec, tmpdir, say, len(cands))
        say(f"打分完成：{len(scored)}/{len(cands)}，用时 {time.time() - t0:.0f} 秒")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # ---- 判定 ----
    hits: List[Dict[str, Any]] = []
    for c in cands:
        row = scored.get(c["path"])
        if not row or row.get("error"):
            continue
        for name, cfg in cls_cfg.items():
            sc = float((row.get("scores") or {}).get(name) or 0.0)
            thr = float(cfg.get("threshold", 0.72) or 0.72)
            if sc >= thr:
                hits.append({**c, "class": name, "score": sc,
                             "action": str(cfg.get("action") or action or "list")})
                break
    say(f"命中 {len(hits)} 个")

    # ---- 落清单 ----
    res_dir = out_dir or os.path.join(out_root, "_筛查")
    os.makedirs(common.lp(res_dir), exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    csv_path = os.path.join(res_dir, f"筛查结果_{stamp}.csv")
    with open(common.lp(csv_path), "w", encoding="utf-8-sig", newline="") as fh:
        fh.write("类别,分数,文件ID,原类别,大小MB,路径\n")
        for h in hits:
            fh.write("%s,%.4f,%d,%s,%.2f,%s\n" % (
                h["class"], h["score"], h["id"], h["category"], h["size"] / 1048576.0,
                h["path"].replace(",", "，")))
    say(f"清单：{csv_path}")

    if not apply or action == "list":
        say("只出清单，没有动任何文件（要真删/挪请加 --action delete|move --apply）")
        return 0

    done = 0
    for h in hits:
        try:
            if action == "delete":
                delutil.rm_file(h["path"])
                st.set_file_action(h["id"], state="skipped", reason=f"内容筛查删除（{h['class']} {h['score']:.2f}）")
            elif action == "move":
                tgt_dir = os.path.join(res_dir, h["class"])
                os.makedirs(common.lp(tgt_dir), exist_ok=True)
                tgt = os.path.join(tgt_dir, common.unique_name(tgt_dir, os.path.basename(h["path"])))
                shutil.move(common.lp(h["path"]), common.lp(tgt))
                st.set_file_action(h["id"], dst_path=tgt, reason=f"内容筛查移出（{h['class']}）")
            done += 1
        except OSError as exc:
            say(f"  失败 {os.path.basename(h['path'])}：{exc}")
    say(f"已处理 {done}/{len(hits)} 个（{action}）")
    return 0
