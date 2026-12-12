"""协议端归并（proto）的单元测试。"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from qqvc.config import Config
from qqvc.collector import Collector


def _make_cfg(tmp: Path) -> Config:
    cfg = Config(
        raw={
            "output_dir": str(tmp / "output"),
            "min_size_kb": 0,  # 测试里用极小文件，关掉大小门槛
            "organize": "by_group",
            "date_folders": True,
            "video_extensions": ["mp4"],
        },
        base_dir=tmp,
    )
    return cfg


def _write_video(path: Path, size: int = 2048) -> None:
    path.write_bytes(b"\x00" * size)


def test_run_proto_ingest_and_dedup():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg = _make_cfg(tmp)
        inbox = tmp / "proto" / "inbox"
        inbox.mkdir(parents=True)

        # 两个视频：同群同日期，不同 fid（应各自入库）
        v1 = inbox / "20261019_aaaa.mp4"
        v2 = inbox / "20261019_bbbb.mp4"
        _write_video(v1)
        _write_video(v2)
        (v1.parent / "20261019_aaaa.mp4.meta.json").write_text(
            json.dumps({"group_name": "测试群", "date": "2026-10-19", "fid": "<已脱敏>"}),
            encoding="utf-8",
        )
        (v2.parent / "20261019_bbbb.mp4.meta.json").write_text(
            json.dumps({"group_name": "测试群", "date": "2026-10-19", "fid": "<已脱敏>"}),
            encoding="utf-8",
        )

        col = Collector(cfg)
        stats1 = col.run_proto(inbox, verbose=False)
        col.index.close()
        assert stats1.collected == 2, stats1.summary()
        out_dir = cfg.output_dir / "协议端" / "测试群" / "2026-10-19"
        files = list(out_dir.glob("*.mp4"))
        assert len(files) == 2, f"应有 2 个文件，实际 {len(files)}"

        # 重复跑：应全部判重，不再新增文件
        col2 = Collector(cfg)
        stats2 = col2.run_proto(inbox, verbose=False)
        col2.index.close()
        assert stats2.duplicates == 2, stats2.summary()
        assert stats2.collected == 0
        assert len(list(out_dir.glob("*.mp4"))) == 2

        # 单文件 proto-record 接口
        v3 = inbox / "20261019_cccc.mp4"
        _write_video(v3)
        col3 = Collector(cfg)
        st = col3.ingest_proto_file(v3, "测试群", "2026-10-19", "{CCCC}.mp4", verbose=False)
        col3.index.close()
        assert st == "done", st
        assert len(list(out_dir.glob("*.mp4"))) == 3


def test_proto_record_small_skipped():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg = _make_cfg(tmp)
        cfg.raw["min_size_kb"] = 1  # 1KB 门槛
        inbox = tmp / "proto" / "inbox"
        inbox.mkdir(parents=True)
        v = inbox / "tiny.mp4"
        v.write_bytes(b"\x00" * 10)  # 远小于 1KB
        col = Collector(cfg)
        st = col.ingest_proto_file(v, "测试群", "2026-10-19", "{TINY}.mp4", verbose=False)
        col.index.close()
        assert st == "skipped_small", st
