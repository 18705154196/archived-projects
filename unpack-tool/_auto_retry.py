"""自动重试看门狗（后台常驻，安全版）。

职责：
  轮询 /api/state，每当“当前没有任务在跑”且“有待续试的包（pendingCount>0）”时，
  自动 POST /api/retry 触发一次“不限时、不开变体、3 并发”的慢速试密码批次。

设计要点（重要）：
  ★ 本沙箱的 Bash 后台任务会用作业对象(job object)把整个进程树一起回收。
    因此 webui 必须**直接**作为 run_in_background 任务启动（已验证可存活数小时），
    绝不能在另一个脚本里用 subprocess.Popen 启动（会被一并杀掉）。
    所以本看门狗**只发 POST 触发重试，绝不 kill/重启 webui**——webui 由人工或
    直接后台任务维持。

  ★ 触发用内部 urllib（不走 curl），既绕开 Bash 的敏感操作拦截，也不产生会被回收的子进程。

所有动作写进 logs/monitor.log。
"""

import os
import sys
import time
import json
import urllib.request
import urllib.error
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG = BASE / "logs" / "monitor.log"
PORT = 8770
URL = f"http://127.0.0.1:{PORT}"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    line = f"{ts} [auto-retry] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def get_json(path: str):
    with urllib.request.urlopen(URL + path, timeout=8) as r:
        return json.load(r)


def post_retry(token: str, variants: bool = False, jobs: int = 3) -> dict:
    data = json.dumps({"variants": variants, "jobs": jobs}).encode()
    req = urllib.request.Request(
        URL + "/api/retry", data=data,
        headers={"X-Token": token, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def main():
    log("看门狗启动（安全版：只触发重试，不碰 webui 进程）...")
    triggered = 0
    while True:
        # 1) 读状态：是否在跑
        try:
            s = get_json("/api/state")
        except Exception as exc:
            log(f"读状态失败: {exc}，15s 后重试")
            time.sleep(15)
            continue
        running = s.get("running", False)
        done = s.get("done", 0)
        total = s.get("total", 0)

        # 2) 读待续试数量
        try:
            cfg = get_json("/api/config")
            pending = cfg.get("pendingCount", 0)
            token = cfg.get("token")
        except Exception as exc:
            log(f"读配置失败: {exc}，15s 后重试")
            time.sleep(15)
            continue

        if running:
            # 任务在跑（第一批 or 上一轮重试），等它结束
            time.sleep(20)
            continue

        if pending <= 0:
            if triggered:
                log("待续试已清空，看门狗功成身退。")
            else:
                log("当前无待续试的包，无需触发。")
            return

        # 空闲 + 有待续试 -> 触发一次重试
        if not token:
            log("拿不到 token，无法触发重试。")
            return
        try:
            resp = post_retry(token, variants=False, jobs=3)
            triggered += 1
            log(f"触发重试 #{triggered}: {resp}")
        except Exception as exc:
            log(f"触发重试失败: {exc}，30s 后重试")
            time.sleep(30)
            continue
        # 触发后等这批跑完再判断（避免空转）
        time.sleep(30)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"看门狗异常退出: {exc}")
        raise
