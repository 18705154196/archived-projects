"""HLS .ts 分片合并 / AES-128 加密分片解密合并 / 伪装成 .ts 的图片改名（供 GUI 与 CLI 调用）。

背景：手机缓存、下载器缓存里常有 5 秒一片的 .ts（MPEG-TS）。一个一个点开只能看几秒，
按顺序拼起来才是完整视频。同一批缓存目录里还混着：
  * 内容其实是 JPEG/PNG，名字却是 .ts —— 改名就能看；
  * AES-128 加密的 HLS 分片 —— 目录里通常躺着 ``0.key``、``10.key`` 这种 16 字节密钥文件，
    用 CBC（IV=分片序号）解开就是正常的 TS；
  * 文件头随机、连密钥都对不上的缓存 —— 谁也打不开，单独归堆。

分组必须按**源目录**（缓存目录），不能按落盘分卷——落盘是混装的，不同来源的片段会掉进
同一个「视频\\00X」，混着拼就成乱片。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Dict, List, Optional, Tuple

from . import common, store as store_mod

TS_SYNC = 0x47
IMG_HEAD = {b"\xff\xd8\xff": ".jpg", b"\x89PNG": ".png", b"GIF8": ".gif", b"BM": ".bmp"}


# ------------------------------------------------------------------ 小工具
def head_of(path: str, n: int = 8) -> bytes:
    try:
        with open(common.lp(path), "rb") as fh:
            return fh.read(n)
    except OSError:
        return b""


def is_ts(path: str) -> bool:
    """连续 3 个包都以 0x47 开头（每 188 字节一个包）才算真 TS。"""
    try:
        with open(common.lp(path), "rb") as fh:
            buf = fh.read(188 * 3)
    except OSError:
        return False
    return _ts_ok(buf)


def _ts_ok(buf: bytes) -> bool:
    if len(buf) < 188 * 2 + 1:
        return False
    return all(buf[i * 188] == TS_SYNC for i in range(len(buf) // 188))


def image_ext(path: str) -> str:
    h = head_of(path, 8)
    for sig, ext in IMG_HEAD.items():
        if h.startswith(sig):
            return ext
    return ""


def ffmpeg_exe() -> str:
    cfg = common.load_config()
    exe = str(((cfg.get("video") or {}).get("ffmpeg_exe")) or "bin\\ffmpeg.exe")
    if not os.path.isabs(exe):
        exe = os.path.join(common.project_root(), exe)
    return exe


def probe_duration(ff: str, path: str) -> float:
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", r.stderr or "")
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def seq_key(path: str):
    """分片的真实序号。落盘时同名会加 `` (2)``、`` (3)`` 去冲突，先剥掉再排。"""
    stem = os.path.basename(path)
    stem = re.sub(r" \(\d+\)$", "", os.path.splitext(stem)[0])
    return natural_key(stem)


def seq_no(path: str) -> int:
    k = seq_key(path)
    return k[1] if len(k) > 1 and isinstance(k[1], int) else -1


def merge_group(ff: str, files: List[str], out_path: str) -> Tuple[bool, float, str]:
    """按顺序拼接，返回 (成功, 时长秒, 说明)。

    v2.10 两处加固：
    * **成品可用就算成功**：分片常带时间戳跳变，ffmpeg 会以非 0 退出但仍然输出了
      完整可播的 mp4。旧版只看 returncode，把成品判成失败，几百个分片就留在原地了。
    * **无损拼接失败会升级重试**：先补 genpts/avoid_negative_ts，再不行就重编码。
    """
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    lst = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    err = ""
    try:
        for f in files:
            lst.write("file '%s'\n" % f.replace("'", "'\\''"))
        lst.close()
        attempts = [
            [ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", lst.name,
             "-c", "copy", "-movflags", "+faststart", out_path],
            [ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", lst.name,
             "-fflags", "+genpts", "-avoid_negative_ts", "make_zero",
             "-c", "copy", "-movflags", "+faststart", out_path],
        ]
        total = sum(os.path.getsize(x) for x in files if os.path.isfile(x))
        if total <= 3 * 1024 ** 3:                       # 小片子重编码成本可接受
            attempts.append([ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", lst.name,
                             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out_path])
        for cmd in attempts:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=14400)
            dur = probe_duration(ff, out_path) if os.path.isfile(out_path) else 0.0
            if dur > 0.5:
                return True, dur, ""
            if r.returncode != 0:
                bad = [ln for ln in (r.stderr or "").splitlines()
                       if ln.lower().startswith(("error", "[error]", "invalid", "conversion failed"))]
                err = (bad[-1] if bad else (r.stderr or "").strip().splitlines()[-1:] or [""])[0][-200:]
        return False, 0.0, err
    finally:
        try:
            os.unlink(lst.name)
        except OSError:
            pass


# ------------------------------------------------------------------ 解密
def keys_in(folder: str) -> List[Tuple[int, str, bytes]]:
    """收集目录里的 16 字节密钥文件，按文件名里的序号排序。"""
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for f in names:
        if not f.lower().endswith(".key"):
            continue
        fp = os.path.join(folder, f)
        try:
            if os.path.getsize(fp) != 16:
                continue
            with open(fp, "rb") as fh:
                blob = fh.read()
        except OSError:
            continue
        stem = os.path.splitext(f)[0]
        idx = int(stem) if stem.isdigit() else 0
        out.append((idx, f, blob))
    out.sort()
    return out


def _aes_cbc(key: bytes, iv: bytes, data: bytes) -> Optional[bytes]:
    try:
        from Crypto.Cipher import AES
    except Exception:                                    # 没装 pycryptodome 就解不了
        return None
    try:
        return AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    except ValueError:
        return None


def decrypt_one(path: str, keys, seq: int) -> Optional[bytes]:
    """返回解密后的字节；认不出就 None。IV 先按 HLS 规范用分片序号，再退回全零。"""
    try:
        with open(common.lp(path), "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if len(data) % 16:                                   # AES 密文必须整块
        return None
    for _idx, _name, key in keys:
        for iv in (seq.to_bytes(16, "big"), b"\x00" * 16):
            buf = _aes_cbc(key, iv, data)
            if buf and _ts_ok(buf):
                return buf
    return None


def sniff_encrypted(files: List[str], keys, sample: int = 3) -> bool:
    """抽几片试试能不能解；能解就当加密 HLS 组。"""
    if not keys:
        return False
    files = sorted(files, key=seq_key)
    for f in files[:sample]:
        if decrypt_one(f, keys, max(seq_no(f), 0)) is not None:
            return True
    return False


# ------------------------------------------------------------------ 主流程
_HEX_NAME = re.compile(r"^\.?[0-9a-fA-F]{16,}$")


def _group_name(src_dir: str) -> str:
    """给一组 HLS 分片起个看得懂的名字。

    手机 App 的缓存目录常是 ``.78c3128e6830a527efbd38132c6ccfcc`` 这种，
    直接拿来当文件名会变成一个「隐藏文件」，用户在资源管理器里根本看不见。
    """
    base = os.path.basename(os.path.normpath(str(src_dir))).strip(". ")
    if _HEX_NAME.match(os.path.basename(str(src_dir)).strip()) or (
            len(base) >= 16 and re.fullmatch(r"[0-9a-fA-F]+", base)):
        return "HLS_" + base[:8]
    return common.safe_name(base) or "HLS合并"


def run(task_id: int, db: str = "", apply: bool = False, keep: bool = False,
        log: Optional[Callable[[str], None]] = None) -> int:
    """整理一个任务里的 .ts。返回 0 表示正常。"""
    say = log or print
    if not db:
        db = os.path.join(common.project_root(), "data", "taskhub.db")

    cfg = common.load_config()
    st = store_mod.Store(db, cfg)
    task = st.get_task(task_id)
    if not task:
        say("任务不存在")
        return 2
    out_root = str(task["out_root"])
    ff = ffmpeg_exe()
    if not os.path.isfile(ff):
        say("找不到 ffmpeg: %s" % ff)
        return 2

    done_dirs = (os.path.join(out_root, "视频", "TS原片").lower(),)
    rows = [r for r in st.iter_files(task_id, states=["placed"])
            if str(r.get("dst_path") or "").lower().endswith(".ts")
            and os.path.isfile(str(r["dst_path"]))
            and not str(r["dst_path"]).lower().startswith(done_dirs)]
    say("带 .ts 的已落盘文件 %d 个" % len(rows))
    fid_of = {str(r["dst_path"]): int(r["id"]) for r in rows}

    groups: Dict[str, List[str]] = {}      # 明文 TS，按源目录
    imgs: List[Tuple[str, str]] = []       # 伪图片
    maybe: Dict[str, List[str]] = {}       # 解不开的，先按源目录攒着
    for r in rows:
        path = str(r["dst_path"])
        src_dir = os.path.dirname(str(r.get("src_path") or path))
        if is_ts(path):
            groups.setdefault(src_dir, []).append(path)
        elif image_ext(path):
            imgs.append((path, image_ext(path)))
        else:
            maybe.setdefault(src_dir, []).append(path)

    # 在「解不开」的那堆里找加密 HLS：源目录里有 .key，且抽片能解开
    enc_groups: Dict[str, List[str]] = {}
    junk: List[str] = []
    enc_keys: Dict[str, list] = {}
    for d, files in maybe.items():
        keys = keys_in(d) if os.path.isdir(d) else []
        if sniff_encrypted(files, keys):
            enc_groups[d] = files
            enc_keys[d] = keys
        else:
            junk.extend(files)

    say("  明文 TS 分片: %d 个，分属 %d 组" % (sum(len(v) for v in groups.values()), len(groups)))
    say("  加密 TS 分片: %d 个，分属 %d 组（用缓存目录里的 .key 解）"
        % (sum(len(v) for v in enc_groups.values()), len(enc_groups)))
    say("  其实是图片: %d 个（改名就能看）" % len(imgs))
    say("  实在认不出: %d 个（挪到 文档其他\\_无法识别的TS）" % len(junk))

    plan = []
    for d, files in sorted(groups.items()):
        files.sort(key=seq_key)
        series, cur, last = [], [], -1
        for f in files:
            n = seq_no(f)
            if cur and n <= last:                  # 序号回到 0 → 另一段视频
                series.append(cur)
                cur = []
            cur.append(f)
            last = n
        if cur:
            series.append(cur)
        for s in series:
            plan.append((d, s, sum(os.path.getsize(x) for x in s), False))

    enc_plan = []
    for d, files in sorted(enc_groups.items()):
        files.sort(key=seq_key)
        enc_plan.append((d, files, sum(os.path.getsize(x) for x in files)))

    for d, files, total, _enc in plan:
        say("  [明文] %-16s %3d 片  %6.1f MB  首片 %s"
            % (os.path.basename(d), len(files), total / 1048576.0, os.path.basename(files[0])))
    for d, files, total in enc_plan:
        say("  [加密] %-16s %3d 片  %6.1f MB  密钥 %s"
            % (os.path.basename(d), len(files), total / 1048576.0,
               ",".join(k[1] for k in enc_keys[d])))
    if not apply:
        say("\n（试运行，没有改动。加 --apply 才真合并）")
        st.close()
        return 0

    merged_dir = os.path.join(out_root, "视频", "合并")
    raw_dir = os.path.join(out_root, "视频", "TS原片")
    manifest = []

    def _move_raw(files, tag):
        moved = 0
        for f in files:
            dst = os.path.join(raw_dir, tag, os.path.basename(f))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                shutil.move(f, dst)
                moved += 1
                fid = fid_of.get(f)
                if fid:
                    st.mark_state(fid, "placed", dst_path=dst, category="视频",
                                  volume="视频/TS原片")
            except OSError as exc:
                say("   挪分片失败: %s %s" % (os.path.basename(f), exc))
        return moved

    # 1) 明文分片
    for d, files, _total, _e in plan:
        name = _group_name(d)
        out_mp4 = os.path.join(merged_dir, "%s_%s.mp4"
                               % (name, os.path.basename(files[0]).split(".")[0]))
        if os.path.isdir(merged_dir) and any(x.startswith(name + "_") for x in os.listdir(merged_dir)):
            say("跳过 %s：已经有合并成品" % name)
            continue
        say("合并 %d 片 → %s ..." % (len(files), os.path.basename(out_mp4)))
        ok, dur, err = merge_group(ff, files, out_mp4)
        if not ok:
            say("   失败: %s" % err)
            continue
        pretty = os.path.join(merged_dir, "%s_%d分%02d秒.mp4"
                              % (name, int(dur // 60), int(dur % 60)))
        try:
            if os.path.abspath(pretty) != os.path.abspath(out_mp4):
                os.replace(out_mp4, pretty)
                out_mp4 = pretty
        except OSError:
            pass
        say("   完成 %s，时长 %.1f 秒（%.1f MB）"
            % (os.path.basename(out_mp4), dur, os.path.getsize(out_mp4) / 1048576.0))
        manifest.append({"mp4": out_mp4, "segments": len(files),
                         "duration_s": round(dur, 2), "encrypted": False})
        _move_raw(files, name)

    # 2) 加密分片：解密到临时目录，再拼接
    for d, files, _total in enc_plan:
        name = common.safe_name(os.path.basename(d) or "TS解密合并")
        if os.path.isdir(merged_dir) and any(x.startswith(name + "_") for x in os.listdir(merged_dir)):
            say("跳过 %s：已经有解密成品" % name)
            continue
        tmp = tempfile.mkdtemp(prefix="tsdec_")
        plain = []
        failed = 0
        try:
            say("解密 %d 片（%s）..." % (len(files), os.path.basename(d)))
            for f in files:
                seq = max(seq_no(f), 0)
                buf = decrypt_one(f, enc_keys[d], seq)
                if buf is None:
                    failed += 1
                    continue
                tp = os.path.join(tmp, "%06d.ts" % seq)
                with open(tp, "wb") as fh:
                    fh.write(buf)
                plain.append(tp)
            if not plain:
                say("   一片都没解开，保持原样")
                continue
            out_mp4 = os.path.join(merged_dir, "%s_解密.mp4" % name)
            ok, dur, err = merge_group(ff, plain, out_mp4)
            if not ok:
                say("   合并失败: %s" % err)
                continue
            say("   完成 %s，时长 %.1f 秒（%.1f MB），%d 片解不开已跳过"
                % (os.path.basename(out_mp4), dur, os.path.getsize(out_mp4) / 1048576.0, failed))
            manifest.append({"mp4": out_mp4, "segments": len(plain),
                             "duration_s": round(dur, 2), "encrypted": True,
                             "keys": [k[1] for k in enc_keys[d]], "failed_segments": failed})
            # 密钥留一份：源目录将来被删了也能复现（放 report 下，不污染视频目录的件数）
            kdst = os.path.join(out_root, "report", "TS合并_密钥", name)
            os.makedirs(kdst, exist_ok=True)
            for _i, kname, blob in enc_keys[d]:
                with open(os.path.join(kdst, kname), "wb") as fh:
                    fh.write(blob)
            _move_raw(files, os.path.basename(d))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # 3) 伪图片改名
    renamed, rename_map = 0, {}
    for path, ext in imgs:
        newp = os.path.splitext(path)[0] + ext
        n = 2
        while os.path.exists(newp):
            newp = os.path.splitext(path)[0] + "_%d%s" % (n, ext)
            n += 1
        try:
            os.rename(path, newp)
            renamed += 1
            rename_map[path] = newp
            fid = fid_of.get(path)
            if fid:
                st.mark_state(fid, "placed", dst_path=newp)
        except OSError:
            pass
    say("改名的伪图片: %d 个" % renamed)

    # 4) 实在认不出的归堆
    trash_dir = os.path.join(out_root, "文档其他", "_无法识别的TS")
    moved_junk = 0
    for path in junk:
        dst = os.path.join(trash_dir, os.path.basename(path))
        if os.path.abspath(dst) == os.path.abspath(path):
            continue                                  # 已经在归堆目录里，别自己搬自己
        stem, ext = os.path.splitext(os.path.basename(path))
        n = 2
        while os.path.exists(dst):
            dst = os.path.join(trash_dir, "%s_%d%s" % (stem, n, ext))   # 后缀不能丢
            n += 1
        try:
            os.makedirs(trash_dir, exist_ok=True)
            shutil.move(path, dst)
            moved_junk += 1
            rename_map[path] = dst
            fid = fid_of.get(path)
            if fid:
                st.mark_state(fid, "placed", dst_path=dst, category="文档其他",
                              volume="文档其他/_无法识别的TS")
        except OSError:
            pass
    say("挪走的垃圾 .ts: %d 个 → %s" % (moved_junk, trash_dir))

    # 5) 清单合并写入，重跑不冲掉历史
    rdir = os.path.join(out_root, "report")
    os.makedirs(rdir, exist_ok=True)
    man_path = os.path.join(rdir, "TS合并清单.json")
    old = {}
    if os.path.isfile(man_path):
        try:
            with open(man_path, encoding="utf-8") as fh:
                old = json.load(fh)
        except Exception:
            old = {}
    if manifest or renamed or moved_junk:
        with open(man_path, "w", encoding="utf-8") as fh:
            json.dump({"merged": list(old.get("merged") or []) + manifest,
                       "renamed_images": renamed or int(old.get("renamed_images") or 0),
                       "junk_moved": moved_junk or int(old.get("junk_moved") or 0),
                       "rename_map": dict(old.get("rename_map") or {}, **rename_map)},
                      fh, ensure_ascii=False, indent=2)
    say("\n合并结果 %d 个 mp4，清单写在 report\\TS合并清单.json" % len(manifest))

    fixed = align_rows(st, task_id, out_root)
    if fixed:
        say("库里对齐 %d 条 .ts 记录" % fixed)
    st.close()
    return 0


def align_rows(st, task_id: int, out_root: str) -> int:
    """把库里 dst_path 已失效的 .ts 记录，按缓存目录名 + 文件名 + 大小重新钉到磁盘。"""
    seg, junk = {}, {}
    td = os.path.join(out_root, "视频", "TS原片")
    jd = os.path.join(out_root, "文档其他", "_无法识别的TS")
    if os.path.isdir(td):
        for d in os.listdir(td):
            dd = os.path.join(td, d)
            if os.path.isdir(dd):
                for f in os.listdir(dd):
                    seg[(d, f)] = os.path.join(dd, f)
    if os.path.isdir(jd):
        for f in os.listdir(jd):
            junk[f] = os.path.join(jd, f)
    n = 0
    for r in st.iter_files(task_id, states=["placed"]):
        path = str(r.get("dst_path") or "")
        if not path.lower().endswith(".ts") or os.path.exists(path):
            continue
        base = os.path.basename(path)
        grp = ""
        for part in str(r.get("src_path") or "").replace("/", "\\").split("\\"):
            if part.startswith(".") and len(part) == 33:
                grp = part
        if (grp, base) in seg and _same_size(seg[(grp, base)], r):
            st.mark_state(int(r["id"]), "placed", dst_path=seg[(grp, base)],
                          category="视频", volume="视频/TS原片")
            n += 1
        elif base in junk and _same_size(junk[base], r):
            st.mark_state(int(r["id"]), "placed", dst_path=junk[base],
                          category="文档其他", volume="文档其他/_无法识别的TS")
            n += 1
    return n


def _same_size(path: str, row) -> bool:
    """同名不同物：光看文件名会把垃圾记录钉到真分片上，必须比对大小。"""
    try:
        return os.path.getsize(path) == int(row.get("size") or -1)
    except OSError:
        return False