# -*- coding: utf-8 -*-
"""
图纸预览渲染 —— 把 DXF（或 DWG 经转换后的 DXF）渲染成 PNG，便于人工复核审查结论。

用法：
    python tools/preview.py <dxf或dwg> [--out out/preview/x.png]
                            [--x0 X --y0 Y --x1 X --y1 Y]   只渲染指定窗口
                            [--width 2400] [--dpi 150] [--color]

不传窗口则整图渲染。--color 保留图层颜色，默认黑白（便于看线型与图框）。
"""
from __future__ import annotations

import argparse
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import ezdxf
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.config import ColorPolicy, Configuration
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

plt.rcParams["font.family"] = ["Microsoft YaHei", "SimHei", "SimSun"]
plt.rcParams["axes.unicode_minus"] = False


def render(dxf_path: str, out_path: str, box=None, width=2400, dpi=150, color=False):
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    if box:
        x0, y0, x1, y1 = box
    else:
        x0, y0, x1, y1 = doc.header.get("$EXTMIN", (0, 0))[:2] + doc.header.get("$EXTMAX", (1, 1))[:2]
        if x1 <= x0 or y1 <= y0:
            bb = ezdxf.bbox.extents(msp)
            x0, y0, x1, y1 = bb.extmin.x, bb.extmin.y, bb.extmax.x, bb.extmax.y
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        raise SystemExit("渲染窗口无效")

    fig_w = width / dpi
    fig_h = fig_w * h / w
    fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_facecolor("white")

    ctx = RenderContext(doc)
    cfg = Configuration(color_policy=ColorPolicy.COLOR if color else ColorPolicy.BLACK)
    Frontend(ctx, MatplotlibBackend(ax), config=cfg).draw_layout(msp, finalize=False)

    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    ax.set_aspect("equal")
    ax.axis("off")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor="white")
    plt.close(fig)
    return out_path, (x0, y0, x1, y1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--out", default="")
    ap.add_argument("--x0", type=float)
    ap.add_argument("--y0", type=float)
    ap.add_argument("--x1", type=float)
    ap.add_argument("--y1", type=float)
    ap.add_argument("--width", type=int, default=2400)
    ap.add_argument("--dpi", type=int, default=150)
    ap.add_argument("--color", action="store_true")
    a = ap.parse_args()

    dxf = a.target
    if dxf.lower().endswith(".dwg"):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
        from dwg2dxf import CadConverter
        dxf = CadConverter(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        "out", "dxf_cache")).to_dxf(dxf)

    out = a.out or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "out", "preview",
                                os.path.splitext(os.path.basename(a.target))[0] + ".png")
    box = (a.x0, a.y0, a.x1, a.y1) if None not in (a.x0, a.y0, a.x1, a.y1) else None
    p, used = render(dxf, out, box, a.width, a.dpi, a.color)
    print("预览：%s\n窗口：%s" % (p, used))


if __name__ == "__main__":
    main()
