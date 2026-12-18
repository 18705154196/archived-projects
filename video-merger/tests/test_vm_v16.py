# -*- coding: utf-8 -*-
"""小视频合并工具 v1.6 回归测试

运行（需要带 tkinter 的 Python，本机是 C:\\Tools\\Python313\\python.exe）:
    C:\\Tools\\Python313\\python.exe -m unittest tests.test_vm_v16 -v

覆盖 v1.5 审查确认的缺陷：
  1. 编辑调序后 infos 顺序不一致 → 实际合并顺序不变
  2. 停止被当成失败 / 留下半成品
  3. 停止后再体检立即“全部正常”退出
  4. 体检缓存不分快/深、不随文件变化失效（失败后深度体检空转）
  5. 失败/取消后残留 *_合并.mp4 / *_抢救.mp4
  6. *_抢救.mp4 下次扫描被当片段；重名任务出现 _2_2
  7. 移除任务后列表行错位
  8. 扫描/合并前体检阻塞界面（现为后台线程 + 可取消）
"""

import atexit
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings

warnings.filterwarnings("ignore", category=ResourceWarning)

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOD_PATH = os.path.join(SRC, "video_merger.py")
FF = os.environ.get("VM_TEST_FFMPEG") or r"C:\Tools\ffmpeg\bin\ffmpeg.exe"
FP = os.environ.get("VM_TEST_FFPROBE") or r"C:\Tools\ffmpeg\bin\ffprobe.exe"
KM = os.environ.get("VM_TEST_FFMPEG_OLD") or r"C:\Tools\KMPlayer\ffmpeg.exe"
HAS_FF = os.path.isfile(FF) and os.path.isfile(FP)
HAS_KM = os.path.isfile(KM)

try:
    import tkinter as tk  # noqa: F401
    HAS_TK = True
except Exception:  # noqa: BLE001
    HAS_TK = False


def load_vm():
    spec = importlib.util.spec_from_file_location("vm_under_test", MOD_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["vm_under_test"] = m
    spec.loader.exec_module(m)
    return m


VM = load_vm()
TMP = tempfile.mkdtemp(prefix="vm16_test_")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)


def _make_clip(path, color, dur=1.0, size="160x120"):
    if os.path.exists(path):
        return path
    if color.startswith("testsrc"):
        src = ["-f", "lavfi", "-i", f"testsrc2=s={size}:r=25:d={dur}"]
    else:
        src = ["-f", "lavfi", "-i", f"color={color}:s={size}:d={dur}:r=25"]
    subprocess.run(
        [FF, "-hide_banner", "-loglevel", "error", "-y",
         *src,
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
         "-t", str(dur), "-c:v", "libx264", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", path],
        check=True)
    return path


def _pixel(ffmpeg, path, t):
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
         "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True).stdout
    return tuple(raw[:3])


def _pump(app, cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            app.update()
        except Exception:  # noqa: BLE001  窗口已销毁
            break
        if cond():
            return True
        time.sleep(0.03)
    return cond()


# ---------------------------------------------------------------- 纯逻辑

class TestPure(unittest.TestCase):
    def test_self_output_names(self):
        yes = ["a_合并.mp4", "a_合并_2.mp4", "a_合并_2_2.mp4", "a_抢救.mp4", "a_抢救_2.mp4"]
        no = ["a.mp4", "a_抢救副本.mp4", "a_合并_2x.mp4", "a.mp4.part.mp4"]
        for n in yes:
            self.assertTrue(VM.is_self_output(n), n)
        for n in no:
            self.assertFalse(VM.is_self_output(n), n)
        self.assertTrue(VM.is_partial_output("x_合并.mp4.part.mp4"))
        self.assertFalse(VM.is_partial_output("x_合并.mp4"))

    def test_dedupe_out_paths_naming(self):
        d = tempfile.mkdtemp(prefix="vm16_name_", dir=TMP)
        open(os.path.join(d, "040_合并.mp4"), "wb").write(b"x")
        opts = VM.Options(root=d, out_mode="same")
        t1 = VM.Task("040", [], "", d)
        t2 = VM.Task("040", [], "", d)
        t1.out_path = VM.build_out_path("040", d, opts)
        t2.out_path = VM.build_out_path("040", d, opts)
        VM.dedupe_out_paths([t1, t2], opts)
        names = sorted(os.path.basename(t.out_path) for t in (t1, t2))
        self.assertEqual(names, ["040_合并_2.mp4", "040_合并_3.mp4"])
        self.assertTrue(all(VM.is_self_output(n) for n in names))

    def test_reorder_infos(self):
        infos = [VM.MediaInfo(path=p, duration=i + 1) for i, p in enumerate(["a.mp4", "b.mp4", "c.mp4"])]
        out = VM.reorder_infos(infos, ["c.mp4", "a.mp4", "b.mp4"])
        self.assertEqual([i.path for i in out], ["c.mp4", "a.mp4", "b.mp4"])
        self.assertEqual([i.duration for i in out], [3, 1, 2])
        # 新出现的片段（infos 里没有）用 probe_fn 补齐
        out2 = VM.reorder_infos(infos, ["d.mp4", "a.mp4"],
                                probe_fn=lambda p: VM.MediaInfo(path=p, duration=9))
        self.assertEqual([i.path for i in out2], ["d.mp4", "a.mp4"])
        self.assertEqual(out2[0].duration, 9)

    def test_collect_videos_skips_self_rescue_partial_and_bad_ts(self):
        d = tempfile.mkdtemp(prefix="vm16_collect_", dir=TMP)
        for n in ["a.mp4", "a_合并.mp4", "a_合并_2.mp4", "a_抢救.mp4",
                  "x_合并.mp4.part.mp4", "b.mkv"]:
            open(os.path.join(d, n), "wb").write(b"0" * 8)
        open(os.path.join(d, "server.ts"), "w", encoding="utf-8").write("export const a = 1;\n")
        ts = bytearray(189)
        ts[0] = 0x47
        ts[188] = 0x47
        open(os.path.join(d, "real.ts"), "wb").write(bytes(ts))
        st = {}
        found = sorted(os.path.basename(p) for p in VM.collect_videos(d, True, False, st))
        self.assertEqual(found, ["a.mp4", "b.mkv", "real.ts"])
        self.assertEqual(st["skipped"], 4)
        self.assertEqual(st["ignored_ts"], 1)

    def test_build_tasks_skips_generated(self):
        d = tempfile.mkdtemp(prefix="vm16_bt_", dir=TMP)
        for n in ["a.mp4", "a_合并.mp4", "a_抢救.mp4", "x_合并.mp4.part.mp4"]:
            open(os.path.join(d, n), "wb").write(b"0" * 8)
        opts = VM.Options(root=d, mode="folder")
        tasks = VM.build_tasks(opts)
        self.assertEqual(len(tasks), 1)
        self.assertEqual([os.path.basename(f) for f in tasks[0].files], ["a.mp4"])
        self.assertEqual(opts.skipped, 3)

    def test_old_ffmpeg_caps(self):
        caps_new = VM.ffmpeg_caps(FF) if os.path.isfile(FF) else {}
        if caps_new:
            self.assertTrue(caps_new.get("fps_mode"))
            self.assertTrue(caps_new.get("max_muxing_queue_size"))
        if HAS_KM:
            caps_old = VM.ffmpeg_caps(KM)
            self.assertFalse(caps_old.get("fps_mode"))
            self.assertFalse(caps_old.get("max_muxing_queue_size"))
            self.assertTrue(caps_old.get("sseof"))


@unittest.skipUnless(HAS_FF, "需要 ffmpeg")
class TestCheckCache(unittest.TestCase):
    def test_quick_does_not_block_deep_and_sig_invalidates(self):
        d = tempfile.mkdtemp(prefix="vm16_cache_", dir=TMP)
        clip = _make_clip(os.path.join(d, "c.mp4"), "red", 0.5)
        calls = []
        orig = VM.check_clip

        def counting(ffmpeg, path, deep=False, cancel=None):
            calls.append(bool(deep))
            return orig(ffmpeg, path, deep, cancel)

        VM.check_clip = counting
        try:
            cache = {}
            bad = VM.check_files_batch(FF, [clip], False, cache)
            self.assertEqual(bad, [])
            self.assertEqual(calls, [False])
            # 快速通过后，重复的快速体检应命中缓存
            VM.check_files_batch(FF, [clip], False, cache)
            self.assertEqual(calls, [False])
            # 深度体检不能被快速缓存挡住
            VM.check_files_batch(FF, [clip], True, cache)
            self.assertEqual(calls, [False, True])
            # 文件被改动后缓存失效
            os.utime(clip, (time.time() + 5, time.time() + 5))
            VM.check_files_batch(FF, [clip], False, cache)
            self.assertEqual(calls, [False, True, False])
        finally:
            VM.check_clip = orig


# ---------------------------------------------------------------- 合并/取消/兼容

@unittest.skipUnless(HAS_FF, "需要 ffmpeg")
class TestMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="vm16_merge_", dir=TMP)
        cls.red = _make_clip(os.path.join(cls.d, "c_red.mp4"), "red")
        cls.green = _make_clip(os.path.join(cls.d, "c_green.mp4"), "green")
        cls.blue = _make_clip(os.path.join(cls.d, "c_blue.mp4"), "blue")
        cls.big = _make_clip(os.path.join(cls.d, "c_big.mp4"), "testsrc2", 8.0, "640x360")

    def test_reorder_changes_output_order(self):
        infos = [VM.probe(FF, FP, p) for p in (self.red, self.green, self.blue)]
        new_files = [self.blue, self.red, self.green]
        new_infos = VM.reorder_infos(infos, new_files)
        out = os.path.join(self.d, "out_reorder.mp4")
        VM.merge_group(FF, new_infos, out,
                       VM.Options(root=self.d, ffprobe=FP, strategy="encode", quality="fast"),
                       None, None, lambda s: None)
        p0, p1, p2 = _pixel(FF, out, 0.5), _pixel(FF, out, 1.5), _pixel(FF, out, 2.5)
        self.assertGreater(p0[2], 150)   # 0~1s 蓝
        self.assertGreater(p1[0], 150)   # 1~2s 红
        self.assertGreater(p2[1], 80)    # 2~3s 绿
        self.assertFalse(os.path.exists(out + ".part.mp4"))

    def test_cancel_preset_and_midway(self):
        infos = [VM.probe(FF, FP, self.big) for _ in range(2)]
        opts = VM.Options(root=self.d, ffprobe=FP, strategy="encode", quality="normal")
        for mode, delay in (("preset", None), ("mid", 0.2)):
            cancel = threading.Event()
            out = os.path.join(self.d, f"out_cancel_{mode}.mp4")
            if delay is None:
                cancel.set()
            else:
                threading.Timer(delay, cancel.set).start()
            t0 = time.time()
            with self.assertRaises(VM.Cancelled):
                VM.merge_group(FF, infos, out, opts, None, cancel, lambda s: None)
            self.assertLess(time.time() - t0, 6.0)
            self.assertFalse(os.path.exists(out), mode)
            self.assertFalse(os.path.exists(out + ".part.mp4"), mode)

    def test_failure_leaves_no_partial(self):
        bad = [VM.MediaInfo(path=os.path.join(self.d, "nope.mp4"), duration=1.0,
                            width=160, height=120, vcodec="h264")]
        out = os.path.join(self.d, "out_fail.mp4")
        with self.assertRaises(Exception):
            VM.merge_group(FF, bad, out,
                           VM.Options(root=self.d, ffprobe=FP, strategy="encode"),
                           None, None, lambda s: None)
        self.assertFalse(os.path.exists(out))
        self.assertFalse(os.path.exists(out + ".part.mp4"))

    def test_success_writes_final_only(self):
        infos = [VM.probe(FF, FP, p) for p in (self.red, self.green)]
        out = os.path.join(self.d, "out_ok.mp4")
        VM.merge_group(FF, infos, out, VM.Options(root=self.d, ffprobe=FP, strategy="auto"),
                       None, None, lambda s: None)
        self.assertTrue(os.path.exists(out) and os.path.getsize(out) > 0)
        self.assertFalse(os.path.exists(out + ".part.mp4"))

    @unittest.skipUnless(HAS_KM, "需要老版 ffmpeg 做兼容测试")
    def test_old_ffmpeg_engine(self):
        infos = [VM.probe(KM, None, p) for p in (self.red, self.green)]
        self.assertTrue(VM.can_copy(infos))
        out_copy = os.path.join(self.d, "km_copy.mp4")
        VM.merge_group(KM, infos, out_copy,
                       VM.Options(root=self.d, ffprobe="", strategy="auto"), None, None,
                       lambda s: None)
        self.assertGreater(os.path.getsize(out_copy), 0)
        out_enc = os.path.join(self.d, "km_encode.mp4")
        VM.merge_group(KM, infos, out_enc,
                       VM.Options(root=self.d, ffprobe="", strategy="encode", quality="fast"),
                       None, None, lambda s: None)
        self.assertGreater(os.path.getsize(out_enc), 0)
        out_res = os.path.join(self.d, "km_rescue.mp4")
        VM.rescue_clip(KM, self.red, out_res, duration=1.0, quality="fast")
        self.assertGreater(os.path.getsize(out_res), 0)
        self.assertFalse(os.path.exists(out_res + ".part.mp4"))


# ---------------------------------------------------------------- 界面逻辑（真实 App 实例）

@unittest.skipUnless(HAS_TK and HAS_FF, "需要 tkinter 与 ffmpeg")
class TestGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gui_tmp = tempfile.mkdtemp(prefix="vm16_gui_", dir=TMP)
        cls.orig_app_dir = VM.app_dir
        VM.app_dir = lambda: cls.gui_tmp

    @classmethod
    def tearDownClass(cls):
        VM.app_dir = cls.orig_app_dir

    def setUp(self):
        for n in ("settings.json", "程序日志.txt"):
            p = os.path.join(self.gui_tmp, n)
            if os.path.exists(p):
                os.remove(p)
        captured = {}
        orig = tk.Tk.mainloop

        def fake_mainloop(self, n=0):
            captured["app"] = self

        tk.Tk.mainloop = fake_mainloop
        try:
            VM.run_gui()
        finally:
            tk.Tk.mainloop = orig
        self.app = captured["app"]
        self.app.withdraw()
        self.app.log = lambda m: None
        self.app.ffmpeg = FF
        self.app.ffprobe = FP

    def tearDown(self):
        try:
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _task(self, name, files=None):
        files = files or []
        return VM.Task(name=name, files=files, out_path=os.path.join(self.gui_tmp, name + "_合并.mp4"),
                       src_dir=self.gui_tmp, duration=sum(1 for _ in files), status="待处理")

    def test_remove_selected_keeps_rows_consistent(self):
        app = self.app
        app.tasks = [self._task(f"T{i}") for i in range(1, 5)]
        app._fill_tree()
        self.assertEqual(list(app.tree.get_children()), ["1", "2", "3", "4"])
        app.tree.selection_set("2")
        app.remove_selected()
        self.assertEqual(list(app.tree.get_children()), ["1", "2", "3"])
        names = [app.tree.item(str(i), "values")[1] for i in (1, 2, 3)]
        self.assertEqual(names, ["T1", "T3", "T4"])
        self.assertEqual([t.name for t in app.tasks], ["T1", "T3", "T4"])

    def test_apply_edit_reorders_infos(self):
        app = self.app
        files = ["a.mp4", "b.mp4", "c.mp4"]
        t = self._task("T", files)
        t.infos = [VM.MediaInfo(path=p) for p in files]
        app.tasks = [t]
        app._fill_tree()
        app._apply_edit(t, "新名字", ["c.mp4", "a.mp4", "b.mp4"])
        self.assertEqual(t.files, ["c.mp4", "a.mp4", "b.mp4"])
        self.assertEqual([i.path for i in t.infos], ["c.mp4", "a.mp4", "b.mp4"])
        self.assertTrue(os.path.basename(t.out_path).startswith("新名字"))

    def test_check_after_stop_resets_cancel(self):
        app = self.app
        app.auto = True
        app._skip_confirm = True
        d = tempfile.mkdtemp(prefix="vm16_chk_", dir=TMP)
        clip = _make_clip(os.path.join(d, "c.mp4"), "red", 0.5)
        app.tasks = [self._task("T", [clip])]
        app.cancel.set()          # 模拟上一次点过“停止”
        app.check_tasks()
        self.assertTrue(app.running)
        self.assertFalse(app.cancel.is_set())
        self.assertEqual(str(app.btn_stop["state"]), "normal")
        self.assertTrue(_pump(app, lambda: not app.running, 10.0))
        self.assertIn("体检结束", app.var_stat.get())

    def test_scan_async_and_start_in_background(self):
        app = self.app
        app.auto = True
        app._skip_confirm = True
        d = tempfile.mkdtemp(prefix="vm16_run_", dir=TMP)
        _make_clip(os.path.join(d, "c1.mp4"), "red", 1.0)
        _make_clip(os.path.join(d, "c2.mp4"), "green", 1.0)
        app.var_root.set(d)
        t0 = time.time()
        app.scan()
        self.assertLess(time.time() - t0, 0.5)   # 扫描立即返回，不阻塞界面
        self.assertTrue(app._scanning)
        self.assertTrue(_pump(app, lambda: not app._scanning, 10.0))
        self.assertEqual(len(app.tasks), 1)
        self.assertEqual(list(app.tree.get_children()), ["1"])
        app.start()
        self.assertTrue(app.running)
        self.assertTrue(_pump(app, lambda: not app.running, 40.0))
        out = app.tasks[0].out_path
        self.assertTrue(os.path.exists(out), out)
        self.assertFalse(os.path.exists(out + ".part.mp4"))
        self.assertIn("成功 1", app.var_stat.get())

    def test_close_while_running_waits_then_destroys(self):
        app = self.app
        app._skip_confirm = True
        app.running = True
        app._on_close()
        self.assertTrue(app._closing)
        self.assertTrue(app.cancel.is_set())
        app.running = False
        app._poll_close()
        try:
            alive = bool(app.winfo_exists())
        except Exception:  # noqa: BLE001
            alive = False
        self.assertFalse(alive)


if __name__ == "__main__":
    unittest.main(verbosity=2)
