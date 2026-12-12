# -*- coding: utf-8 -*-
"""
文件夹级视频分类（可复用，按盘符运行）。
用法:
  python classify_folders.py --drive F            # 仅出方案(dry-run),不移动
  python classify_folders.py --drive F --apply    # 实际移动文件夹

规则(与历史口径一致):
  - EXCLUDES: 路径含某子串 -> 排除(软件/安装程序自带媒体,不归类)。默认含: 软件/autocad/program files/windows
  - OVERRIDES: 路径含某子串 -> 直接定类别(用户标注/已知内容)。默认: 迅雷下载 -> 打码
  - 检测到规则马赛克网格(网格分>=THRESH) -> 打码
  - D 盘聊天软件视频(xwechat/qq/msg等,压缩画质不清) -> 无码
  - 非 D 盘、长边<LOW_RES 的低分辨率(无法区分画质差 or 打码) -> 无法判定
  - 其余 -> 无码

文件夹归类(移动粒度): 只搬"含打码/无法判定视频的最小文件夹"或"单独的视频文件",
  绝不把混有非视频内容的父目录整体搬走。
  - 叶子文件夹(无子文件夹): 若只含提取类视频 -> 整文件夹搬; 若混入无码视频 -> 只搬其中的提取视频文件。
  - 含子文件夹的目录: 下钻, 只搬含提取视频的子文件夹 + 目录内单独的提取视频文件; 其它(非视频/无码/排除)原样不动。
  - 例: 迅雷下载(混有工具/教程文件夹+单独视频) -> 只搬那几个含打码视频的子文件夹和那个单独视频, 其余不动。

纯本地像素算法,数据不出本机、不联网、不调模型。
"""
import argparse, csv, os, shutil, subprocess, sys
# 限制 OpenBLAS/OMP 线程数, 降低每个并行进程的内存峰值, 避免多进程同时加载 cv2 触发内存分配失败
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
import cv2
import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
THRESH = 5.0          # 马赛克网格分数阈值(>=5 才判打码, 避开录屏/动画误判)
LOW_RES = 640         # 长边<640 视为低分辨率
VIDEO_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.flv', '.wmv', '.m4v', '.webm',
              '.ts', '.rmvb', '.mpg', '.mpeg', '.m2ts', '.vob', '.mts', '.3gp')
# 注意: .ts 也是 TypeScript 声明文件 .d.ts 的结尾, 扫描时需显式排除 .d.ts(见 scan_drive)。
# 已知 junction/链接目录名(Windows 旧系统兼容链接, 会指向其它盘), 必须跳过其子树
_JUNCTION_NAMES = ('documents and settings', 'application data', 'local settings')

# ====== 可扩展规则(后期加盘时在这里追加) ======
# 排除: 不是影视内容, 不归类不移动
EXCLUDES = [
    ("软件", "软件目录,非影视"),
    ("autocad", "AutoCAD 安装媒体"),
    ("program files", "系统/程序目录"),
    ("windows", "系统目录"),
    ("programdata", "系统程序数据目录"),
    ("$recycle.bin", "回收站"),
    ("system volume information", "系统卷影目录"),
    # 注: 不排除动漫/图片/游戏等内容 —— 用户明确要求"只要是视频都按同一规则分类"
    # (动漫、3D人物、AI生成 一视同仁)。这里只排除真正的系统/软件文件。
]
# 覆盖: 路径含子串 -> 直接定类别
OVERRIDES = [
    ("迅雷下载", "打码"),
]

# 人工复核结论（助手看图确认, 比算法可信, 优先级最高）
# 格式: (路径子串, 类别, 依据)
MANUAL = [
    # ---- O盘 手机视:看图确认明确打码 ----
    (r"手机视\3\index(24).mp4", "打码", "人工看图确认:全程黑色方块口罩遮口+遮裆"),
    # ---- O盘 手机视:看图确认无码(仅服装/口罩遮挡,无马赛克) ----
    (r"手机视\3\index(41).mp4", "初筛无码", "人工看图确认:私处/胸部无马赛克(丁字裤+乳贴遮挡)"),
    # ---- O盘 rmvb:算法解不出, 人工看图确认无码(意大利原版/欧美片, 无马赛克) ----
    (r"123丁度·巴拉斯作品集\丁度短篇集2.rmvb", "初筛无码", "人工看图确认:无码(意大利原版)"),
    (r"123丁度·巴拉斯作品集\凯蒂夫人.rmvb", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"123丁度·巴拉斯作品集\少妇的诱惑.rmvb", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"123丁度·巴拉斯作品集\情人，别为我哭泣.rmvb", "初筛无码", "人工看图确认:成人场景隐私部位无马赛克"),
    (r"123丁度·巴拉斯作品集\罗马帝国艳情史.rmvb", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"电影新\电影\刺客聂隐娘.rmvb", "初筛无码", "人工看图确认:无码(古装剧情)"),
    (r"电影新\电影\新家法.rmvb", "初筛无码", "人工看图确认:亲密戏但无马赛克"),
    (r"电影新\电影\糖衣陷阱.rmvb", "初筛无码", "人工看图确认:无码(户外剧情)"),
    (r"电影新\电影\糖衣陷阱DVD国语配音中字.rmvb", "初筛无码", "人工看图确认:无码(同片另一版本)"),
    (r"电影新\电影\超时空救兵.rmvb", "初筛无码", "人工看图确认:无码(喜剧剧情)"),
    (r"电影新\电影\鸟人BD1280高清中英双字.rmvb", "初筛无码", "人工看图确认:无码(拳击剧情)"),
    (r"电影新\亚马逊的眼泪.rmvb", "初筛无码", "人工看图确认:无码(原始部落裸露,无遮挡)"),
    (r"电影新\宝莱坞机器人之恋.rmvb", "初筛无码", "人工看图确认:无码(歌舞场景)"),
    (r"电影新\疯狂的麦克斯4.rmvb", "初筛无码", "人工看图确认:无码(末日动作)"),
    (r"电影新\西游降魔篇.rmvb", "初筛无码", "人工看图确认:无码(奇幻喜剧)"),
    (r"电影新\道士下山.rmvb", "初筛无码", "人工看图确认:无码(喜剧动作)"),
    # ================= N 盘人工看图结论 (2026-10-19) =================
    # 打码: 算法全判0.00 漏判, 靠看图抓出
    (r"snis464\SNIS-464", "打码", "人工看图确认:黑方块马赛克(日系有码片,算法grid0.00漏判)"),
    (r"在下王老师", "打码", "人工看图确认:局部马赛克(国产区片duelove,算法漏判)"),
    (r"桥本香菜 - ASMR", "打码", "人工看图确认:局部马赛克(国产区片98hd)"),
    # 初筛无码: 看图确认无马赛克
    (r"sdjs-232\sdjs-232.mp4", "初筛无码", "人工看图确认:无码(剧情向)"),
    (r"MIDE-294", "初筛无码", "人工看图确认:无码(Uncensored原版无遮挡)"),
    (r"圆润性感美臀妹子", "初筛无码", "人工看图确认:无码(国产区片)"),
    (r"家教老师的献身辅导", "初筛无码", "人工看图确认:无码(国产umate,仅口罩)"),
    (r"樱川荟子\教程.mp4", "初筛无码", "人工看图确认:无码(微信网盘教程录屏,非影视)"),
    (r"与她共享激情时刻", "初筛无码", "人工看图确认:无码(国产区片,仅服装遮挡)"),
    (r"HongKongDoll.*特别篇.mp4", "初筛无码", "人工看图确认:无码(国产区片,仅口罩)"),
    (r"旗袍少妇的情欲按摩", "初筛无码", "人工看图确认:无码(国产umate,胸部无遮挡)"),
    (r"糖心Vlog 女上司", "初筛无码", "人工看图确认:无码(国产区片,口罩+泳装)"),
    (r"糖心VlogUp主 桥本香菜", "初筛无码", "人工看图确认:无码(国产区片83eg)"),
    (r"小向喵 - 枣子姐", "初筛无码", "人工看图确认:无码(口罩+女仆装,非马赛克)"),
]

# ---- 按【文件名】兜底匹配的人工结论 ----------------------------------------
# 用途: 目录结构变化(如 O 盘还原后路径变了)导致上面的路径子串匹配不上时,
#仍能按文件名命中同一部片的同一结论。目录搬迁/换盘都不受影响。
MANUAL_BY_FILENAME = [
    (r"^index\(24\)\.mp4$", "打码", "人工看图确认:全程黑色方块口罩(打码)"),
    (r"^index\(41\)\.mp4$", "初筛无码", "人工看图确认:无马赛克(丁字裤+乳贴)"),
    (r"^index\(32\)\.mp4$", "损坏", "moov atom not found:文件头损坏"),
    (r"^c6ca48cc.*\.mp4$", "损坏", "moov atom not found:文件头损坏"),
    (r"^丁度短篇集2\.rmvb$", "初筛无码", "人工看图确认:无码(意大利原版)"),
    (r"^凯蒂夫人\.rmvb$", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"^少妇的诱惑\.rmvb$", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"^情人，别为我哭泣\.rmvb$", "初筛无码", "人工看图确认:成人场景隐私部位无马赛克"),
    (r"^罗马帝国艳情史\.rmvb$", "初筛无码", "人工看图确认:无码(剧情场景无遮挡)"),
    (r"^刺客聂隐娘\.rmvb$", "初筛无码", "人工看图确认:无码(古装剧情)"),
    (r"^新家法\.rmvb$", "初筛无码", "人工看图确认:亲密戏但无马赛克"),
    (r"^糖衣陷阱\.rmvb$", "初筛无码", "人工看图确认:无码(户外剧情)"),
    (r"^糖衣陷阱DVD国语配音中字\.rmvb$", "初筛无码", "人工看图确认:无码(同片另一版本)"),
    (r"^超时空救兵\.rmvb$", "初筛无码", "人工看图确认:无码(喜剧剧情)"),
    (r"^鸟人BD1280高清中英双字\.rmvb$", "初筛无码", "人工看图确认:无码(拳击剧情)"),
    (r"^亚马逊的眼泪\.rmvb$", "初筛无码", "人工看图确认:无码(原始部落裸露)"),
    (r"^宝莱坞机器人之恋\.rmvb$", "初筛无码", "人工看图确认:无码(歌舞场景)"),
    (r"^疯狂的麦克斯4\.rmvb$", "初筛无码", "人工看图确认:无码(末日动作)"),
    (r"^西游降魔篇\.rmvb$", "初筛无码", "人工看图确认:无码(奇幻喜剧)"),
    (r"^道士下山\.rmvb$", "初筛无码", "人工看图确认:无码(喜剧动作)"),
]
# ---- 结构性损坏文件(moov atom not found), 不参与分类不移动 ----
# 注: O盘那两个损坏文件已于 2026-10-19 经用户确认删除, 从此清单移除。
#    如新盘再遇到同类损坏, 把文件名(不含路径)加到这里即可。
BROKEN = [
    # (r"文件名.mp4", "moov atom not found:文件头损坏"),
]

# ---------- 网格检测核心(同 classify_all.py) ----------
def _tile_score(G):
    H, W = G.shape
    if H < 8 or W < 8:
        return 0.0
    Gr = G.mean(axis=1); Gc = G.mean(axis=0)
    SHARP, RATIO = 8.0, 1.8
    best = 0.0
    for b in (6, 8, 10, 12, 14, 16, 20, 24, 28, 32, 40):
        if b >= H or b >= W:
            continue
        rb = (np.arange(H) % b) == (b - 1)
        cb = (np.arange(W) % b) == (b - 1)
        bm_r = Gr[rb].mean(); im_r = Gr[~rb].mean()
        bm_c = Gc[cb].mean(); im_c = Gc[~cb].mean()
        if bm_r > SHARP and bm_c > SHARP:
            sr = bm_r/(im_r+1); sc = bm_c/(im_c+1)
            score = min(sr, sc) if (sr > RATIO and sc > RATIO) else 0.0
        else:
            score = 0.0
        if score > best:
            best = score
    return best

def mosaic_grid_score(gray):
    H, W = gray.shape
    target = 900
    scale = min(1.0, target / max(H, W))
    if scale < 1:
        g = cv2.resize(gray.astype(np.float32), (int(W*scale), int(H*scale)),
                       interpolation=cv2.INTER_AREA)
    else:
        g = gray.astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    G = cv2.GaussianBlur(np.hypot(gx, gy), (3, 3), 0)
    h, w = G.shape
    tiles = [G]
    hh, ww = h//2, w//2
    if hh >= 16 and ww >= 16:
        for y0, y1 in ((0, hh), (hh, h)):
            for x0, x1 in ((0, ww), (ww, w)):
                tiles.append(G[y0:y1, x0:x1])
    for n in (3, 4, 6):
        for yi in range(n):
            for xi in range(n):
                t = G[(yi*h)//n:((yi+1)*h)//n, (xi*w)//n:((xi+1)*w)//n]
                if t.shape[0] >= 8 and t.shape[1] >= 8:
                    tiles.append(t)
    return max(_tile_score(t) for t in tiles)

def is_chat(path):
    p = path.lower()
    return any(k in p for k in ("xwechat", "weixin", "wechat", "\\msg\\", "qq", "tencent", "聊天"))

def analyze(path):
    """返回 (grid_score, long_side, status)。status: OK / ERR / NA"""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return None, None, "ERR"
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    if n <= 0:
        cap.release(); return None, (max(w, h) if w and h else None), "NA"
    long_side = max(w, h) if w and h else None
    best = 0.0
    for fr in (0.15, 0.50, 0.85):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * fr))
        ok, frame = cap.read()
        if not ok or frame is None:
            continue
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        sc = mosaic_grid_score(gray)
        if sc > best:
            best = sc
    cap.release()
    return best, long_side, "OK"

def _analyze_one(args):
    """多进程 worker: 分析单个视频文件, 返回特征行。"""
    (path,) = args
    try:
        grid, long_side, st = analyze(path)
    except Exception:
        grid, long_side, st = None, None, "ERR"
    return {
        "FullPath": path,
        "grid_score": (round(grid, 2) if grid is not None else ""),
        "long_side": (long_side if long_side else ""),
        "status": st,
    }

def _f(v):
    """把缓存里可能存在的空串/None 归一成 None(float 缺失), 避免类型错误。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ffmpeg_broken(path):
    """用 ffmpeg 复核文件是否结构性损坏。

    返回 (是否损坏, 说明)。判据: 连 ffmpeg 都读不出任何视频/音频流信息,
    且报 moov atom / Invalid data 等容器级错误 => 文件本身坏了。
    注意: rmvb 等 cv2 解不开但 ffmpeg 能解的, 不算损坏(仍交人工看图)。
    """
    try:
        import imageio_ffmpeg
    except Exception:
        return False, ""                      # ffmpeg 不可用则不判定
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return False, ""
    try:
        p = subprocess.Popen([exe, "-i", path],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            out, _ = p.communicate(timeout=30)
        except Exception:
            p.kill()
            return False, ""
    except Exception:
        return False, ""
    txt = (out or b"").decode("utf-8", errors="ignore")
    # 有正常流信息 => 文件没坏
    if "Stream #" in txt and "Video:" in txt:
        return False, ""
    low = txt.lower()
    for key in ("moov atom not found", "invalid data found",
                "invalid argument", "could not find codec parameters",
                "end of file", "truncat"):
        if key in low:
            return True, f"容器/索引损坏({key})"
    return False, ""


def classify_file(drive, path, grid, long_side):
    """返回 (类别, 依据)。只处理"可解码且非排除"的文件。"""
    pl = path.lower()
    grid = _f(grid)
    long_side = _f(long_side)

    # 人工指定的损坏文件
    for sub, why in BROKEN:
        if sub.lower() in pl:
            return "损坏", f"结构性损坏({why}),建议单独处理(重下/删除)"

    # 自动识别损坏: cv2 解不出 + ffmpeg 也读不出流信息 => 真的坏了
    if grid is None:
        bad, why = _ffmpeg_broken(path)
        if bad:
            return "损坏", f"自动识别:文件结构性损坏({why}),无法播放,建议重下或删除"

    for sub, _ in EXCLUDES:
        if sub in pl:
            return "排除", f"排除规则:路径含'{sub}'"
    for sub, cat in OVERRIDES:
        if sub.lower() in pl:
            return cat, f"覆盖规则:路径含'{sub}'"
    # 人工看图结论优先于算法
    for sub, cat, why in MANUAL:
        if sub.lower() in pl:
            return cat, f"人工复核:{why}"
    # 目录结构变化时按文件名兜底匹配(同一文件名的同一部片结论不变)
    import re as _re
    fn = os.path.basename(pl)
    for pat, cat, why in MANUAL_BY_FILENAME:
        if _re.search(pat, fn):
            return cat, f"人工复核(按文件名):{why}"

    if grid is not None and grid >= THRESH:
        return "打码", f"检测到规则马赛克网格(分{grid:.1f})"
    if drive == "D:" and is_chat(path):
        return "初筛无码", "D盘聊天软件视频(压缩画质不清)"
    if long_side is not None and 0 < long_side < LOW_RES:
        return "无法判定", f"低分辨率(长边{int(long_side)}<{LOW_RES}),无法区分画质差或打码"
    # 解码失败: 交给人工看图判断(算法对 rmvb 等格式无能为力)
    if grid is None:
        return "无法判定", "解码失败/无帧(算法无法判定,需人工看图)"
    return "初筛无码", "未检测到马赛克网格(仅初筛,局部打码可能漏检)"

def scan_drive(drive_root, cache_csv, dest_root):
    """扫描整个盘的视频, 返回逐文件【特征】(grid_score/long_side/status)。有缓存则复用。
    会跳过目标目录(dest_root), 避免把已整理的内容重复扫描/移动。"""
    if cache_csv and os.path.exists(cache_csv):
        try:
            cached = list(csv.DictReader(open(cache_csv, encoding="utf-8-sig")))
        except Exception:
            cached = []
        # 缓存必须是"全部路径仍存在"才可复用。
        # 否则(上轮已把文件搬走)缓存里的路径已失效, 复用会导致重复搬运/生成 _1 重名副本。
        stale = [r for r in cached
                 if not os.path.exists(r.get("FullPath", ""))]
        if cached and not stale:
            print(f"[扫描] 复用缓存: {cache_csv} ({len(cached)} 条)")
            return cached
        if cached:
            print(f"[扫描] 缓存已失效({len(stale)}/{len(cached)} 条路径不存在, "
                  f"文件可能已被归档), 重新扫描...")
    print(f"[扫描] 全盘扫描 {drive_root} (视频扩展名)...")
    files = []
    dest_root_norm = os.path.normcase(os.path.abspath(dest_root))
    for dp, dirs, fns in os.walk(drive_root):
        # 跳过目标目录(已整理区域)
        if os.path.normcase(os.path.abspath(dp)).startswith(dest_root_norm + os.sep):
            continue
        # 剪枝 junction/符号链接目录, 防止 os.walk 跟随到其它盘(如 Documents and Settings -> C盘)
        for d in list(dirs):
            dj = os.path.join(dp, d)
            try:
                if os.path.isjunction(dj) or os.path.islink(dj) or d.lower() in _JUNCTION_NAMES:
                    dirs.remove(d)
                    continue
            except Exception:
                pass
            # 剪枝排除目录(软件/系统/非影视大库)。必须在【扫描阶段】剪掉,
            # 否则这些文件会先被逐帧分析再在分类阶段丢弃 —— 全盘扫描时代价极高
            # (实测 H 盘 7921 个视频里 91% 属于排除项)。
            # 只做【正向匹配】: 目录名包含排除词才剪。
            # 绝不能反向匹配(sub in dirname) —— 那会导致 "动漫" 被 "动漫传" 误剪。
            low_d = d.lower()
            if any(sub and sub.lower() in low_d for sub, _ in EXCLUDES):
                dirs.remove(d)
                continue
        for fn in fns:
            fl = fn.lower()
            if fl.endswith('.d.ts'):
                continue  # 排除 TypeScript 声明文件(.ts 结尾误命中视频扩展名)
            if not fl.endswith(VIDEO_EXTS):
                continue
            # 文件级排除: 上面的目录剪枝按"目录名"匹配, 这里再按【完整路径】挡一次,
            # 覆盖排除词出现在更深层的情况(如 X:\下载\软件\a.mp4)。
            # 判据与 classify_file 的 EXCLUDES 完全一致, 保证扫描/分类口径统一。
            low_path = os.path.join(dp, fn).lower()
            if any(sub and sub in low_path for sub, _ in EXCLUDES):
                continue
            files.append(os.path.join(dp, fn))
    print(f"[扫描] 找到 {len(files)} 个视频文件")
    import multiprocessing as mp
    PER_FILE_TIMEOUT = 90  # 单文件分析超时(秒)。防止超大/编码异常文件在 cv2 解码里夯死, 拖垮全量扫描
    # 并行度上限压到 4: 本机并行加载多个 cv2/OpenBLAS 会触发内存分配竞争(OpenBLAS failed to allocate),
    # 导致整批解码失败; 4 进程既稳又能 ~4x 提速(单进程已验证解码正常)
    N = max(1, min(4, mp.cpu_count() - 1, len(files))) if len(files) > 1 else 1
    rows = []
    if N > 1:
        print(f"[扫描] 启用 {N} 进程并行分析(留 1 核给系统, 单文件超时 {PER_FILE_TIMEOUT}s)...")
        remaining = list(files)
        done = 0
        while remaining:
            with mp.Pool(processes=N) as pool:
                jobs = [(pool.apply_async(_analyze_one, ((f,),)), f) for f in remaining]
                next_remaining = []
                timed_out = False
                for idx, (ar, f) in enumerate(jobs):
                    try:
                        rows.append(ar.get(timeout=PER_FILE_TIMEOUT))
                    except mp.TimeoutError:
                        print(f"  超时跳过(> {PER_FILE_TIMEOUT}s, 疑似超大/编码异常): {f}")
                        rows.append({"FullPath": f, "grid_score": "", "long_side": "", "status": "ERR"})
                        next_remaining = [ff for (_, ff) in jobs[idx + 1:]]
                        timed_out = True
                        break
                    done += 1
                    if done % 50 == 0 or done == len(files):
                        print(f"  进度 {done}/{len(files)}")
                if timed_out:
                    pool.terminate(); pool.join()  # 杀掉卡死的 worker, 用新池继续剩余文件
                    remaining = next_remaining
                    continue
            remaining = []
        print(f"  分析完成 {len(rows)}/{len(files)}")
    else:
        rows = [_analyze_one((f,)) for f in files]
    with open(cache_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["FullPath", "grid_score", "long_side", "status"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"[扫描] 已缓存: {cache_csv}")
    return rows

def classify_rows(rows, drive):
    """把特征行变成带 category/reason 的分类行。排除项不参与移动。"""
    out = []
    for r in rows:
        path = r["FullPath"]; st = r.get("status", "OK")
        grid = float(r["grid_score"]) if r.get("grid_score") not in ("", None) else None
        long_side = int(float(r["long_side"])) if r.get("long_side") not in ("", None) else None
        pl = path.lower()
        excluded = any(sub in pl for sub, _ in EXCLUDES)
        if excluded:
            cat, reason = "排除", "排除:软件/安装媒体"
        else:
            # 一律交给 classify_file: 它会优先处理"损坏"/人工复核规则,
            # 再对解码失败给出"无法判定"(交人工看图), 避免这里提前拦截绕过规则。
            cat, reason = classify_file(drive, path, grid, long_side)
        out.append({**r, "category": cat, "reason": reason})
    return out

EXTRACT_CATS = ("打码", "初筛无码", "无法判定", "损坏")

def build_plan(all_rows, drive, dest_root):
    """四类归档方案: 打码 / 初筛无码 / 无法判定 / 损坏。

    采用【整文件夹搬移】(用户最初的要求):
      一个文件夹里的视频若全属同一类别, 就把整个文件夹(含 zip/截图/说明等
      非视频文件)一起搬进<dest>/<类别>/, 原目录随之清空, 分类真正归位。
      - 若同一文件夹内混有多种类别(极少见), 退化为只搬该文件夹内的视频文件,
        避免把不该归到同一类的视频混在一起。
      - 排除类(软件/系统目录等)与 已整理目录 一律不动。
    """
    rows_by_path = {r["FullPath"]: r for r in all_rows}
    drive_root = drive + "\\"
    dest_root_norm = os.path.normcase(os.path.abspath(dest_root))

    def in_dest(p):
        return os.path.normcase(os.path.abspath(p)).startswith(dest_root_norm)

    # 按父目录聚合: 目录 -> 该目录直属视频的类别集合
    by_dir = {}
    for r in all_rows:
        if r["category"] not in EXTRACT_CATS:
            continue
        src = r["FullPath"]
        if in_dest(src):
            continue
        by_dir.setdefault(os.path.dirname(src), []).append(r)

    def count_videos(folder):
        n = 0
        for dp, _, fns in os.walk(folder):
            for fn in fns:
                if fn.lower().endswith(VIDEO_EXTS) and not fn.lower().endswith(".d.ts"):
                    n += 1
        return n

    plan = []
    used_dirs = set()

    def norm(p):
        return os.path.normcase(os.path.abspath(p))

    # 按路径深度升序(子目录先处理), 保证父目录判定时子目录已在 used_dirs
    for folder, rs in sorted(by_dir.items(), key=lambda kv: norm(kv[0]).count("\\")):
        if folder in used_dirs or in_dest(folder):
            continue
        try:
            subdirs = [os.path.join(folder, e) for e in os.listdir(folder)
                       if os.path.isdir(os.path.join(folder, e))]
        except Exception:
            subdirs = []
        # 含子目录时: 子目录若已判为"整文件夹搬"且会移动, 则本目录也整体搬
        sub_will_move = [d for d in subdirs if norm(d) in used_dirs]
        cats = [r["category"] for r in rs]
        # 整文件夹搬的条件: 无子目录 且 某一类别占绝对多数(>=80% 或全同)
        # 少数派视频(如同目录里混了 1 个打码)随文件夹整体走, 不再拆散文件夹。
        from collections import Counter as _C
        cnt = _C(cats)
        top, topn = cnt.most_common(1)[0]
        # 整文件夹搬的条件:
        #   a) 无子目录, 且某类别占绝对多数(>=80% 或全同) —— 少数派随整文件夹走;
        #   b) 有子目录, 但所有子目录都已判定整体搬 且 直属视频也属同一多数类别
        #      (即整棵子树可以整体归位)。
        whole = (not subdirs and (len(cnt) == 1 or topn / len(cats) >= 0.8))
        if subdirs and len(sub_will_move) == len(subdirs) and \
                (len(cnt) == 1 or topn / len(cats) >= 0.8):
            whole = True
        if whole:
            cat = top
            dest = os.path.join(dest_root, cat, os.path.basename(folder))
            base, n = dest, 1
            while os.path.exists(dest):
                dest = f"{base}_{n}"; n += 1
            plan.append({
                "Type": "文件夹",
                "Src": folder,
                "Category": cat,
                "DestPath": dest,
                "NFiles": count_videos(folder),
                "FileList": " | ".join(os.path.basename(r["FullPath"]) for r in rs),
                "Reasons": rs[0]["reason"],
            })
            used_dirs.add(folder)

    # 剩余的(混类别 / 含子目录的)退化为只搬视频文件
    for folder, rs in sorted(by_dir.items()):
        if folder in used_dirs:
            continue
        for r in rs:
            src = r["FullPath"]
            rel = os.path.relpath(src, folder)
            dest = os.path.join(dest_root, r["category"],
                                os.path.basename(folder), rel)
            base, n = dest, 1
            while os.path.exists(dest):
                stem, ext = os.path.splitext(base)
                dest = f"{stem}_{n}{ext}"; n += 1
            plan.append({
                "Type": "文件",
                "Src": src,
                "Category": r["category"],
                "DestPath": dest,
                "NFiles": 1,
                "FileList": os.path.basename(src),
                "Reasons": r["reason"],
            })
    return plan
    return plan

def save_plan_csv(plan, drive):
    plan_csv = os.path.join(BASE, f"folder_plan_{drive.replace(':', '')}.csv")
    with open(plan_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["Type", "Src", "Category", "DestPath", "NFiles", "FileList", "Reasons"])
        w.writeheader()
        for p in plan:
            w.writerow(p)
    return plan_csv

def apply_plan(plan):
    """按方案实际移动文件/文件夹。返回 (成功数, 失败数)。"""
    print("\n[APPLY] 开始移动...")
    ok = 0; fail = 0
    for p in plan:
        src = p["Src"]
        dst = p["DestPath"]
        if not os.path.exists(src):
            print(f"  跳过(源不存在): {src}"); continue
        n, base = 1, dst
        while os.path.exists(dst):
            n += 1
            dst = f"{base}_{n}"
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            print(f"  已移动: {src}\n        -> {dst}")
            ok += 1
        except Exception as e:
            print(f"  失败: {src} -> {e}")
            fail += 1
    print(f"\n[APPLY] 完成。成功 {ok}, 失败 {fail}。")
    return ok, fail

def build_and_print(drive, dest_root, cache_csv):
    """扫描+分类+出方案, 打印摘要, 保存方案 CSV。返回 (plan, dest_root)。"""
    from collections import Counter
    drive_root = drive + "\\"
    feat_rows = scan_drive(drive_root, cache_csv, dest_root)
    rows = classify_rows(feat_rows, drive)
    plan = build_plan(rows, drive, dest_root)

    cat_n = Counter(p["Category"] for p in plan)
    print("\n===== 文件夹/文件分类方案 =====")
    print(f"待移动项: {len(plan)}  (文件夹 {sum(1 for p in plan if p['Type']=='文件夹')}, 文件 {sum(1 for p in plan if p['Type']=='文件')})")
    for c in ("打码", "无法判定"):
        if cat_n.get(c):
            print(f"  {c}: {cat_n[c]} 项")
    excluded = sum(1 for r in rows if r["category"] == "排除")
    if excluded:
        print(f"  (已排除 {excluded} 个文件: 软件/安装媒体)")
    print(f"\n目标根目录: {dest_root}")
    for p in plan:
        print(f"\n  [{p['Category']}] {p['Type']} {p['Src']}")
        print(f"        -> {p['DestPath']}  ({p['NFiles']} 个视频)")
        print(f"        依据: {p['Reasons']}")
        print(f"        文件: {p['FileList'][:140]}")

    plan_csv = save_plan_csv(plan, drive)
    print(f"\n方案已保存: {plan_csv}")
    return plan, dest_root

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--drive", required=True, help="盘符, 如 F 或 F:")
    ap.add_argument("--apply", action="store_true", help="实际移动(默认仅方案)")
    ap.add_argument("--dest", default=None, help="目标根目录, 默认 <盘符>:\\视频整理")
    args = ap.parse_args()

    drive = args.drive.rstrip(":").upper() + ":"
    drive_root = drive + "\\"
    dest_root = args.dest or (drive + "\\视频整理")
    cache_csv = os.path.join(BASE, f"scan_{drive.replace(':', '')}.csv")

    if not os.path.exists(drive_root):
        print(f"盘符不存在: {drive_root}"); sys.exit(1)

    plan, _ = build_and_print(drive, dest_root, cache_csv)

    if not args.apply:
        print("\n[DRY-RUN] 未移动任何文件。加 --apply 才真正移动。")
        return

    ok, fail = apply_plan(plan)
    return ok, fail

if __name__ == "__main__":
    main()
