# -*- coding: utf-8 -*-
"""图片分类整理器 — 图形界面主程序（Qt 版）。

四步：扫描 → 分类 → 核对 → 归档。
耗时操作都在 Python 线程里跑，主线程只负责刷新界面；跨线程用队列回传。

说明：本机 Python 是精简版、没有 tkinter，所以界面用 PySide6(Qt) 实现。
"""
import os
import sys
import json
import queue
import threading
import subprocess
import webbrowser

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QTabWidget,
    QLabel, QPushButton, QListWidget, QListWidgetItem, QCheckBox, QSpinBox,
    QProgressBar, QTextEdit, QPlainTextEdit, QFileDialog, QMessageBox,
    QRadioButton, QButtonGroup, QLineEdit, QGroupBox, QAbstractItemView,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import scanner  # noqa: E402
import runner  # noqa: E402
import archiver  # noqa: E402
import tools_bridge  # noqa: E402

APP_NAME = "图片分类整理器"
VERSION = "1.0"


def app_base():
    """程序根目录：打包后是 exe 所在目录，开发时是项目根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return ROOT


BASE = app_base()
CONFIG_PATH = os.path.join(BASE, "config.json")
DEFAULT_CONFIG = {
    "source_dirs": [],
    "output_dir": os.path.join(BASE, "分类结果"),
    "data_dir": os.path.join(BASE, "data"),
    "models_dir": os.path.join(BASE, "models"),
    "workers": 0,
    "threads": 0,
    "archive_mode": "view",
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    for k in ("output_dir", "data_dir", "models_dir"):
        if not os.path.isabs(cfg[k]):
            cfg[k] = os.path.join(BASE, cfg[k])
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _hint(text):
    lb = QLabel(text)
    lb.setStyleSheet("color:#666;")
    lb.setWordWrap(True)
    return lb


def resolve_models_dir(cfg):
    """模型目录：打包后可能在 exe 同级，也可能在 _internal 下，都探一遍。"""
    cands = [cfg["models_dir"], os.path.join(BASE, "models"),
             os.path.join(BASE, "_internal", "models")]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands.append(os.path.join(meipass, "models"))
    for p in cands:
        if os.path.isdir(p) and os.path.exists(os.path.join(p, "yunet.onnx")):
            return p
    return cands[0]


def resolve_paths(cfg):
    """数据库和候选清单：优先用已有文件，找不到才用默认新位置。

    开发时数据在项目根 / report 下；打包后新机器上是 data 目录。
    """
    db_opts = [os.path.join(cfg["data_dir"], "index.db"),
               os.path.join(BASE, "index.db")]
    cand_opts = [os.path.join(cfg["data_dir"], "candidates.csv"),
                 os.path.join(BASE, "report", "candidates.csv")]
    db = next((p for p in db_opts if os.path.exists(p)), db_opts[0])
    cand = next((p for p in cand_opts if os.path.exists(p)), cand_opts[0])
    return db, cand


class App(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.cfg["models_dir"] = resolve_models_dir(self.cfg)
        self.db, self.cand = resolve_paths(self.cfg)
        os.makedirs(os.path.dirname(self.db), exist_ok=True)

        self.setWindowTitle(f"{APP_NAME}  v{VERSION}")
        self.resize(1000, 760)

        self.q = queue.Queue()
        self.clf = None
        self.scan_stop = threading.Event()
        self.scanning = False

        self._build_ui()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._pump)
        self.timer.start(250)
        self._refresh_counts()

    # ================================================================== UI
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        v = QVBoxLayout(central)
        v.setContentsMargins(14, 12, 14, 12)

        head = QHBoxLayout()
        title = QLabel(APP_NAME)
        f = QFont()
        f.setPointSize(14)
        f.setBold(True)
        title.setFont(f)
        head.addWidget(title)
        head.addWidget(_hint("离线运行 · 原图不动 · 可断点续跑"))
        head.addStretch(1)
        v.addLayout(head)

        self.tabs = QTabWidget()
        v.addWidget(self.tabs, 1)
        self._build_scan()
        self._build_cls()
        self._build_rev()
        self._build_arc()

        gb = QGroupBox("运行日志")
        gl = QVBoxLayout(gb)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setFont(QFont("Consolas", 9))
        self.log.setFixedHeight(150)
        gl.addWidget(self.log)
        v.addWidget(gb)

    # ---------------------------------------------------------------- 扫描
    def _build_scan(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.tabs.addTab(w, "① 扫描")

        v.addWidget(_hint("选择要整理的目录（可多个）。只想指定几个文件夹就用这个；"
                          "想全盘找图就勾下面的全盘扫描。"))

        h = QHBoxLayout()
        self.dir_list = QListWidget()
        self.dir_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for d in self.cfg["source_dirs"]:
            self.dir_list.addItem(QListWidgetItem(d))
        h.addWidget(self.dir_list, 1)

        vb = QVBoxLayout()
        b_add = QPushButton("添加目录")
        b_add.clicked.connect(self.add_dir)
        b_del = QPushButton("移除选中")
        b_del.clicked.connect(self.del_dir)
        vb.addWidget(b_add)
        vb.addWidget(b_del)
        vb.addStretch(1)
        h.addLayout(vb)
        v.addLayout(h, 1)

        h2 = QHBoxLayout()
        self.chk_full = QCheckBox("全盘扫描（自动跳过系统/程序/缓存目录）")
        h2.addWidget(self.chk_full)
        h2.addStretch(1)
        self.btn_scan = QPushButton("开始扫描")
        self.btn_scan.clicked.connect(self.start_scan)
        self.btn_scan_stop = QPushButton("停止")
        self.btn_scan_stop.clicked.connect(self.stop_scan)
        self.btn_scan_stop.setEnabled(False)
        h2.addWidget(self.btn_scan)
        h2.addWidget(self.btn_scan_stop)
        v.addLayout(h2)

        self.lbl_scan = QLabel("尚未扫描")
        v.addWidget(self.lbl_scan)

    # ---------------------------------------------------------------- 分类
    def _build_cls(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.tabs.addTab(w, "② 分类")

        aw, at = runner.auto_config()
        h = QHBoxLayout()
        self.lbl_todo = QLabel("—")
        f = QFont()
        f.setBold(True)
        self.lbl_todo.setFont(f)
        h.addWidget(QLabel("待处理："))
        h.addWidget(self.lbl_todo)
        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self._refresh_counts)
        h.addWidget(b_refresh)
        h.addStretch(1)
        v.addLayout(h)

        h2 = QHBoxLayout()
        h2.addWidget(QLabel("并行进程"))
        self.sp_workers = QSpinBox()
        self.sp_workers.setRange(1, 8)
        self.sp_workers.setValue(self.cfg["workers"] or aw)
        h2.addWidget(self.sp_workers)
        h2.addSpacing(16)
        h2.addWidget(QLabel("每进程线程"))
        self.sp_threads = QSpinBox()
        self.sp_threads.setRange(1, 16)
        self.sp_threads.setValue(self.cfg["threads"] or at)
        h2.addWidget(self.sp_threads)
        b_auto = QPushButton("自动建议")
        b_auto.clicked.connect(self._auto_cfg)
        h2.addWidget(b_auto)
        h2.addStretch(1)
        v.addLayout(h2)

        h3 = QHBoxLayout()
        self.btn_start = QPushButton("开始分类")
        self.btn_start.clicked.connect(self.start_cls)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.clicked.connect(self.stop_cls)
        self.btn_pause.setEnabled(False)
        h3.addWidget(self.btn_start)
        h3.addWidget(self.btn_pause)
        h3.addStretch(1)
        v.addLayout(h3)

        self.pb = QProgressBar()
        self.pb.setRange(0, 100)
        self.pb.setValue(0)
        v.addWidget(self.pb)

        self.lbl_prog = QLabel("尚未开始")
        v.addWidget(self.lbl_prog)

        gb = QGroupBox("实时分类分布")
        gl = QVBoxLayout(gb)
        self.txt_dist = QTextEdit()
        self.txt_dist.setReadOnly(True)
        self.txt_dist.setFont(QFont("Consolas", 10))
        gl.addWidget(self.txt_dist)
        v.addWidget(gb, 1)

    # ---------------------------------------------------------------- 核对
    def _build_rev(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.tabs.addTab(w, "③ 核对")

        v.addWidget(_hint("分类跑完后生成核对页：每类抽样缩略图 + 完整清单，"
                          "在浏览器里翻一遍就知道分得准不准。"))

        h = QHBoxLayout()
        b1 = QPushButton("生成核对页")
        b1.clicked.connect(self.gen_review)
        b2 = QPushButton("打开核对页")
        b2.clicked.connect(self.open_review)
        h.addWidget(b1)
        h.addWidget(b2)
        h.addStretch(1)
        v.addLayout(h)

        h2 = QHBoxLayout()
        b3 = QPushButton("重算判定规则（10 秒，不重跑模型）")
        b3.clicked.connect(self.run_redecide)
        b4 = QPushButton("标记重复图")
        b4.clicked.connect(self.run_dedup)
        h2.addWidget(b3)
        h2.addWidget(b4)
        h2.addStretch(1)
        v.addLayout(h2)

        v.addWidget(_hint("说明：改阈值或判定规则后点「重算判定规则」即可，"
                          "不需要重新跑几小时；重复图检测也只读已有结果。"))

        self.lbl_rev = QLabel("核对页：尚未生成")
        self.lbl_rev.setStyleSheet("color:#0a7;")
        v.addWidget(self.lbl_rev)
        v.addStretch(1)

    # ---------------------------------------------------------------- 归档
    def _build_arc(self):
        w = QWidget()
        v = QVBoxLayout(w)
        self.tabs.addTab(w, "④ 归档")

        v.addWidget(_hint("默认只建「分类视图」：同盘用硬链接，零额外空间，原图不动。"
                          "核对满意后再考虑真正复制或移动。"))

        gb = QGroupBox("方式")
        gl = QVBoxLayout(gb)
        self.rb_view = QRadioButton("建分类视图（推荐，不动原图）")
        self.rb_copy = QRadioButton("复制到分类目录（多占一份空间）")
        self.rb_move = QRadioButton("移动原图（不可逆，会先写清单）")
        self.grp = QButtonGroup(self)
        for i, rb in enumerate((self.rb_view, self.rb_copy, self.rb_move)):
            self.grp.addButton(rb, i)
            gl.addWidget(rb)
        mode = self.cfg.get("archive_mode", "view")
        {0: self.rb_view, 1: self.rb_copy, 2: self.rb_move}.get(
            {"view": 0, "copy": 1, "move": 2}.get(mode, 0)).setChecked(True)
        v.addWidget(gb)

        h = QHBoxLayout()
        h.addWidget(QLabel("输出目录"))
        self.ed_out = QLineEdit(self.cfg["output_dir"])
        h.addWidget(self.ed_out, 1)
        b_browse = QPushButton("浏览")
        b_browse.clicked.connect(self.pick_out)
        h.addWidget(b_browse)
        v.addLayout(h)

        h2 = QHBoxLayout()
        b_prev = QPushButton("预览分类结果")
        b_prev.clicked.connect(self.preview_archive)
        b_go = QPushButton("执行")
        b_go.clicked.connect(self.do_archive)
        h2.addWidget(b_prev)
        h2.addWidget(b_go)
        h2.addStretch(1)
        v.addLayout(h2)

        self.txt_prev = QTextEdit()
        self.txt_prev.setReadOnly(True)
        self.txt_prev.setFont(QFont("Consolas", 10))
        v.addWidget(self.txt_prev, 1)

    # ================================================================== 基础
    def _log(self, msg):
        self.q.put(("log", msg))

    def _pump(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "log":
                    self.log.appendPlainText(str(item[1]).rstrip())
                elif kind == "scan":
                    n, path = item[1], item[2]
                    self.lbl_scan.setText(f"已发现 {n:,} 张图…（{os.path.basename(path)}）")
                elif kind == "scan_done":
                    n, csv_path = item[1], item[2]
                    self.scanning = False
                    self.btn_scan.setEnabled(True)
                    self.btn_scan_stop.setEnabled(False)
                    self.lbl_scan.setText(f"扫描完成：共 {n:,} 张图片 → {csv_path}")
                    self.log.appendPlainText(f"扫描完成，共 {n:,} 张图片")
                    self._refresh_counts()
                elif kind == "prog":
                    done, total, rate, el = item[1:5]
                    self.pb.setValue(int(done * 100.0 / max(1, total)))
                    rem = (total - done) / rate if rate else 0
                    self.lbl_prog.setText(
                        f"{done:,} / {total:,}    {rate:.0f} 张/分    剩余约 {rem:.0f} 分钟")
                elif kind == "dist":
                    self._render_dist(item[1])
                elif kind == "review_done":
                    self.lbl_rev.setText(f"核对页：{item[1]}")
                elif kind == "cls_done":
                    self.btn_start.setEnabled(True)
                    self.btn_pause.setEnabled(False)
                    self.log.appendPlainText(f"分类结束，本次处理 {item[1]:,} 张")
                    self._refresh_counts()
                elif kind == "cls_err":
                    self.btn_start.setEnabled(True)
                    self.btn_pause.setEnabled(False)
                    QMessageBox.critical(self, "分类出错", str(item[1]))
        except queue.Empty:
            pass

    def _render_dist(self, rows):
        tot = sum(r[1] for r in rows) or 1
        lines = []
        for cat, n in rows:
            bar = "█" * max(1, int(n * 40 / tot))
            lines.append(f"{cat:<16}{n:>8,}  {n * 100.0 / tot:5.1f}%  {bar}")
        self.txt_dist.setPlainText("\n".join(lines))

    def _refresh_counts(self):
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
            n = conn.execute("select count(*) from files").fetchone()[0]
            rows = conn.execute("select cat,count(*) from files group by cat "
                                "order by 2 desc limit 16").fetchall()
            conn.close()
        except Exception:
            n, rows = 0, []
        cand = len(scanner.read_candidates(self.cand))
        self.lbl_todo.setText(f"候选 {cand:,} 张 / 已分类 {n:,} 张")
        self._render_dist(rows)

    # ================================================================== 扫描
    def add_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择要整理的图片目录")
        if d:
            self.dir_list.addItem(QListWidgetItem(d))
            self._save_dirs()

    def del_dir(self):
        for it in self.dir_list.selectedItems():
            self.dir_list.takeItem(self.dir_list.row(it))
        self._save_dirs()

    def _save_dirs(self):
        self.cfg["source_dirs"] = [self.dir_list.item(i).text()
                                   for i in range(self.dir_list.count())]
        save_config(self.cfg)

    def start_scan(self):
        if self.scanning:
            return
        dirs = [self.dir_list.item(i).text() for i in range(self.dir_list.count())]
        full = self.chk_full.isChecked()
        if not dirs and not full:
            QMessageBox.information(self, "提示", "请先添加目录，或勾选「全盘扫描」")
            return
        self.scanning = True
        self.scan_stop.clear()
        self.btn_scan.setEnabled(False)
        self.btn_scan_stop.setEnabled(True)
        self.lbl_scan.setText("正在扫描…")

        def work():
            try:
                n = scanner.scan(dirs, self.cand, full_disk=full,
                                 progress=lambda k, p: self.q.put(("scan", k, p)),
                                 stop_flag=self.scan_stop.is_set)
                self.q.put(("scan_done", n, self.cand))
            except Exception as e:
                self.q.put(("log", f"扫描失败：{type(e).__name__}: {e}"))
                self.q.put(("scan_done", 0, self.cand))

        threading.Thread(target=work, daemon=True).start()

    def stop_scan(self):
        self.scan_stop.set()
        self.log.appendPlainText("已请求停止扫描…")

    # ================================================================== 分类
    def _auto_cfg(self):
        w, t = runner.auto_config()
        self.sp_workers.setValue(w)
        self.sp_threads.setValue(t)
        self.log.appendPlainText(f"按本机资源建议：{w} 个进程 × {t} 线程")

    def start_cls(self):
        if self.clf is not None:
            return
        if not os.path.exists(self.cand):
            QMessageBox.information(self, "提示", "还没有候选清单，请先在「① 扫描」里扫一遍")
            return
        models = self.cfg["models_dir"]
        if not os.path.isdir(models):
            QMessageBox.critical(self, "缺少模型", f"模型目录不存在：\n{models}")
            return

        self.cfg["workers"] = self.sp_workers.value()
        self.cfg["threads"] = self.sp_threads.value()
        save_config(self.cfg)

        # 内存预检：每个 worker 峰值约 1.6GB，不够就直接劝退，别等跑一半崩
        try:
            import psutil
            avail = psutil.virtual_memory().available / 2 ** 30
            need = self.cfg["workers"] * 1.6 + 0.8
            if avail < need:
                ans = QMessageBox.question(
                    self, "内存不足",
                    f"当前可用内存 {avail:.1f} GB，"
                    f"{self.cfg['workers']} 个并行进程预计需要 {need:.1f} GB。\n\n"
                    "继续可能中途因内存不足失败（已有进度不会丢，可续跑）。\n"
                    "建议先把「并行进程」调成 1。\n\n仍要继续吗？")
                if ans != QMessageBox.Yes:
                    return
        except Exception:
            pass

        self.clf = runner.Classifier(
            db_path=self.db, cand_csv=self.cand, models_dir=models,
            workers=self.cfg["workers"], threads=self.cfg["threads"],
            on_log=lambda s: self.q.put(("log", s)),
            on_progress=lambda d, t, r, e: self.q.put(("prog", d, t, r, e)),
        )
        try:
            total_all, skipped, todo = self.clf.prepare()
        except Exception as e:
            self.clf = None
            QMessageBox.critical(self, "准备失败", f"{type(e).__name__}: {e}")
            return
        self.log.appendPlainText(
            f"总任务 {total_all:,}，已完成 {skipped:,}，本次待处理 {todo:,}")
        if todo == 0:
            self.clf = None
            QMessageBox.information(self, "提示", "所有图片都已分类完成")
            return

        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        clf = self.clf

        def work():
            try:
                n = clf.run_blocking()
                self.q.put(("cls_done", n))
            except Exception as e:
                self.q.put(("cls_err", f"{type(e).__name__}: {e}"))
            finally:
                self.clf = None
                self._refresh_async()

        threading.Thread(target=work, daemon=True).start()

    def _refresh_async(self):
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
            rows = conn.execute("select cat,count(*) from files group by cat "
                                "order by 2 desc limit 16").fetchall()
            conn.close()
            self.q.put(("dist", rows))
        except Exception:
            pass

    def stop_cls(self):
        if self.clf:
            self.clf.stop()
            self.log.appendPlainText("已请求暂停，正在保存进度（再点开始可续跑）…")

    # ================================================================== 核对
    def gen_review(self):
        site = os.path.join(os.path.dirname(os.path.abspath(self.db)),
                            "report", "浏览")

        def work():
            self._log("正在生成核对页…")
            try:
                out = tools_bridge.gen_review(self.db, site, sample=150)
                self.q.put(("review_done", out))
                self._log(f"核对页生成完成：{out}")
            except Exception as e:
                self._log(f"生成失败：{type(e).__name__}: {e}")

        threading.Thread(target=work, daemon=True).start()

    def _review_path(self):
        for base in (ROOT, BASE):
            p = os.path.join(base, "report", "浏览", "index.html")
            if os.path.exists(p):
                return p
        return None

    def open_review(self):
        p = self._review_path()
        if p:
            webbrowser.open("file:///" + p.replace("\\", "/"))
        else:
            QMessageBox.information(self, "提示", "还没有核对页，请先点「生成核对页」")

    def run_redecide(self):
        self._run_tool(lambda db: tools_bridge.run_redecide(db), "重算判定规则")

    def run_dedup(self):
        self._run_tool(lambda db: tools_bridge.run_dedup(db), "标记重复图")

    def _run_tool(self, fn, title):
        def work():
            self._log(f"{title}：开始…")
            try:
                fn(self.db)
                self._log(f"{title}：完成")
                self._refresh_async()
                self._refresh_counts_soon()
            except Exception as e:
                self._log(f"{title} 失败：{type(e).__name__}: {e}")

        threading.Thread(target=work, daemon=True).start()

    def _refresh_counts_soon(self):
        QTimer.singleShot(300, self._refresh_counts)

    # ================================================================== 归档
    def pick_out(self):
        d = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if d:
            self.ed_out.setText(d)
            self.cfg["output_dir"] = d
            save_config(self.cfg)

    def preview_archive(self):
        try:
            rows = archiver.summary(self.db)
            dup, sus, after, grp = archiver.dup_stats(self.db)
        except Exception as e:
            QMessageBox.critical(self, "读取失败", str(e))
            return
        if not rows:
            self.txt_prev.setPlainText("还没有分类结果。")
            return
        tot = sum(r[1] for r in rows)
        size = sum(r[2] for r in rows) / 2 ** 30
        lines = [f"共 {tot:,} 张，合计 {size:.2f} GB"]
        if dup:
            lines.append(f"其中真重复副本 {dup:,} 张 / {grp:,} 组 —— 归档时自动跳过，"
                         f"只保留每组分辨率最大的那张，实际输出 {after:,} 张")
        if sus:
            lines.append(f"疑似重复 {sus:,} 张 —— 不跳过，正常归档，清单里加备注")
        lines.append("目录结构：<输出根>\\<分类>\\<原文件名>")
        lines.append("")
        for cat, n, s in rows:
            lines.append(f"{cat:<18}{n:>8,} 张   {s / 2 ** 20:>9,.0f} MB")
        self.txt_prev.setPlainText("\n".join(lines))

    def do_archive(self):
        idx = self.grp.checkedId()
        mode = {0: "view", 1: "copy", 2: "move"}.get(idx, "view")
        out = self.ed_out.text().strip()
        if not out:
            QMessageBox.information(self, "提示", "请先选择输出目录")
            return
        self.cfg["output_dir"] = out
        self.cfg["archive_mode"] = mode
        save_config(self.cfg)

        if mode == "view":
            ok = QMessageBox.question(
                self, "建分类视图",
                f"将在下面建立分类视图（同盘硬链接，不占额外空间）：\n{out}\n\n"
                "原图不会被修改或移动。继续？")
            if ok != QMessageBox.Yes:
                return
        else:
            act = "复制" if mode == "copy" else "移动"
            extra = "（移动不可逆，会先写清单）" if mode == "move" else ""
            ok = QMessageBox.question(
                self, f"确认{act}",
                f"将把分类结果{act}到：\n{out}\n{extra}\n\n"
                "请确认分类已经核对无误。继续？")
            if ok != QMessageBox.Yes:
                return
            ok2 = QMessageBox.question(self, "再次确认", f"确定要{act}原图吗？")
            if ok2 != QMessageBox.Yes:
                return
        self._archive_async(mode, out)

    def _archive_async(self, mode, out):
        def work():
            try:
                if mode == "view":
                    self._log("正在建分类视图…")
                    linked, listed, dup, failed, man = archiver.build_views(self.db, out)
                    self._log(f"视图完成：硬链接 {linked:,} 个，跨盘仅清单 {listed:,} 个，"
                              f"重复跳过 {dup:,} 个，失败 {failed:,} 个")
                    self._log(f"清单：{man}")
                else:
                    self._log(f"正在{mode}…")
                    ok, bad, dup, manifest = archiver.archive(self.db, out, mode=mode)
                    self._log(f"完成：成功 {ok:,}，重复跳过 {dup:,}，失败 {bad:,}")
                    self._log(f"清单：{manifest}")
            except Exception as e:
                self._log(f"归档失败：{type(e).__name__}: {e}")

        threading.Thread(target=work, daemon=True).start()


def smoke(src_dir, n=8):
    """命令行试跑：扫一个目录→分类 n 张→把结果写 smoke.log。

    专用于验证打包后的 exe 能否真正加载模型并推理（图形界面不好自动化验证）。
    """
    import sqlite3
    data_dir = os.path.join(BASE, "data")
    os.makedirs(data_dir, exist_ok=True)
    cand = os.path.join(data_dir, "smoke_candidates.csv")
    db = os.path.join(data_dir, "smoke.db")
    for f in (db, db + "-wal", db + "-shm"):
        if os.path.exists(f):
            os.remove(f)

    lines = []
    total = scanner.scan([src_dir], cand)
    rows = scanner.read_candidates(cand)
    if len(rows) > n:
        scanner.write_candidates(rows[:n], cand)
    lines.append(f"扫描 {src_dir}：{total} 张，取前 {min(n, total)} 张试跑")

    cfg = load_config()
    models = resolve_models_dir(cfg)
    lines.append(f"模型目录：{models}")

    clf = runner.Classifier(db, cand, models, 1, 3,
                            on_log=lambda m: lines.append("  " + m))
    _, _, todo = clf.prepare()
    lines.append(f"待处理：{todo} 张")

    done = clf.run_blocking()
    lines.append(f"实际处理：{done} 张")

    conn = sqlite3.connect(db)
    rows = conn.execute("select cat, clip_top, round(clip_prob,3), round(conf,3), "
                        "adult, face_n, substr(path,-40) from files limit ?",
                        (max(n, 1),)).fetchall()
    for r in rows:
        lines.append(f"  {r[0]:<14} {r[1]:<14} p={r[2]:<6} conf={r[3]:<6} "
                     f"adult={r[4]} face={r[5]} …{r[6]}")
    conn.close()
    lines.append("SMOKE_OK" if done else "SMOKE_EMPTY")

    with open(os.path.join(BASE, "smoke.log"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    if sys.stdout is not None:
        print("\n".join(lines))
    return 0


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)

    if "--smoke" in sys.argv:
        i = sys.argv.index("--smoke")
        src = sys.argv[i + 1] if len(sys.argv) > i + 1 else ""
        num = int(sys.argv[i + 2]) if len(sys.argv) > i + 2 else 8
        return smoke(src, num)

    # 自检模式：不弹窗、只验证核心路径与依赖是否齐全（打包后验证用）
    if "--selftest" in sys.argv:
        win = App()
        lines = [
            f"程序目录: {BASE}",
            f"模型目录: {win.cfg.get('models_dir')}",
            f"数据库: {win.db}",
            f"候选清单: {win.cand}",
            f"页签: {[win.tabs.tabText(i) for i in range(win.tabs.count())]}",
            f"待处理: {win.lbl_todo.text()}",
            "SELFTEST_OK",
        ]
        win.close()
        # 无控制台的窗口程序 sys.stdout 是 None，所以同时写文件
        try:
            with open(os.path.join(BASE, "selftest.log"), "w",
                      encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            pass
        if sys.stdout is not None:
            print("\n".join(lines))
        return 0

    win = App()
    win.show()
    return app.exec()


if __name__ == "__main__":
    import multiprocessing as mp
    mp.freeze_support()
    sys.exit(main())
