"""循环清空 D 盘回收站(大 SID 文件夹)，直到真正为空。
每次重新 listdir 当前残留并原生删除，重试多轮，避免 EDR 锁文件导致漏删。
"""
import os, time, sys
from core import delutil

SID = r"D:\$RECYCLE.BIN\S-1-5-21-1132122380-3293583864-2759280294-500"
MAX_PASS = 20
t0 = time.time()
for pas in range(1, MAX_PASS + 1):
    if not os.path.exists(SID):
        print(f"[pass {pas}] SID 文件夹已不存在 -> 完成")
        break
    try:
        names = [n for n in os.listdir(SID) if n not in ("desktop.ini",)]
    except Exception as e:
        print(f"[pass {pas}] listdir 失败: {e}")
        break
    if not names:
        print(f"[pass {pas}] 残留为0 (仅 desktop.ini) -> 完成")
        break
    print(f"[pass {pas}] 残留 {len(names)} 个, 开始删除...")
    ok = fail = 0
    for n in names:
        p = os.path.join(SID, n)
        try:
            if delutil.rmtree(p):
                ok += 1
            else:
                fail += 1
        except Exception:
            fail += 1
    # 给 EDR 一点释放锁的时间
    time.sleep(0.5)
    print(f"    pass {pas} 完成: 成功 {ok}, 失败 {fail}, 累计耗时 {int(time.time()-t0)}s")
    if fail == 0:
        # 再确认一遍
        rem = [n for n in os.listdir(SID) if n != "desktop.ini"] if os.path.exists(SID) else []
        if not rem:
            print("全部清空完毕")
            break
print(f"总耗时 {int(time.time()-t0)}s")
