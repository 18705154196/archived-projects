# -*- coding: utf-8 -*-
"""core/voice.py —— 把聊天语音（SILK_V3）转成能直接双击播放的 MP3。

背景：QQ/微信的语音消息在磁盘上是 SILK 编码，扩展名常被写成 .amr，文件名是一串
客户端加密名（``$)RS(0[}R0%R2H16HK13CSF``）。直接拷出来既打不开也叫不出名字，
等于没保存。本模块负责：

* 认头：``#!SILK_V3``（可能前面带 1 字节长度前缀 ``0x02``）；
* 解码：优先用 ``pysilk``（纯 Python 扩展，随包分发）；
* 转码：用自带的 ``bin/ffmpeg.exe`` 出 64k mp3，体积约为 wav 的 1/6；
* 命名：``平台账号_日期_序号.mp3``（源文件没有发送人信息，只能到账号/日期粒度）；
* 记账：产物写进 ``out/音频/语音/<账号>/``，并生成 ``语音索引.csv``。

不改动 ``files`` 表，避免破坏等式闭合；只用只读方式读库。
"""
from __future__ import annotations

import csv
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from . import common, store, typer

__all__ = ["run", "silk_ok", "decode_to_mp3"]

CREATE_NO_WINDOW = 0x08000000
_SILK_TAG = b"#!SILK_V3"
_SILK_TAG_WB = b"#!SILK"
_LOCK = threading.Lock()


def _ffmpeg() -> str:
    """找 ffmpeg：环境变量 MH_FFMPEG > 程序目录 bin > 打包内部。"""
    env = os.environ.get("MH_FFMPEG", "")
    if env and os.path.isfile(common.lp(env)):
        return env
    for cand in (os.path.join(common.project_root(), "bin", "ffmpeg.exe"),
                 os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "ffmpeg.exe")):
        if os.path.isfile(common.lp(cand)):
            return os.path.abspath(cand)
    return common.resolve_exe("ffmpeg.exe", os.path.join("bin", "ffmpeg.exe")) or ""


def silk_ok(path: str) -> bool:
    """文件头是不是 SILK（允许 0x02/0x03 长度前缀）。"""
    try:
        with open(common.lp(path), "rb") as fh:
            head = fh.read(32)
    except OSError:
        return False
    return _SILK_TAG in head[:12] or _SILK_TAG_WB in head[:8]


def _decode_pcm(data: bytes, rate: int = 24000) -> bytes:
    """SILK → WAV 字节；pysilk 缺失/失败抛异常，由调用方降级。

    微信/QQ 的语音头是 ``<版本字节>#!SILK_V3``，版本字节有 0x02 也有 0x03。
    pysilk 只认 0x02，遇到 0x03 直接抛 "Not a valid silk_data" —— 统一改写成 0x02
    就能解（实测 0x03 的那批改完 100% 可解）。
    """
    import pysilk  # 延迟导入：没装时其它功能照常

    at = data.find(_SILK_TAG)
    if at >= 0:
        data = b"\x02" + data[at:]
    return pysilk.decode(data, to_wav=True, sample_rate=rate)


def decode_to_mp3(src: str, dst_mp3: str, *, bitrate: str = "64k") -> Tuple[bool, str]:
    """一个语音文件 → mp3。返回 (成功, 说明)。"""
    tmp_wav = dst_mp3 + ".tmp.wav"
    try:
        data = open(common.lp(src), "rb").read()
    except OSError as exc:
        return False, f"读源失败:{exc.__class__.__name__}"
    try:
        wav = _decode_pcm(data)
    except ImportError:
        return False, "缺少 pysilk（语音解码组件未安装）"
    except Exception as exc:  # noqa: BLE001 - 单条坏文件不该拖死整批
        return False, f"解码失败:{exc.__class__.__name__}"
    if len(wav) <= 44:
        return False, "解码结果为空"
    try:
        os.makedirs(os.path.dirname(common.lp(dst_mp3)) or ".", exist_ok=True)
        with open(common.lp(tmp_wav), "wb") as fh:
            fh.write(wav)
    except OSError as exc:
        return False, f"写临时 wav 失败:{exc.__class__.__name__}"
    ff = _ffmpeg()
    if not ff or not os.path.isfile(common.lp(ff)):
        os.remove(common.lp(tmp_wav))
        return False, "缺少 bin/ffmpeg.exe"
    os.makedirs(os.path.dirname(common.lp(dst_mp3)) or ".", exist_ok=True)
    cmd = [ff, "-y", "-loglevel", "error", "-i", common.unlp(tmp_wav),
           "-codec:a", "libmp3lame", "-b:a", bitrate, common.unlp(dst_mp3)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        os.remove(common.lp(tmp_wav))
        return False, f"ffmpeg 失败:{exc.__class__.__name__}"
    try:
        os.remove(common.lp(tmp_wav))
    except OSError:
        pass
    if r.returncode != 0 or not os.path.isfile(common.lp(dst_mp3)):
        return False, "ffmpeg 转码失败"
    return True, ""


def _account_of(src: str) -> str:
    """从源路径里挑出账号：``Tencent Files\\753151208`` / ``WeChat Files\\wxid_xxx``。"""
    parts = str(src).replace("/", "\\").split("\\")
    low = [p.lower() for p in parts]
    for key in ("tencent files", "wechat files", "xwechat_files"):
        if key in low:
            i = low.index(key)
            if i + 1 < len(parts):
                return common.safe_name(parts[i + 1]) or "unknown"
    return "unknown"


def _platform_of(src: str) -> str:
    low = str(src).lower()
    if "xwechat_files" in low or "wechat files" in low:
        return "微信"
    return "QQ"


def run(task_id: int, *, db_path: Optional[str] = None, out_root: Optional[str] = None,
        apply: bool = False, jobs: int = 8, log=print) -> int:
    """把一个任务里的 SILK 语音批量转成 mp3。``apply=False`` 只统计不动文件。"""
    db = store.Store(db_path) if db_path else store.Store()
    try:
        task = db.get_task(int(task_id))
        if not task:
            log(f"任务 {task_id} 不存在")
            return 2
        root = out_root or str(task.get("out_root") or "")
        log(f"任务 {task_id} 输出根：{root}")
        rows = [r for r in db.iter_files(int(task_id), states=["placed", "dup_merged", "skipped"])]
        cand: List[Dict[str, Any]] = []
        seen: Dict[Tuple[str, int], int] = {}
        for r in rows:
            if str(r.get("category") or "") != common.Category.AUDIO.value:
                continue
            src = str(r.get("src_path") or "")
            dst = str(r.get("dst_path") or "")
            probe = dst if (dst and os.path.exists(common.lp(dst))) else src
            if not probe or not os.path.exists(common.lp(probe)):
                continue
            if os.path.splitext(probe)[1].lower() not in (".amr", ".silk", ".aud", ".slk", ""):
                continue
            if not silk_ok(probe):
                continue
            # 同一个语音会同时出现「源」和「已落盘副本」两行；副本可能被 safe_name 改过名，
            # 文件名对不上，所以按内容 sha256 合并，优先用源（副本只是拷贝）。
            try:
                with open(common.lp(probe), "rb") as fh:
                    blob = fh.read()
            except OSError:
                continue
            import hashlib

            key = (len(blob), hashlib.sha256(blob).hexdigest())
            if key in seen:
                idx = seen[key]
                if cand[idx]["probe"] != src and probe == src:
                    cand[idx] = {"row": r, "probe": src}
                continue
            seen[key] = len(cand)
            cand.append({"row": r, "probe": probe})
        log(f"识别到 SILK 语音 {len(cand)} 个")
        if not cand:
            return 0
        if not apply:
            for c in cand[:10]:
                log(f"  [计划] {c['probe']}")
            log(f"共 {len(cand)} 个待转码；加 --apply 才会真正执行")
            return 0
        try:
            import pysilk  # noqa: F401
        except ImportError:
            log("缺少 pysilk，无法解码 SILK。请先安装：pip install pysilk-mod")
            return 3

        # 先按 (账号, 日期) 分组编号，保证名字稳定可读
        groups: Dict[Tuple[str, str], int] = {}
        plan: List[Tuple[Dict[str, Any], str]] = []
        for c in cand:
            r = c["row"]
            acc = _account_of(str(r.get("src_path") or ""))
            plat = _platform_of(str(r.get("src_path") or ""))
            tag = f"{plat}{acc}"
            mt = float(r.get("mtime") or 0)
            day = time.strftime("%Y%m%d", time.localtime(mt)) if mt > 0 else "未知日期"
            key = (tag, day)
            with _LOCK:
                groups[key] = groups.get(key, 0) + 1
                seq = groups[key]
            name = f"{common.safe_name(tag)}_{day}_{seq:03d}.mp3"
            plan.append((c, os.path.join(root, "音频", "语音", common.safe_name(tag), name)))

        ok_n = fail_n = 0
        failed: List[str] = []
        index_rows: List[List[str]] = []

        def _one(item):
            c, outp = item
            r = c["row"]
            good, why = decode_to_mp3(c["probe"], outp)
            if good:
                size = os.path.getsize(common.lp(outp))
                return True, outp, size, r
            return False, outp, why, r

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=max(1, int(jobs))) as ex:
            for good, outp, extra, r in ex.map(_one, plan):
                if good:
                    ok_n += 1
                    index_rows.append([
                        str(r.get("src_path") or ""), outp, str(extra),
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(float(r.get("mtime") or 0))),
                    ])
                else:
                    fail_n += 1
                    if len(failed) < 20:
                        failed.append(f"{os.path.basename(str(r.get('src_path') or ''))}: {extra}")
        cost = time.time() - t0
        idx = os.path.join(root, "音频", "语音", "语音索引.csv")
        try:
            os.makedirs(os.path.dirname(common.lp(idx)), exist_ok=True)
            with open(common.lp(idx), "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["原文件", "转出的mp3", "字节数", "时间"])
                w.writerows(index_rows)
        except OSError as exc:
            log(f"索引写入失败：{exc.__class__.__name__}")
        log(f"完成：成功 {ok_n} 个，失败 {fail_n} 个，用时 {cost:.1f} 秒")
        log(f"产物目录：{os.path.join(root, '音频', '语音')}")
        for x in failed:
            log(f"  失败 {x}")
        return 0 if fail_n == 0 else 1
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass