"""核心归集引擎：扫描 -> 过滤 -> 去重 -> 归档 -> 记账。

设计要点
--------
* 增量：只处理「上次运行之后新出现的」文件（首次运行可用 --all 收存量）。
* 稳定：文件写入停止超过 stable_seconds 才搬运，避免搬走半截视频。
* 去重：源文件名唯一 + 大小 + 头部 SHA-256，跨账号/跨目录只存一份。
* 群归集：QQ 数据库加密、无法直接取群号，改用「时段打标」——
  通过 group_sessions 记录「某个时间窗内用户在哪个群」，落在该窗口
  内的新视频就归到那个群。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .archiver import Archiver, human_size, safe_name
from .config import AccountInfo, Config, discover_accounts, mark_active
from .index import Index, IndexRecord, file_sha256, signature
from .scanner import VideoFile, is_stable, iter_videos


@dataclass
class RunStats:
    scanned: int = 0
    candidate: int = 0
    collected: int = 0
    duplicates: int = 0
    skipped_unstable: int = 0
    skipped_small: int = 0
    failed: int = 0
    bytes_total: int = 0
    started: float = field(default_factory=time.time)

    def summary(self) -> str:
        dur = time.time() - self.started
        return (
            f"扫描 {self.scanned} 个视频，候选 {self.candidate} 个，"
            f"归集 {self.collected} 个（{human_size(self.bytes_total)}），"
            f"重复跳过 {self.duplicates}，未写完 {self.skipped_unstable}，"
            f"过小 {self.skipped_small}，失败 {self.failed}，耗时 {dur:.1f}s"
        )


class Collector:
    def __init__(self, cfg: Config, index: Index | None = None):
        self.cfg = cfg
        self.index = index or Index(self.cfg.base_dir / "config" / "index.db")
        self.archiver = Archiver(cfg)
        self._last_scan_cursor = 0.0

    # ------------------------------------------------------------------
    # 群时段打标
    # ------------------------------------------------------------------
    def set_group_window(self, group: str, start: float | None = None, end: float | None = None) -> None:
        """记录「某群」的时间窗，之后落在窗内的视频归到该群。

        最简单用法：切群时执行一次 `qqvc group 群名`，窗口从此刻开始，
        到下一次切群为止。也可以显式传 start/end 补录历史时段。
        """
        s = start if start is not None else time.time()
        e = end if end is not None else s + 3600 * 12  # 默认半天后失效
        sessions = self.cfg.raw.setdefault("group_sessions", [])
        # 截断上一条未结束的窗口
        for sess in sessions:
            if sess.get("end", 0) > s and ".auto" not in sess:
                sess["end"] = s
        sessions.append({"group": group, "start": s, "end": e, "auto": True})
        self.cfg.save()

    def group_for_mtime(self, mtime: float) -> str | None:
        """把文件时间落到某个群窗口里。"""
        # 1) 显式映射（用户手工指定文件名前缀 -> 群）
        for prefix, g in self.cfg.group_mappings.items():
            if prefix and prefix in str(mtime):
                return g
        # 2) 时段窗口：取最贴近的那个
        best: tuple[float, str] | None = None
        for sess in self.cfg.raw.get("group_sessions", []):
            s, e, g = sess.get("start", 0), sess.get("end", 0), sess.get("group")
            if not g or not (s <= mtime <= e):
                continue
            dist = abs(mtime - s)
            if best is None or dist < best[0]:
                best = (dist, g)
        return best[1] if best else None

    # ------------------------------------------------------------------
    def accounts(self) -> list[AccountInfo]:
        accs = discover_accounts(self.cfg)
        mark_active(accs)
        return accs

    def source_dirs(self) -> list[tuple[Path, str]]:
        """返回 (目录, 账号) 列表。"""
        out: list[tuple[Path, str]] = []
        for acc in self.accounts():
            if self._ignore_account(acc):
                continue
            for d in acc.display_sources:
                out.append((d, acc.qq))
        for extra in self.cfg.extra_source_dirs:
            if extra.is_dir():
                out.append((extra, ""))
        return out

    def _ignore_account(self, acc: AccountInfo) -> bool:
        ignored = [str(x) for x in (self.cfg.raw.get("ignore_accounts") or [])]
        return acc.qq in ignored

    # ------------------------------------------------------------------
    def run_once(
        self,
        include_existing: bool = False,
        dry_run: bool = False,
        group: str | None = None,
        verbose: bool = True,
    ) -> RunStats:
        stats = RunStats()
        cfg = self.cfg
        taken: set[str] = set()

        ignore_before = 0.0 if include_existing else cfg.baseline_epoch
        dirs = self.source_dirs()
        if not dirs:
            if verbose:
                print("[!] 没有找到任何 QQ 视频缓存目录，请检查 config.json 的 qq_data_roots。")
            return stats

        for src_dir, account in dirs:
            videos = iter_videos(
                src_dir,
                exts=cfg.video_exts,
                recursive=True,
                ignore_before=ignore_before,
            )
            stats.scanned += len(videos)
            if verbose:
                print(f"· 扫描 {src_dir}  ({len(videos)} 个视频)")

            for v in videos:
                v.account = account
                if self.index.seen(v.name):
                    continue
                if v.size < cfg.min_size_kb * 1024:
                    stats.skipped_small += 1
                    continue
                if not is_stable(v, cfg.stable_seconds, cfg.min_size_kb):
                    stats.skipped_unstable += 1
                    continue

                stats.candidate += 1

                # 去重：同名同大小已归集过 -> 跳过
                head = file_sha256(v.path, limit=512 * 1024)
                sig = signature(v.name, v.size, head)
                dup = self.index.sha256_taken(sig)
                if dup is not None:
                    stats.duplicates += 1
                    if verbose:
                        print(f"    重复 {v.name}{v.ext} -> 已有 {Path(dup.dst_path or '').name}")
                    self._record(v, None, None, sig, "skipped", group)
                    continue

                g = group or self.group_for_mtime(v.mtime)
                t = self.archiver.build_target(v, g, taken)

                if dry_run:
                    print(f"   + [演练] {v.name}{v.ext}  {human_size(v.size)} -> {t.video}")
                    stats.collected += 1
                    stats.bytes_total += v.size
                    continue

                try:
                    self.archiver.copy(v, t)
                except OSError as e:
                    stats.failed += 1
                    self._record(v, None, g, sig, "failed", group)
                    if verbose:
                        print(f"   [X] 失败 {v.name}{v.ext}: {e}")
                    continue

                stats.collected += 1
                stats.bytes_total += v.size
                self._record(v, t.video, g, sig, "done", group)
                if verbose:
                    print(f"   [OK] {t.video.relative_to(self.archiver.out)}  {human_size(v.size)}")

        if stats.collected and not dry_run:
            self.index.log_event("run", stats.summary())
        return stats

    # ------------------------------------------------------------------
    def _record(self, v: VideoFile, dst: Path | None, group: str | None,
                sha: str, status: str, forced_group: str | None) -> None:
        self.index.record(
            IndexRecord(
                name=v.name,
                src_path=str(v.path),
                dst_path=str(dst) if dst else None,
                size=v.size,
                mtime=v.mtime,
                sha256=sha,
                group_name=group or forced_group,
                collected_at=time.time(),
                status=status,
            )
        )

    # ------------------------------------------------------------------
    def set_baseline(self, when: float | None = None, include_existing: bool = False) -> float:
        """设定增量游标：只处理此刻之后的新文件。"""
        if include_existing:
            epoch = 0.0
        elif when is not None:
            epoch = when
        else:
            # 用一个略早于当前的时间，避免漏掉刚刚落地的文件
            epoch = time.time() - 300
        self.cfg.raw["baseline_epoch"] = epoch
        self.cfg.save()
        return epoch

    def baseline_desc(self) -> str:
        ep = self.cfg.baseline_epoch
        if not ep:
            return "全量（包含所有历史文件）"
        return datetime.fromtimestamp(ep).strftime("%Y-%m-%d %H:%M:%S") + " 之后的新文件"

    # ------------------------------------------------------------------
    # “转发给自己”提取模式
    # ------------------------------------------------------------------
    def run_self(
        self,
        since: float,
        until: float | None = None,
        event_label: str | None = None,
        dry_run: bool = False,
        verbose: bool = True,
    ) -> RunStats:
        """把「某时间窗内」出现在 QQ 缓存里的视频抽出来，存到专属目录。

        典型用法：你在群里看到记录 -> 转发给自己 -> 运行 `qqvc self --after <时间>`。
        QQ 在转发/打开时会把记录里的视频下载进 Video\\，本命令按时间窗把它们全部
        复制出来（带 manifest），避免服务器过期后打不开。

        对「只有封面、没下完整视频」的项，会把缩略图存成 `待下载_NNN.png` 占位，
        让你知道还有哪些视频需要回到 QQ 里点开/播放一下才能下载。
        """
        import json

        cfg = self.cfg
        stats = RunStats()

        ev = safe_name(event_label) if event_label else datetime.fromtimestamp(since).strftime("%Y-%m-%d_%H-%M")
        dest_root = cfg.output_dir / "转发给自己" / ev
        dest_root.mkdir(parents=True, exist_ok=True)
        pending_dir = dest_root / "待下载封面"
        pending_dir.mkdir(parents=True, exist_ok=True)

        manifest: list[dict] = []
        seq = 0
        pending_seq = 0

        dirs = self.source_dirs()
        if not dirs:
            if verbose:
                print("[!] 没有找到任何 QQ 视频缓存目录，请检查 config.json 的 qq_data_roots。")
            return stats

        # ---- 1) 完整视频（mp4 等） ----
        mp4_stems: set[str] = set()
        for src_dir, account in dirs:
            videos = iter_videos(src_dir, exts=cfg.video_exts, recursive=True, ignore_before=since)
            videos = [v for v in videos if not (until and v.mtime > until)]
            stats.scanned += len(videos)
            if verbose and videos:
                print(f"· 扫描 {src_dir}  ({len(videos)} 个视频，时间窗 {datetime.fromtimestamp(since):%H:%M}"
                      + (f"~{datetime.fromtimestamp(until):%H:%M}" if until else " 之后") + ")")

            for v in videos:
                v.account = account
                if self.index.seen(v.name):
                    continue
                if v.size < cfg.min_size_kb * 1024:
                    stats.skipped_small += 1
                    continue
                if not is_stable(v, cfg.stable_seconds, cfg.min_size_kb):
                    stats.skipped_unstable += 1
                    continue

                stats.candidate += 1
                head = file_sha256(v.path, limit=512 * 1024)
                sig = signature(v.name, v.size, head)
                dup = self.index.sha256_taken(sig)
                if dup is not None:
                    stats.duplicates += 1
                    if verbose:
                        print(f"    重复 {v.name}{v.ext}")
                    self._record(v, None, "转发给自己", sig, "skipped", None)
                    continue

                seq += 1
                stem = f"{seq:03d}{v.ext}"
                dst = dest_root / stem
                cover_dst = dest_root / f"{seq:03d}.png" if v.cover else None

                if dry_run:
                    print(f"   + [演练] {v.name}{v.ext}  {human_size(v.size)} -> {dst.relative_to(cfg.output_dir)}")
                    stats.collected += 1
                    stats.bytes_total += v.size
                    continue

                try:
                    self.archiver._copy_one(v.path, dst)
                    if v.cover and cover_dst:
                        try:
                            self.archiver._copy_one(v.cover, cover_dst)
                        except OSError:
                            pass
                except OSError as e:
                    stats.failed += 1
                    self._record(v, None, "转发给自己", sig, "failed", None)
                    if verbose:
                        print(f"   [X] 失败 {v.name}{v.ext}: {e}")
                    continue

                stats.collected += 1
                stats.bytes_total += v.size
                self._record(v, dst, "转发给自己", sig, "done", None)
                mp4_stems.add(v.name)
                manifest.append({
                    "seq": seq,
                    "type": "video",
                    "file": stem,
                    "original_name": v.name,
                    "ext": v.ext,
                    "size": v.size,
                    "mtime": v.mtime,
                    "mtime_str": datetime.fromtimestamp(v.mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "sha256": sig,
                })
                if verbose:
                    print(f"   [OK] {dst.relative_to(cfg.output_dir)}  {human_size(v.size)}")

        # ---- 2) 仅封面（未下载完整视频）的占位缩略图 ----
        pending_found = 0
        for src_dir, account in dirs:
            covers = iter_videos(src_dir, exts={".png"}, recursive=True, ignore_before=since)
            covers = [c for c in covers if not (until and c.mtime > until)]
            for c in covers:
                if c.name in mp4_stems:
                    continue  # 已有完整视频，跳过其封面
                if self.index.seen(c.name):
                    continue
                pending_seq += 1
                pending_found += 1
                dst = pending_dir / f"待下载_{pending_seq:03d}_{c.name[:8]}.png"
                if dry_run:
                    print(f"   + [演练·待下载占位] {c.name}.png -> {dst.relative_to(cfg.output_dir)}")
                    continue
                try:
                    self.archiver._copy_one(c.path, dst)
                    self.index.record(
                        IndexRecord(name=c.name, src_path=str(c.path), dst_path=str(dst),
                                    size=c.size, mtime=c.mtime, sha256="pending:" + c.name,
                                    group_name="转发给自己", collected_at=time.time(), status="pending"))
                    manifest.append({
                        "seq": pending_seq,
                        "type": "pending_cover",
                        "file": dst.name,
                        "original_name": c.name,
                        "mtime": c.mtime,
                        "mtime_str": datetime.fromtimestamp(c.mtime).strftime("%Y-%m-%d %H:%M:%S"),
                        "note": "仅缓存了封面，完整视频还在服务器，请在 QQ 里点开此视频触发下载后重跑 self",
                    })
                except OSError:
                    pass

        if pending_found and verbose:
            print(f"   [!] 另有 {pending_found} 个视频只有封面（未下载），已存缩略图到 待下载封面/，请在 QQ 中点开它们后重跑。")

        if (manifest or pending_found) and not dry_run:
            (dest_root / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._save_self_cursor(until or (max([m["mtime"] for m in manifest] + [since])))
            self.index.log_event("self", stats.summary() + f" / 待下载占位 {pending_found}")
        return stats

    # ------------------------------------------------------------------
    # 协议端（icqq / OneBot）下载归集
    # ------------------------------------------------------------------
    def ingest_proto_file(
        self,
        src: Path,
        group: str,
        date: str | None = None,
        orig_name: str | None = None,
        dry_run: bool = False,
        verbose: bool = True,
    ) -> str:
        """把协议端下载的一个视频文件归并进 output/协议端/<群>/<日期>/，去重后记账。

        返回状态：done | dup | skipped_small | failed | missing | dry
        由 bot.js 在每次下载后调用（qqvc proto-record），也可由 `qqvc proto` 批量扫 inbox。
        """
        if not src.exists():
            return "missing"
        size = src.stat().st_size
        mtime = src.stat().st_mtime
        name = safe_name(orig_name) if orig_name else src.stem
        ext = src.suffix.lower() or ".mp4"
        head = file_sha256(src, limit=512 * 1024)
        sig = signature(name, size, head)

        if self.index.sha256_taken(sig):
            if verbose:
                print(f"    重复 {name}")
            self.index.record(
                IndexRecord(name=name, src_path=str(src), dst_path=None, size=size,
                            mtime=mtime, sha256=sig, group_name=group,
                            collected_at=time.time(), status="skipped"))
            # 重复项：output 里已有同一份，中转文件可以删
            if self.cfg.cleanup_inbox_after_archive:
                try:
                    src.unlink()
                    meta = src.with_name(src.name + ".meta.json")
                    if meta.is_file():
                        meta.unlink()
                except OSError:
                    pass
            return "dup"
        if size < self.cfg.min_size_kb * 1024:
            return "skipped_small"

        date = date or datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        taken: set[str] = set()
        dst = self.archiver.proto_target(group, date, taken, ext, orig_name=name)

        if dry_run:
            print(f"   + [演练] {name}  {human_size(size)} -> {dst.relative_to(self.archiver.out)}")
            return "dry"

        try:
            self.archiver._copy_one(src, dst)
        except OSError as e:
            if verbose:
                print(f"   [X] 失败 {name}: {e}")
            return "failed"

        if verbose:
            print(f"   [OK] {dst.relative_to(self.archiver.out)}  {human_size(size)}")
        self.index.record(
            IndexRecord(name=name, src_path=str(src), dst_path=str(dst), size=size,
                        mtime=mtime, sha256=sig, group_name=group,
                        collected_at=time.time(), status="done"))
        # 归档成功 -> 删掉 inbox 里的中间文件。
        # inbox 只是下载中转站；不删的话同一个视频会在 inbox 和 output 各存一份，
        # 白白多占一倍磁盘。只有确认归档成功（复制完成 + 索引已写）才删。
        if self.cfg.cleanup_inbox_after_archive:
            try:
                src.unlink()
                meta = src.with_name(src.name + ".meta.json")
                if meta.is_file():
                    meta.unlink()
            except OSError:
                pass
        return "done"

    def run_proto(self, inbox: Path, dry_run: bool = False, verbose: bool = True) -> RunStats:
        """批量扫 inbox 目录，把协议端下载的视频归并入库（去重）。"""
        stats = RunStats()
        if not inbox.is_dir():
            if verbose:
                print(f"[!] inbox 目录不存在：{inbox}")
            return stats
        import json
        video_files = sorted(
            p for p in inbox.iterdir()
            if p.is_file() and p.suffix.lower() in self.cfg.video_exts
        )
        if verbose:
            print(f"· 扫描 inbox {inbox}  ({len(video_files)} 个视频)")
        for f in video_files:
            meta = inbox / (f.name + ".meta.json")
            group = "协议端"
            date = None
            orig = None
            if meta.is_file():
                try:
                    m = json.loads(meta.read_text(encoding="utf-8"))
                    group = m.get("group_name") or m.get("group") or "协议端"
                    date = m.get("date")
                    orig = m.get("orig_name") or m.get("fid")
                except (ValueError, OSError):
                    pass
            status = self.ingest_proto_file(f, group, date, orig, dry_run=dry_run, verbose=verbose)
            stats.scanned += 1
            if status == "done":
                stats.collected += 1
                stats.bytes_total += f.stat().st_size
            elif status == "dup":
                stats.duplicates += 1
            elif status == "failed":
                stats.failed += 1
        if stats.collected and not dry_run:
            self.index.log_event("proto", stats.summary())
        return stats

    # ---- 转发给自己模式的增量游标 ----
    def _self_cursor_path(self) -> Path:
        return self.cfg.base_dir / "config" / "self_cursor.txt"

    def load_self_cursor(self) -> float:
        p = self._self_cursor_path()
        try:
            return float(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0

    def _save_self_cursor(self, epoch: float) -> None:
        self._self_cursor_path().write_text(str(epoch), encoding="utf-8")
