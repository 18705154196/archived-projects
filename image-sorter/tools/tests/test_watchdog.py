# -*- coding: utf-8 -*-
"""用假进程池模拟卡死，验证看门狗真的能重启并最终脱困。"""
import sys, os, time, sqlite3
sys.path.insert(0,'tools')
import sort_all as S

tmp='_wd_test.db'
if os.path.exists(tmp): os.remove(tmp)
S.DB=tmp
conn=sqlite3.connect(tmp); conn.executescript(S.SCHEMA); conn.commit(); conn.close()

S.load_todo=lambda limit=0, sources=None: [(f'fake_{i}.jpg', 100, 1000, '.jpg', '测试') for i in range(20)]

YIELDED=[0]

class FakePool:
    def __init__(self,*a,**k):
        self.dead=False
    def _block(self):
        # 卡死，但 terminate() 后能退出，模拟真进程池被强制结束
        while not self.dead:
            time.sleep(0.05)
    def imap_unordered(self, func, items, chunksize=1):
        for it in items:
            if YIELDED[0] >= 6:
                self._block(); return
            YIELDED[0]+=1
            yield {"path":it[0],"size":it[1],"mtime":it[2],"ext":it[3],"source":it[4],
                   "w":10,"h":10,"alpha":0,"phash":"0"*16,"face_n":0,"face_score":0.0,
                   "style":"photo","photo_json":"{}","anime_json":"{}","clip_top":"document",
                   "clip_prob":0.5,"clip_json":"{}","adult":0,"edge":0,"cat":"10_文档_票据",
                   "conf":0.5,"err":"","ts":time.time()}
        self._block()
    def terminate(self): self.dead=True
    def join(self): pass

S.mp.Pool=FakePool
S.STALL_SEC=3
S.MAX_RESTARTS=3
S.STALL_FLOOR=2
S.QUARANTINE_N=5

t0=time.time()
S.run(workers=1, threads=1, limit=0)
print("\n耗时 %.1f 秒"%(time.time()-t0))

conn=sqlite3.connect(tmp)
print("库内分布:", conn.execute("select cat,count(*) from files group by cat").fetchall())
n=conn.execute("select count(*) from files").fetchone()[0]
n_skip=conn.execute("select count(*) from files where err like 'stall%'").fetchone()[0]
print("总记录 %d 条 / 其中跳过标记 %d 条"%(n, n_skip))
assert n==20, "必须覆盖全部 20 条，不能原地打转"
assert n_skip>0, "看门狗应最终放弃并标记跳过，否则会无限循环"
print("\n[通过] 看门狗能重启、能脱困、不会无限循环")
