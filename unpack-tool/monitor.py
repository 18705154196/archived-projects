# -*- coding: utf-8 -*-
"""盯任务：轮询 /api/state，只在新事件出现时写一行到 logs/monitor.log"""
import json
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG = BASE / "logs" / "monitor.log"
URL = (BASE / "logs" / ".url").read_text("utf-8").strip().rstrip("/")


def get(path):
    req = urllib.request.Request(URL + path)
    req.add_header("X-Token", TOKEN)
    return json.loads(urllib.request.urlopen(req, timeout=15).read().decode())


TOKEN = json.loads(urllib.request.urlopen(URL + "/api/config", timeout=15).read().decode())["token"]

seen_status = {}   # name -> statusText
last_head = None
with open(LOG, "a", encoding="utf-8") as f:
    f.write(f"\n==== 监控启动 {time.strftime('%H:%M:%S')} ====\n")
    while True:
        try:
            st = get("/api/state")
        except Exception as exc:
            f.write(f"{time.strftime('%H:%M:%S')} 状态接口异常: {exc}\n")
            f.flush()
            time.sleep(15)
            continue
        if st["total"] and (st["done"] != st["total"] or st.get("running")):
            head = (st["done"], st["total"], st["okCount"])
            if head != last_head:
                f.write(f"{time.strftime('%H:%M:%S')} 进度 {st['done']}/{st['total']} 成功 {st['okCount']}\n")
                last_head = head
            for it in st["items"]:
                key = it["name"]
                if seen_status.get(key) != it["statusText"]:
                    seen_status[key] = it["statusText"]
                    if it["statusText"] not in ("成功", "运行中", "排队中", "待处理"):
                        f.write(f"  !! {it['statusText']}  {it['name']}  {it.get('message') or ''}\n")
        elif last_head or (st["total"] and not st.get("running")):
            f.write(f"{time.strftime('%H:%M:%S')} 任务结束: 完成 {st['done']}/{st['total']} "
                    f"成功 {st['okCount']} 用时 {st.get('elapsed', 0):.0f}s\n")
            for it in st["items"]:
                if it["statusText"] != "成功":
                    f.write(f"  !! {it['statusText']}  {it['name']}  {it.get('message') or ''}\n")
            p = get("/api/pending")
            f.write(f"待续试队列: {len([x for x in p['items'] if x['alive']])} 个\n")
            f.write("==== 监控收工 ====\n")
            break
        f.flush()
        time.sleep(10)
