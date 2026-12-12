# -*- coding: utf-8 -*-
"""
小批量抽查工具：把视频均匀抽几帧存成图片，交给我（助手）用读图能力判“打码/无码”。
不联网、不调在线 API、不需要 API Key，只在本地抽帧；只有“我来看图”才消耗对话积分/额度。

抽帧后端：ffmpeg（通过 imageio-ffmpeg，已下到本机 venv），可解 rmvb / mkv 等 cv2 解不开的格式。

用法:
  python extract_frames.py --video "O:\\电影新\\xxx.mp4"
  python extract_frames.py --video "路径" --nframes 3 --max-side 1000
  python extract_frames.py --from-plan folder_plan_O.csv     # 批量抽“无法判定”清单里的视频
  python extract_frames.py --list my_list.txt               # 批量抽自定义路径清单(每行一个视频路径)

抽出的帧会打印路径。把路径发给我，我用 Read 工具看这些图片来判定，
并在回复里只回答“打码/无码”，不做任何内容语义或合规判断。
"""
import argparse, os, subprocess, csv, sys

BASE = os.path.dirname(os.path.abspath(__file__))
MAX_SIDE = 1000  # 帧最长边上限，平衡清晰度与读图体积


def get_ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def extract_one(ffmpeg, video, out_dir, nframes, max_side):
    os.makedirs(out_dir, exist_ok=True)
    # 取时长(秒)：ffprobe 不一定有，用 ffmpeg -i 解析
    try:
        dur_s = get_duration(ffmpeg, video)
    except Exception:
        dur_s = None
    saved = []
    for i in range(nframes):
        if dur_s and dur_s > 0:
            t = dur_s * (i + 0.5) / nframes
        else:
            t = 5 * (i + 1)  # 取不到时长就按固定间隔(秒)抽
        name = f"frame_{i+1:02d}_{int(t):06d}s.jpg"
        out = os.path.join(out_dir, name)
        vf = (f"scale=w=min({max_side}\\,iw):h=min({max_side}\\,ih):"
              "force_original_aspect_ratio=decrease")
        cmd = [ffmpeg, "-v", "error", "-ss", f"{t:.1f}", "-i", video,
               "-frames:v", "1", "-vf", vf, "-q:v", "3", out]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except Exception as e:
            print(f"  抽帧失败 {name}: {e}")
            continue
        if os.path.exists(out) and os.path.getsize(out) > 0:
            saved.append(out)
        else:
            print(f"  未产出 {name} (可能该时间点无帧/编码异常)")
    return saved


def get_duration(ffmpeg, video):
    # 用 ffmpeg -i 抓 Duration
    r = subprocess.run([ffmpeg, "-v", "error", "-i", video],
                       capture_output=True, text=True, timeout=120)
    txt = r.stderr
    import re
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)", txt)
    if m:
        h, mi, s = map(int, m.groups())
        return h * 3600 + mi * 60 + s
    return None


def extract(video, out_dir, nframes, max_side):
    ffmpeg = get_ffmpeg()
    # 用文件名(去扩展名)作子目录，避免不同视频帧名冲突
    base = os.path.splitext(os.path.basename(video))[0]
    sub = os.path.join(out_dir, base)
    return extract_one(ffmpeg, video, sub, nframes, max_side)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", help="单个视频文件路径")
    ap.add_argument("--from-plan", help="从 folder_plan_*.csv 批量抽(读 Src 列)")
    ap.add_argument("--list", help="自定义路径清单 txt(每行一个视频路径)")
    ap.add_argument("--out", default=None, help="输出根文件夹, 默认 <BASE>/frames")
    ap.add_argument("--nframes", type=int, default=3, help="每视频抽帧数, 默认 3")
    ap.add_argument("--max-side", type=int, default=MAX_SIDE, help="帧最长边, 默认 1000")
    args = ap.parse_args()

    out = args.out or os.path.join(BASE, "frames")
    nframes = args.nframes
    max_side = args.max_side

    videos = []
    if args.video:
        videos = [args.video]
    elif args.from_plan:
        with open(args.from_plan, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sp = row.get("Src") or row.get("FullPath") or ""
                if sp:
                    videos.append(sp)
    elif args.list:
        with open(args.list, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    videos.append(line)
    else:
        print("需要 --video / --from-plan / --list 之一")
        return

    total = 0
    for v in videos:
        if not os.path.exists(v):
            print(f"[跳过] 不存在: {v}")
            continue
        saved = extract(v, out, nframes, max_side)
        total += len(saved)
        print(f"\n[{len(saved)} 帧] {v}")
        for p in saved:
            print("   ", p)

    print(f"\n===== 共抽出 {total} 帧 -> {out} =====")
    print("把上面的路径发给我，我来判打码/无码（或直接让我看）。")


if __name__ == "__main__":
    main()
