"""打包便携版：把整个程序打成一个可整体拷贝到其它电脑直接运行的目录。

为什么用 Python 而不是 .ps1/.bat：
  PowerShell 5.1 读UTF-8 中文脚本会乱码解析失败，且默认禁止执行 .ps1。
  换机是硬需求，构建脚本本身也必须零门槛跑起来。

产出：
    D:\\qq-video-collector\\QQ视频归集器-portable\\
      启动.cmd  install.bat  launcher.py  qqvc.cmd
      src/  proto/  config/  requirements.txt
      runtime/python/   （能拷就拷，拷不到留空）
      runtime/node/     （同上）
      部署说明.md
以及同名 zip。

设计原则：不假设目标机器有任何环境。
    运行时拷不到不是致命错误——install.bat 会引导装系统级 Python/Node，
    程序核心只用标准库，照样能跑。所以对可选组件「尽力而为」。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

PROJ = Path(__file__).resolve().parent

CODE_DIRS = ["src", "proto", "config", "tests"]
CODE_FILES = ["launcher.py", "qqvc.cmd", "proto.cmd", "启动.cmd", "install.bat",
              "requirements.txt", "README.md", "打包便携版.py", "selftest.py"]

PY_CANDIDATES = [
    Path(sys.executable).parent,
    Path(r"C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12"),
    Path.home() / "AppData/Local/Programs/Python/Python313",
    Path.home() / "AppData/Local/Programs/Python/Python312",
]
NODE_CANDIDATES = [
    Path(r"C:\Users\Administrator\.workbuddy\binaries\node\versions\22.22.2-6"),
    Path(r"C:\Program Files\nodejs"),
]


def _napcat_dir() -> Path:
    """NapCat 所在目录（跨机自适应，与 qqvc.paths 同一套规则）。"""
    try:
        import sys as _s
        _s.path.insert(0, str(PROJ / "src"))
        from qqvc.paths import NAPCAT_DIR
        return NAPCAT_DIR
    except Exception:
        return Path(r"D:\qq-video-collector\napcat")


def say(msg: str) -> None:
    print(f"  {msg}", flush=True)


def copy_tree(src: Path, dst: Path, skip: set[str] | None = None,
              skip_files: set[str] | None = None) -> int:
    """递归拷贝，跳过指定目录名 / 文件名。返回文件数。"""
    skip = skip or set()
    skip_files = skip_files or set()
    n = 0
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if any(part in skip for part in rel.parts):
            continue
        # 诊断脚本（_diag*.js）是一次性排查用的，不进交付包
        if item.is_file() and (item.name in skip_files or
                               item.name.startswith("_diag")):
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            n += 1
    return n


def dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def main() -> int:
    ap = argparse.ArgumentParser(description="打包 QQ 视频归集器便携版")
    ap.add_argument("--out", default=r"D:\qq-video-collector", help="输出根目录")
    ap.add_argument("--include-napcat", action="store_true",
                    help="连 QQ 内核一起打包（体积 +100MB，但目标机免下载）")
    ap.add_argument("--no-zip", action="store_true", help="不生成 zip")
    args = ap.parse_args()

    out_root = Path(args.out)
    # 不删除已有产物目录（整目录删除风险高且容易触发安全拦截），
    # 改为按时间戳新建一个版本目录，旧的保留着由用户自己处理。
    stage = out_root / "QQ视频归集器-portable"
    if stage.exists():
        stage = out_root / f"QQ视频归集器-portable-{datetime.now():%m%d-%H%M}"

    print()
    print(f"  打包便携版 → {stage}")
    print("  " + "-" * 44)

    stage.mkdir(parents=True, exist_ok=True)

    # 1. 代码
    for d in CODE_DIRS:
        src = PROJ / d
        if not src.is_dir():
            continue
        n = copy_tree(src, stage / d, skip={"__pycache__"})
        say(f"✓ {d}/（{n} 个文件）")
    for f in CODE_FILES:
        src = PROJ / f
        if src.is_file():
            shutil.copy2(src, stage / f)
            say(f"✓ {f}")

    # 1b. 配置去个性化
    # config.json 里的 target_qq / accounts / qq_data_roots 是**本机专属**的，
    # 打进包里会让新电脑以为"该用这个号""数据在这"——而新电脑上根本没有。
    # 这里重置成通用值，让目标机自己选账号、自己填路径。
    cfg_dst = stage / "config" / "config.json"
    if cfg_dst.is_file():
        try:
            cfg = json.loads(cfg_dst.read_text(encoding="utf-8"))
            cfg.pop("target_qq", None)          # 目标机自己选账号
            cfg["accounts"] = []                 # 不预设任何账号
            cfg["qq_data_roots"] = []            # 不预设数据路径
            cfg["group_sessions"] = []
            cfg["baseline_epoch"] = 0
            # output_dir 也置空：目标机启动时由 sync_config_paths() 按
            # "D → F → 程序目录/data" 的可用盘规则自动填，绝不写死本机盘符。
            cfg["output_dir"] = ""
            cfg_dst.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
            say("✓ config/config.json 已去个性化（账号/路径留空，由目标机选择）")
        except Exception as e:
            say(f"⚠ config 去个性化失败：{e}")

    # 2. Python 运行时（可选）
    runtime = stage / "runtime"
    for label, cands, exe in (("Python", PY_CANDIDATES, "python.exe"),
                              ("Node", NODE_CANDIDATES, "node.exe")):
        dst = runtime / label.lower()
        dst.mkdir(parents=True, exist_ok=True)
        found = next((c for c in cands if (c / exe).exists()), None)
        if not found:
            say(f"⚠ 未找到可打包的 {label}（目标机需自行安装）")
            continue
        say(f"… 打包 {label} 运行时（较大，请稍候）")
        try:
            n = copy_tree(found, dst, skip={"__pycache__", "site-packages" if label == "Python" else ""})
            mb = round(sum(f.stat().st_size for f in dst.rglob("*") if f.is_file()) / 1048576, 1)
            say(f"✓ {label} 运行时已打包（{n} 文件，{mb} MB）")
        except Exception as e:
            say(f"⚠ {label} 运行时拷贝失败：{e}（目标机需自行安装 {label}）")

    # 3. QQ 内核
    napcat_dir = _napcat_dir()
    if args.include_napcat and napcat_dir.is_dir():
        say("… 打包 NapCat 内核")
        # 内核里不能带任何**账号相关**的东西：
        #   config/onebot11_<uin>.json / napcat_<uin>.json  ← 绑定到具体账号
        #   以及任何登录态文件
        # 带过去会导致目标机直接用别人的账号配置（端口/账号都不对），
        # 也违背"不自动登录、由用户自己选账号"的要求。
        skip_account = {"config", "logs", "cache", "temp", "data"}
        copy_tree(napcat_dir, stage / "napcat", skip=skip_account)
        say("✓ NapCat 已打包（已剔除账号配置与登录态，目标机首次运行会自行生成）")
    else:
        say("· NapCat 内核不打包，install.bat 会在目标机自动下载")

    # 4. 部署说明
    total_mb = round(dir_size(stage) / 1048576, 1)
    has_py = (runtime / "python" / "python.exe").exists()
    has_node = (runtime / "node" / "node.exe").exists()
    doc = f"""# QQ 群视频自动归集器 · 便携版部署说明

打包时间：{datetime.now():%Y-%m-%d %H:%M}
整包体积：约 {total_mb} MB
自带运行时：Python {'✅' if has_py else '❌（目标机需装）'} ／ Node {'✅' if has_node else '❌（目标机需装）'}

---

## 一、在新电脑上怎么跑（3 步）

### 第 1 步：解压
把整个文件夹复制到目标机，建议放在 D 盘或空间充足的磁盘。

### 第 2 步：双击 `install.bat`
自动完成：
- 检查 Python / Node（缺就引导安装——**程序核心只用标准库**，不装也能跑，只是麻烦点）
- 安装 Python 可选依赖
- 下载 QQ 内核 NapCat（约 100MB）

### 第 3 步：双击 `启动.cmd`
流程是：**选账号 → 启动内核 → 手动登录 → 账号校验 → 开始抓取**

---

## 二、★ 账号由你选，手动授权（重要）

本程序**不做自动登录**，也**不擅自挑账号**：

```
① 选择账号     启动器列出本机账号供你选，或让你手动输入 QQ 号
② 启动内核     NapCatWinBootMain.exe <你选的号>（★ 不带 -q 免密登录）
③ 手动登录     弹出 QQ 窗口，你扫码 / 确认授权
④ 账号校验     实际登录的号 == 你选的号？不是 → 立即停止抓取
⑤ 开始抓取     只从这个账号读取
```

**换新电脑时这是完全正常的**：新电脑没有任何 QQ 登录凭证，
所以一定会走扫码流程——这正是设计意图（不依赖旧凭证、不自动登录）。

三重安全校验，确保绝不会抓到别的账号的数据：
1. 启动器：登录后校验 `get_login_info` 的 `user_id` == 你选的号
2. 机器人：连上 OneBot 后再校验一次，不符直接 `exit(2)` 拒绝抓取
3. 面板：顶部红条醒目告警「账号不一致，抓取已停用」

> 顺带一提：换 QQ 号后如果 3001 端口连不上，也不用担心——
> 启动器会自动为新账号生成 `onebot11_<新号>.json`（NapCat 的配置按账号命名，
> 没有对应配置就不会开端口）。

---

## 三、怎么确认成功了

打开控制面板 http://127.0.0.1:8770/ ，应看到：
- 「抓取账号」卡片 = 你选的 QQ 号
- 「QQ 登录」卡片 = **已登录**（绿色，显示 QQ 号）
- 顶部绿条 =「✓ 账号一致」
- 「机器人」卡片 = **运行中**（绿色）
- 「已归档」有视频计数
- 日志区出现 `[补抓]` 开头的扫描记录

命令行等价检查：
```
qqvc.cmd status
```

想整体自检（登录探测 / 机器人 / 面板 / 掉线恢复）：
```
python selftest.py
```

---

## 四、抓取伴随 QQ 运行（不含开机自启）

抓取的生命周期跟着 QQ 走：

```
QQ 登录成功  ──►  启动抓取机器人
QQ 退出/掉线 ──►  暂停抓取（不空跑）
QQ 重新登录 ──►  自动恢复抓取
机器人崩溃   ──►  自动重启
```

- 关闭启动器窗口 = 只关掉控制面板，**机器人仍在后台继续抓**
- 退出 QQ = 抓取自动暂停；重新登录 QQ = 自动恢复
- 不用做任何开机启动设置

---

## 五、★ 需要你手动转发某条群记录时

有些群聊记录（尤其是多层嵌套的合并转发），QQ 服务端不下发视频直链，
程序借不到网址。这类记录会被列在面板的「需要你手动转发一下的群聊天记录」里。

操作流程：

```
① 打开控制面板 http://127.0.0.1:8770/
② 点「打开 QQ 界面手动转发」
     → 后台抓取短暂中断
     → 静默模式的 QQ 退出
     → 弹出 QQ 登录窗口（或直接用面板上的二维码，见下）
③ 登录后进群 → 找到那条记录 → 右键 → 转发 → 发给本程序用的 QQ 号
④ 面板上那条记录自动消失，10 个视频落到 output\\协议端\\<群名>\\<日期>\\
⑤ 点「切回静默模式」收起 QQ 界面，恢复纯后台抓取
```

### ★ 如果电脑上 QQ 窗口显示不出来 / 全黑

**用面板上的二维码登录**（本程序已内置，官方 NapCat 也支持这个用法）：

- 面板会自动显示一个二维码大图 → **用手机 QQ 扫它**即可登录
- 每 5 秒自动换一次码（二维码有时效），也可以手动点「刷新二维码」
- 也可以点面板上给出的「二维码解码 URL」，在手机 QQ 里直接打开

二维码图片同时保存在：
```
<数据目录>\\napcat\\NapCat.*.Shell\\versions\\*\\resources\\app\\napcat\\cache\\qrcode.png
```

> 补充：PC 端 QQ 转发聊天记录有 100 条消息上限。
> 面板会标出哪些条能转、哪些必须用手机QQ转。

---

## 六、它到底在做什么（原理简述）

用非官方 QQ 内核（NapCat）以协议方式登录，监听消息流：
- 群里有人发视频 → 直接下载
- 有人发**合并转发/聊天记录** → 逐层展开，把里面所有视频都抠出来

关键点：QQ 对合并转发里的视频是**间歇性下发**下载地址的，
单次请求只能拿到一部分。所以程序会**多轮重试 + 每 10 分钟自动回扫**，
只要直链出现就立刻抓下来，抓不到的持续排队不丢弃。

产物统一落在：`output\\协议端\\<群名>\\<日期>\\`，自动按真实文件名去重。

---

## 七、常见问题

**面板显示「机器人已停止」**
QQ 没登录。首次必须扫码，运行 `install.bat` / `启动.cmd` 时会弹出 QQ。
登录之后看护线程会自动把机器人拉起来。

**面板顶部红条「账号不一致」**
实际登录的号和你启动时选的号不一样。退出 QQ 客户端，重新运行
`启动.cmd`，第一步选对号再登录。这是**故意的**拦截，防止抓到别的账号。

**换电脑后卡在 QQ 登录界面**
正常。新电脑没有旧的登录凭证，扫码登录即可。本程序有意不做免密自动登录。

**换 QQ 号后 3001 端口连不上**
启动器会自动为新账号生成 OneBot 配置（NapCat 的配置按账号命名）。
仍然连不上就看 `logs/bot.log`。

**视频一直显示「待重试」**
不是 bug，是 QQ 还没下发直链。程序会持续重试，面板上也能手动点
「重试全部失败项」立刻再试一轮。

**视频存在哪**
输出目录由程序按可用磁盘自动决定：**优先 D 盘 → F 盘 → 程序目录下的 data 目录**。
启动器和面板都会显示当前实际路径。想固定位置：编辑 `config/config.json` 的
`output_dir`，或设环境变量 `QQVC_OUTPUT`。视频按 `output/协议端/<群名>/<日期>/` 分类。

**会不会占满 C 盘**
不会。代码+配置 < 10MB，视频全写 D/F 盘。

**手机上看面板**
改用 `--host 0.0.0.0` 启动面板，然后手机访问 `http://电脑IP:8770/`。
"""
    (stage / "部署说明.md").write_text(doc, encoding="utf-8")
    say("✓ 部署说明.md 已生成")

    # 5. zip
    if not args.no_zip:
        zp = out_root / "QQ视频归集器-portable.zip"
        try:
            if zp.exists():
                zp.unlink()
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for f in stage.rglob("*"):
                    if f.is_file():
                        z.write(f, f.relative_to(stage.parent))
            say(f"✓ zip 已生成：{zp.name}（{round(zp.stat().st_size/1048576,1)} MB）")
        except Exception as e:
            say(f"⚠ zip 生成失败：{e}（可直接拷贝文件夹）")

    print("  " + "-" * 44)
    print(f"  完成：{stage}")
    print("  目标机操作：解压 → install.bat → 启动.cmd")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())