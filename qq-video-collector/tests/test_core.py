"""核心逻辑单元测试：不依赖 QQ 运行，用临时目录模拟缓存。"""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqvc.archiver import Archiver, human_size, safe_name
from qqvc.collector import Collector
from qqvc.config import Config, VIDEO_EXTS
from qqvc.index import Index, file_sha256
from qqvc.scanner import is_stable, iter_videos


@pytest.fixture
def env(tmp_path):
    """搭建一个假的 QQ 环境：数据目录 + 配置。"""
    qq_dir = tmp_path / "Tencent Files" / "[QQ号已脱敏]"
    video_dir = qq_dir / "Video"
    video_dir.mkdir(parents=True)
    cfg = Config(
        raw={
            "qq_data_roots": [str(tmp_path / "Tencent Files")],
            "accounts": ["[QQ号已脱敏]"],
            "output_dir": str(tmp_path / "out"),
            "organize": "by_group",
            "date_folders": True,
            "min_size_kb": 1,
            "stable_seconds": 0,
            "baseline_epoch": 0,
        },
        base_dir=tmp_path,
    )
    return cfg, video_dir


def make_video(d: Path, name: str, size_kb: int = 200) -> Path:
    p = d / f"{name}.mp4"
    p.write_bytes(os.urandom(size_kb * 1024))
    return p


# --------------------------------------------------------------------------
class TestScanner:
    def test_iter_videos(self, env):
        cfg, vdir = env
        make_video(vdir, "REDACTED_HEX_VALUE")
        make_video(vdir, "REDACTED_HEX_VALUE")
        (vdir / "note.txt").write_text("x")
        vids = iter_videos(vdir, exts=cfg.video_exts)
        assert len(vids) == 2
        assert all(v.ext == ".mp4" for v in vids)

    def test_ignore_before(self, env):
        cfg, vdir = env
        p = make_video(vdir, "REDACTED_HEX_VALUE")
        old = time.time() - 9999
        os.utime(p, (old, old))
        vids = iter_videos(vdir, ignore_before=time.time() - 60)
        assert len(vids) == 0
        vids2 = iter_videos(vdir, ignore_before=0)
        assert len(vids2) == 1

    def test_is_stable(self, env):
        cfg, vdir = env
        p = make_video(vdir, "REDACTED_HEX_VALUE", size_kb=100)
        v = iter_videos(vdir)[0]
        assert is_stable(v, stable_seconds=0, min_size_kb=50)
        assert not is_stable(v, stable_seconds=3600, min_size_kb=50)

    def test_excluded_dirs(self, env):
        cfg, vdir = env
        sub = vdir / "thumbnails"
        sub.mkdir()
        make_video(vdir, "REDACTED_HEX_VALUE")
        make_video(sub, "REDACTED_HEX_VALUE")
        vids = iter_videos(vdir)
        assert len(vids) == 1  # thumbnails 里的被排除


class TestIndex:
    def test_seen_and_record(self, tmp_path):
        with Index(tmp_path / "idx.db") as idx:
            assert not idx.seen("abc")
            from qqvc.index import IndexRecord
            idx.record(IndexRecord("abc", "src", "dst", 100, 1.0, "sha", None, 1.0, "done"))
            assert idx.seen("abc")
            assert idx.sha256_taken("sha") is not None
            assert idx.stats() == {"done": 1}

    def test_sha256(self, tmp_path):
        p = tmp_path / "f.bin"
        p.write_bytes(b"hello world" * 1000)
        h = file_sha256(p)
        assert len(h) == 64
        h2 = file_sha256(p, limit=10)
        assert h2 != h


class TestArchiver:
    def test_safe_name(self):
        assert safe_name('a<b>c:"d/e\\f|g?h*i') == "a_b_c__d_e_f_g_h_i"
        assert safe_name("") == "unnamed"

    def test_human_size(self):
        assert human_size(512) == "512B"
        assert human_size(2048) == "2.0KB"

    def test_copy_with_retry(self, env):
        cfg, vdir = env
        p = make_video(vdir, "REDACTED_HEX_VALUE")
        v = iter_videos(vdir)[0]
        arch = Archiver(cfg)
        target = arch.build_target(v, "测试群", set())
        arch.copy(v, target)
        assert target.video.exists()
        assert target.video.stat().st_size == p.stat().st_size


class TestCollector:
    def test_full_flow(self, env):
        cfg, vdir = env
        p1 = make_video(vdir, "REDACTED_HEX_VALUE", 300)
        make_video(vdir, "REDACTED_HEX_VALUE", 100)
        col = Collector(cfg)
        stats = col.run_once()
        assert stats.scanned == 2
        assert stats.collected == 2
        assert stats.failed == 0
        # 输出按群/日期组织
        outs = list(Path(cfg.output_dir).rglob("*.mp4"))
        assert len(outs) == 2
        col.index.close()

    def test_incremental_dedup(self, env):
        cfg, vdir = env
        p = make_video(vdir, "REDACTED_HEX_VALUE")
        col = Collector(cfg)
        s1 = col.run_once()
        assert s1.collected == 1
        # 重跑：应该全部跳过（已 seen）
        s2 = col.run_once(include_existing=True)
        assert s2.collected == 0
        # 同名文件复制一份到另一个目录 → 名字相同，seen 跳过
        vdir2 = vdir.parent / "Video2"
        vdir2.mkdir()
        (vdir2 / p.name).write_bytes(p.read_bytes())
        cfg.raw["extra_source_dirs"] = [str(vdir2)]
        col2 = Collector(cfg)
        s3 = col2.run_once(include_existing=True)
        assert s3.collected == 0  # 名字相同被索引挡住
        col.index.close()

    def test_group_window(self, env):
        cfg, vdir = env
        make_video(vdir, "REDACTED_HEX_VALUE")
        now = time.time()
        col = Collector(cfg)
        col.set_group_window("游戏群", start=now - 100, end=now + 100)
        assert col.group_for_mtime(now) == "游戏群"
        assert col.group_for_mtime(now - 200) is None
        stats = col.run_once()
        outs = list(Path(cfg.output_dir).rglob("*.mp4"))
        # 归到了「游戏群」目录
        assert any("游戏群" in str(o) for o in outs)
        col.index.close()

    def test_small_files_skipped(self, env):
        cfg, vdir = env
        cfg.raw["min_size_kb"] = 500
        make_video(vdir, "REDACTED_HEX_VALUE", 100)
        col = Collector(cfg)
        stats = col.run_once()
        assert stats.skipped_small == 1
        col.index.close()

    def test_unstable_skipped(self, env):
        cfg, vdir = env
        cfg.raw["stable_seconds"] = 3600
        make_video(vdir, "REDACTED_HEX_VALUE")
        col = Collector(cfg)
        stats = col.run_once()
        assert stats.skipped_unstable == 1
        col.index.close()
