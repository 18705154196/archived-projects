# -*- coding: utf-8 -*-
import os
import sys
import subprocess


def setup_encoding():
    # 自适应控制台编码：936/cp936 用 gbk，否则 utf-8（避免乱码/报错）
    enc = str(getattr(sys.stdout, "encoding", "") or "")
    target = "gbk" if ("936" in enc or "cp936" in enc) else "utf-8"
    try:
        sys.stdout.reconfigure(encoding=target, errors="replace")
        sys.stderr.reconfigure(encoding=target, errors="replace")
    except Exception:
        pass


def banner(title):
    print()
    print("=" * 48)
    print("  " + title)
    print("=" * 48)


def step(text):
    print("[*] " + text)


def main():
    setup_encoding()
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    py = sys.executable

    banner("QQ 群视频自动归集器 - 首次安装")

    step("检查 Python ...")
    print("    使用:", py)

    step("检查 Node.js ...")
    node = os.path.join(here, "runtime", "node", "node.exe")
    if not os.path.exists(node):
        node = "node"
    try:
        r = subprocess.run([node, "-v"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0:
            print("    Node:", r.stdout.strip())
        else:
            print("    [警告] 未找到 Node.js，协议端可能无法运行（核心抓取仍可工作）")
    except Exception:
        print("    [警告] 未找到 Node.js，协议端可能无法运行（核心抓取仍可工作）")

    step("安装 Python 依赖 ...")
    req = os.path.join(here, "requirements.txt")
    if os.path.exists(req):
        try:
            subprocess.run([py, "-m", "ensurepip", "--upgrade"], check=False)
            r = subprocess.run([py, "-m", "pip", "install", "-r", req, "-q"],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if r.returncode == 0:
                print("    OK")
            else:
                print("    [警告] 依赖安装失败，但核心功能只用标准库，可继续。")
                if r.stderr.strip():
                    print("    ", r.stderr.strip()[:300])
        except Exception as e:
            print("    [警告] 依赖安装异常:", e)
    else:
        print("    无 requirements.txt，跳过")

    step("准备 QQ 内核（NapCat）...")
    try:
        from qqvc import paths
        napcat_dir = str(paths.NAPCAT_DIR)
        output_dir = str(paths.OUTPUT_DIR)
    except Exception as e:
        napcat_dir = os.path.join(here, "data", "napcat")
        output_dir = os.path.join(here, "data", "output")
        print("    [警告] 路径解析失败，使用默认:", e)
    print("    内核目录:", napcat_dir)
    print("    输出目录:", output_dir)

    exe1 = os.path.join(napcat_dir, "NapCatWinBootMain.exe")
    exe2 = os.path.join(napcat_dir, "bootmain", "NapCatWinBootMain.exe")
    if os.path.isfile(exe1) or os.path.isfile(exe2):
        print("    内核已存在，跳过下载")
    else:
        print("    内核不存在，尝试下载（约 100MB）...")
        download_napcat(napcat_dir)

    print()
    step("生成初始配置 ...")
    cfg = os.path.join(here, "config", "config.json")
    if not os.path.exists(cfg):
        try:
            env = dict(os.environ, PYTHONPATH=src)
            r = subprocess.run([py, "-m", "qqvc", "setup", "--output", output_dir],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               cwd=here, env=env)
            if r.returncode == 0:
                print("    配置已生成")
            else:
                msg = (r.stderr or r.stdout).strip()
                print("    [警告] 配置生成失败:", msg[:300])
        except Exception as e:
            print("    [警告] 配置生成异常:", e)
    else:
        print("    配置已存在，跳过")

    banner("安装完成！")
    print("  下一步：双击 \"启动.cmd\"")
    print("  * 首次启动会先让你【选择要抓取的 QQ 账号】，")
    print("    然后弹出 QQ 窗口，请手动登录/授权（扫码）。")
    print("    程序只从这个账号抓取，不会碰其它账号。")


def download_napcat(dest):
    import urllib.request
    import zipfile
    os.makedirs(dest, exist_ok=True)
    url = "https://github.com/NapNeko/NapCatQQ/releases/latest/download/NapCat.Shell.zip"
    try:
        urllib.request.urlretrieve(url, os.path.join(dest, "napcat.zip"))
        with zipfile.ZipFile(os.path.join(dest, "napcat.zip")) as z:
            z.extractall(dest)
        os.remove(os.path.join(dest, "napcat.zip"))
        print("    下载完成")
    except Exception as e:
        print("    [下载失败] 请手动下载并解压到:", dest)
        print("    地址:", url)


if __name__ == "__main__":
    main()
