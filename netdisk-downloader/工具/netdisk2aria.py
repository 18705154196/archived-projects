# -*- coding: utf-8 -*-
"""
网盘分享页 -> aria2（免转存，直接取直链）
整套工具的油猴脚本 LinkSwift 支持 8+ 家网盘；本脚本先把夸克分享页做成了全自动，
接口层与网盘类型解耦，后续其它网盘按同样模式接即可。
按 LinkSwift v1.1.3 里 $quark 的 share 分支实现：
  detail  : /share/sharepage/detail  列目录
  getLink : /file/download  body = {fids, fids_token, pwd_id, stoken}
推 aria2 时必须带 UA + Referer + Cookie（CDN 防盗链，只带前两个会 412）。

用法：
  python netdisk2aria.py --check                 # 只取链并逐个实测，不推送
  python netdisk2aria.py --push                  # 全部推送（按分享页目录结构落盘）
  python netdisk2aria.py --push --only 金手指    # 只推文件名含关键词的
  python netdisk2aria.py --scan                  # 换链接/重新登录后刷新清单
  python netdisk2aria.py --organize              # 预览：把旧版平铺的已完成文件归位
  python netdisk2aria.py --organize --apply      # 执行归位（仍在下载的会跳过）
  python netdisk2aria.py --status                # 看 aria2 任务
"""
import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import netdisk_probe as qp

RPC = "http://127.0.0.1:6800/jsonrpc"
FILES_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "netdisk_files.json")
# 绿色包内副本 -> 包里的「下载」目录；工作区副本 -> 原下载目录。均可用环境变量覆盖。
_PKG_DOWNLOAD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "下载")
BASE_DIR = os.environ.get("QUARK_DL_DIR") or (_PKG_DOWNLOAD if os.path.isdir(_PKG_DOWNLOAD)
                                             else r"E:\BaiduNetdiskDownload")


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8")).get("result")


def cookie_header(ck):
    return "; ".join("%s=%s" % (k, v) for k, v in ck.items())


def headers(ck):
    return ["User-Agent:%s" % qp.UA_PC,
            "Referer:https://pan.quark.cn/",
            "Cookie:%s" % cookie_header(ck)]


def fetch_links(ck, items):
    out = {}
    for i in range(0, len(items), 15):
        batch = items[i:i + 15]
        mapped = [{"fid": f["fid"], "share_fid_token": f["token"]} for f in batch]
        code, res = qp.download_links(ck, mapped)
        if not isinstance(res, dict) or res.get("code") != 0:
            print("  [!] 取链失败 code=%s msg=%s" % (res.get("code") if isinstance(res, dict) else code,
                                                    str(res.get("message"))[:80] if isinstance(res, dict) else res))
            continue
        for d in res.get("data") or []:
            out[d["fid"]] = d.get("download_url")
    return out


def scan(ck):
    """登录后页面刷新，share_fid_token 会全部更换，必须重新列目录。"""
    seen, out = {}, []

    def walk(fid, path, depth=0):
        if depth > 5 or fid in seen:
            return
        seen[fid] = 1
        _, d = qp.detail(ck, fid)
        if not isinstance(d, dict) or d.get("code") != 0:
            print("  [!] %s -> code=%s" % (path, d.get("code") if isinstance(d, dict) else d))
            return
        for f in (d.get("data") or {}).get("list") or []:
            p = path + "/" + str(f.get("file_name"))
            if f.get("file"):
                out.append({"path": p, "fid": f["fid"], "name": f["file_name"],
                            "size": f.get("size", 0), "token": f.get("share_fid_token"),
                            "md5": f.get("md5")})
                print("  FILE %-56s %12d" % (p[:56], f.get("size", 0)))
            else:
                print("  DIR  %s" % p[:56])
                walk(f["fid"], p, depth + 1)

    print("stoken =", qp.current_stoken()[:24] + "...")
    # 分享页最外层那个总文件夹名；取不到时沿用旧清单的前缀，避免目录结构前后不一致。
    root = qp.current_root_name()
    if not root and os.path.exists(FILES_JSON):
        try:
            old = json.load(io.open(FILES_JSON, encoding="utf-8"))
            if old:
                root = str(old[0].get("path", "")).replace("\\", "/").split("/")[0]
        except Exception:
            pass
    root = root or "分享文件"
    print("分享根目录 =", root)
    walk(qp.current_root_fid(), root)
    io.open(FILES_JSON, "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=1))
    print("写入 %s：%d 个文件，%.2f GB" % (FILES_JSON, len(out), sum(f["size"] for f in out) / 1024 ** 3))
    return out


def probe(url, ck):
    h = {"User-Agent": qp.UA_PC, "Referer": "https://pan.quark.cn/",
         "Cookie": cookie_header(ck), "Range": "bytes=0-99"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=25) as r:
            return r.status, len(r.read()), dict(r.headers).get("Content-Range", "")
    except urllib.error.HTTPError as e:
        return e.code, 0, ""
    except Exception as e:
        return "ERR:%s" % e, 0, ""


def safe_rel(f):
    """清单里的分享页路径 -> 本地相对路径，并清洗 Windows 非法字符。"""
    parts = []
    for seg in str(f.get("path") or f["name"]).replace("\\", "/").split("/"):
        seg = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", seg).strip().rstrip(". ")
        if seg:
            parts.append(seg)
    return os.path.join(*parts) if parts else f["name"]


def target_of(f):
    """按分享页的目录结构算出本地绝对路径（保留总文件夹和各级子目录）。"""
    return os.path.join(BASE_DIR, safe_rel(f))


def is_done(path, size):
    """aria2 完成后会删掉 .aria2 控制文件；大文件稀疏写入时 getsize 可能虚高，
    所以必须同时判断「大小相符」且「无控制文件」才算完成。"""
    return (os.path.exists(path) and os.path.getsize(path) == size
            and not os.path.exists(path + ".aria2"))


def organize(files, apply=False):
    """旧版本把文件平铺在根目录，这里把已完成的搬回分享页的目录结构。
    只读预览是默认行为；加 --apply 才真正移动。正在下载的文件一律跳过。"""
    plan = []
    for f in files:
        flat = os.path.join(BASE_DIR, f["name"])
        if not os.path.exists(flat):
            continue
        dst = target_of(f)
        if os.path.exists(flat + ".aria2"):
            print("  [跳过·仍在下载] %s" % f["name"][:56])
            continue
        if os.path.getsize(flat) != f["size"]:
            print("  [跳过·大小不符] %s" % f["name"][:56])
            continue
        if os.path.exists(dst):
            print("  [跳过·目标已存在] %s" % f["name"][:56])
            continue
        plan.append((flat, dst, f))
    if not plan:
        print("  没有需要整理的文件。")
        return
    print("\n  计划移动 %d 个文件：" % len(plan))
    for flat, dst, _ in plan:
        print("    %s\n      -> %s" % (flat, dst))
    if not apply:
        print("\n  预览模式：未移动任何文件。确认无误后加 --apply 执行。")
        return
    moved = 0
    print()
    for flat, dst, f in plan:
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(flat, dst)  # 同盘原子重命名，不产生回收站条目
            moved += 1
            print("  [OK] %s" % f["name"][:56])
        except Exception as e:
            print("  [!] 失败 %s -> %s" % (f["name"][:40], e))
    print("\n  已整理 %d/%d 个。" % (moved, len(plan)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--scan", action="store_true", help="重新递归列目录、刷新 share_fid_token")
    ap.add_argument("--organize", action="store_true", help="把旧版平铺的已完成文件归位到分享目录结构")
    ap.add_argument("--apply", action="store_true", help="配合 --organize：真正执行移动（默认只预览）")
    ap.add_argument("--only", default="")
    a = ap.parse_args()

    if a.status:
        for t in rpc("aria2.tellActive", []) or []:
            print("%s | %s | %s/%s | %s B/s" % (
                t["gid"], t["files"][0]["path"].split("\\")[-1][:40],
                t["completedLength"], t["totalLength"], t["downloadSpeed"]))
        return

    if a.organize:  # 纯本地操作，不需要浏览器 / 登录 / 取链
        files = json.load(io.open(FILES_JSON, encoding="utf-8"))
        if a.only:
            files = [f for f in files if a.only in f["name"]]
        print("落盘根目录：", BASE_DIR)
        organize(files, a.apply)
        return

    ck = qp.cookies()
    print("cookie 数=%d  登录态标记=%s" % (len(ck), "有" if "__pus" in ck or "__puus" in ck else "无（游客）"))
    if a.scan and not a.push and not a.check:
        scan(ck)
        return
    elif a.scan:
        scan(ck)

    files = json.load(io.open(FILES_JSON, encoding="utf-8"))
    if a.only:
        files = [f for f in files if a.only in f["name"]]
    print("目标文件 %d 个，合计 %.2f GB" % (len(files), sum(f["size"] for f in files) / 1024 ** 3))

    links = fetch_links(ck, files)
    print("取到直链 %d/%d" % (len(links), len(files)))

    for f in files:
        url = links.get(f["fid"])
        print("\n%s  (%.1f MB)" % (f["name"][:60], f["size"] / 1024 ** 2))
        if not url:
            print("  [!] 无直链")
            continue
        print("  host=%s" % urllib.parse.urlparse(url).netloc)
        st, n, cr = probe(url, ck)
        print("  实测 GET -> %s bytes=%s %s" % (st, n, cr))

        if a.push and str(st).startswith("2"):
            dst = target_of(f)
            flat = os.path.join(BASE_DIR, f["name"])  # 旧版平铺位置
            if is_done(dst, f["size"]):
                print("  已完整落地，跳过")
                continue
            if is_done(flat, f["size"]):
                print("  已完整落地（旧版平铺位置），跳过；可用 --organize 归位")
                continue
            if os.path.exists(flat + ".aria2"):
                print("  [跳过] 旧任务仍在下载，保持原平铺路径；完成后用 --organize 归位")
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            print("  落盘 -> %s" % dst)
            opts = {
                "header": headers(ck),
                "dir": os.path.dirname(dst),
                "out": os.path.basename(dst),
                "split": "16",
                "max-connection-per-server": "16",
                "min-split-size": "1M",
                "continue": "true",
            }
            gid = rpc("aria2.addUri", [[url], opts])
            print("  已推送 aria2 gid=%s" % gid)
        elif a.push:
            print("  [跳过] 直链不可达，未推送")


if __name__ == "__main__":
    main()
