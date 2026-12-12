"""单任务处理：决定输出目录、试密码、清理失败残留、可选删除原包、产出结果。

关于「清理」的边界（重要，别搞混）：
  - 失败时清理的是**输出目录下我们自己建的那个子目录**（里面是错误密码解出的
    0 字节空壳文件），目的是不让垃圾混进结果。
  - 用户原始的压缩包永远不动，唯一例外是显式开了 delete_after 且该包**解压成功**，
    这时才删除（分卷会整组删），并且删除前必须先确认输出里确实有东西。
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import engine as E
from . import delutil
from . import zipcrack
from .passwords import Vault
from .pending import PendingQueue
from .probe import Task, is_archive_name

# 密码还没试完就先让位给后面的包（密码本可能几千条，不能卡在一个包上）
PAUSED = "paused"
# 解压完成标记：写进产物目录，用于「不重复产物」
DONE_MARK = ".unpack-done.json"


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"


@dataclass
class Config:
    out_root: Path
    overwrite: bool = False          # 输出目录已存在时是否清空重解
    flat: bool = False               # 直接解到 out_root，不建子目录
    variants: bool = False           # 密码变体（加后缀/大小写）
    max_tries: int = 0               # 每个包最多试多少个密码，0=不限
    timeout: float | None = None     # 单包解压超时（秒）
    check_space: bool = True         # 解压前预估体积并检查剩余空间
    nested: bool = True              # 自动解开 tar.gz 这类双层包
    delete_after: bool = False       # 解压成功后删除原压缩包（含分卷）
    trash_dir: Path | None = None    # 若给了，删除改为移动到该目录（可反悔）
    pw_budget_sec: float = 90.0      # 单包试密码的时间预算（秒），0=不限
    pw_budget_tries: int = 0         # 单包试密码的次数预算，0=不限
    track_pending: bool = True       # 把没试出来的包记进待续试队列
    stop_check: object = None        # 可选回调 () -> bool，返回 True 立即中止（试密码循环内也生效）
    on_pw: object = None             # 可选回调 (n:int)，每试一条密码通知一次，用于算速率/ETA
    fast_zip: bool = True            # ZIP 用加密头校验值先筛（命中仍需 7z 复核）
    concurrent: int = 1              # 本批并发数，用于按带宽分摊放大超时


@dataclass
class Result:
    name: str
    path: str
    kind: str
    status: str
    out_dir: str = ""
    password: str = ""
    files: int = 0
    size: int = 0
    elapsed: float = 0.0
    message: str = ""
    tried: int = 0
    deleted: int = 0                 # 删掉的原始压缩包文件数（含分卷）
    exhausted: bool = False          # 密码本是否真的跑完了（False = 预算断的）

    def as_row(self) -> list[str]:
        return [
            self.status, self.name, self.kind, self.password,
            str(self.files), f"{self.size / 1048576:.1f}",
            f"{self.elapsed:.1f}", self.tried,
            str(self.deleted) if self.deleted else "",
            self.out_dir, self.message,
        ]


HEADER = ["状态", "压缩包", "格式", "密码", "文件数", "解压MB", "耗时秒", "试密码数",
          "已删原包", "输出目录", "备注"]

_STATUS_CN = {
    E.OK: "成功",
    E.OK_WARN: "成功(有警告)",
    E.NEED_PW: "缺密码",
    E.BAD_PW: "密码未命中",
    PAUSED: "待续试",
    E.CORRUPT: "数据损坏",
    E.UNSUPPORTED: "格式不支持",
    E.ERROR: "失败",
    E.TIMEOUT: "超时",
}


def status_cn(s: str) -> str:
    return _STATUS_CN.get(s, s)


class Processor:
    def __init__(self, cfg: Config, engine: E.Engine, vault: Vault,
                 pending: PendingQueue | None = None):
        self.cfg = cfg
        self.engine = engine
        # 让外部命令能被「停止」立刻打断（引擎是共享单例，回调也是同一份）
        if cfg.stop_check is not None:
            engine.stop_check = cfg.stop_check
        self.vault = vault
        self.pending = pending if pending is not None else PendingQueue(
            Path(__file__).resolve().parent.parent / "cache")

    # ---------------- 输出目录 ----------------

    def out_dir_for(self, task: Task) -> Path:
        if self.cfg.flat:
            return self.cfg.out_root
        base = self.cfg.out_root / _safe_name(task.stem)
        # ★ 不再支持「覆盖已存在目录」：旧版 overwrite=True 直接复用旧产物目录，
        #   7z -y 会覆盖同名文件，失败后 _cleanup 又把整个目录删掉 —— 上一批
        #   成品会被连锅端。现在一律另建空目录（_2/_3…），旧产物永远只读。
        cand = base
        i = 2
        while cand.exists() and any(cand.iterdir()):
            cand = Path(f"{base}_{i}")
            i += 1
        return cand

    # ---------------- 不重复产物 ----------------

    def _done_candidates(self, task: Task) -> list[Path]:
        base = self.cfg.out_root / _safe_name(task.stem)
        return [base] + [Path(f"{base}_{i}") for i in range(2, 30)]

    def _already_done(self, task: Task) -> Result | None:
        """产物目录里有「同一指纹」的完成标记 → 直接跳过，不再解第二遍。"""
        if self.cfg.flat:
            return None
        fp = self.vault.fingerprint(task.path)
        for cand in self._done_candidates(task):
            m = cand / DONE_MARK
            if not m.is_file():
                continue
            try:
                d = json.loads(m.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if d.get("fp") != fp:
                continue
            try:
                files = [p for p in cand.rglob("*")
                         if p.is_file() and p.name != DONE_MARK]
            except OSError:
                continue
            if not files:
                continue          # 标记在、产物被人移走了 → 重新解
            return Result(
                name=task.path.name, path=str(task.path), kind=task.kind,
                status=E.OK, out_dir=str(cand), password=d.get("password", ""),
                files=len(files), size=sum(p.stat().st_size for p in files),
                message="已解过（产物已存在，跳过重复解压）")
        return None

    def _write_done(self, out_dir: Path, task: Task, outcome: E.Outcome) -> None:
        if self.cfg.flat or out_dir is None:
            return
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / DONE_MARK).write_text(json.dumps({
                "fp": self.vault.fingerprint(task.path),
                "name": task.path.name,
                "password": outcome.password or "",
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "engine": outcome.engine,
            }, ensure_ascii=False, indent=1), "utf-8")
        except OSError:
            pass

    # ---------------- 主流程 ----------------

    def run(self, task: Task) -> Result:
        t0 = time.time()
        res = Result(name=task.path.name, path=str(task.path),
                     kind=task.kind, status=E.ERROR)
        # 点「停止」时，线程池里排队中的包不该再开一轮完整解压。
        if self.cfg.stop_check is not None:
            try:
                if self.cfg.stop_check():
                    res.status = PAUSED
                    res.message = "已停止（排队中，未开始）"
                    res.elapsed = time.time() - t0
                    return res
            except Exception:
                pass

        # ★ 不重复产物：同一指纹的包以前完整解过就直接跳过。
        #   递归扫描会把「已解产物目录里的内层压缩包」也当新任务，旧版每轮
        #   重解一遍并生成 _2/_3 目录；同名的新批次包（内容不同）指纹不同，
        #   不会被误跳过。
        already = self._already_done(task)
        if already is not None:
            return already

        out_dir = self.out_dir_for(task)
        res.out_dir = "" if self.cfg.flat else str(out_dir)
        # ★ 记下「本轮开始前输出目录里已有什么」，失败清理时只删新增项。
        #   flat 模式下 out_dir == out_root（装着以前所有成品），旧版 _cleanup
        #   直接 rmtree(out_root)，一次失败就把整批产物清空 —— 实测可复现。
        self._baseline = _snapshot(out_dir)
        self._baseline_root = str(out_dir) in self._baseline

        info = self.engine.inspect(task.path, password=None, timeout=90)
        res.size = info["size"] or 0

        # 加密包的 `7z l` 拿不到解压后体积（size=0），旧版直接跳过空间检查。
        # 用「整组分卷体积 × 3 倍膨胀」兜底，宁可保守提示也别把盘撑爆。
        need = res.size or max(task.group_bytes, task.size) * 2
        if self.cfg.check_space and need:
            lack = _space_short(out_dir, need)
            if lack:
                res.status = E.ERROR
                res.message = lack
                res.elapsed = time.time() - t0
                return res

        # 1) 先试无密码（绝大多数包走到这就结束了）
        outcome = self._attempt(task, out_dir, None)
        res.tried = 0   # 无密码那次不算「试密码」
        if outcome.ok:
            return self._finish(res, outcome, t0, out_dir, task)

        if outcome.status not in (E.NEED_PW, E.BAD_PW):
            # 不是密码问题：损坏 / 不支持 / 其他，试密码也没意义
            res.status = outcome.status
            res.message = outcome.message
            res.elapsed = time.time() - t0
            self._cleanup(out_dir)
            return res

        # 2) 需要密码
        fp = self.vault.fingerprint(task.path)
        cached = self.vault.cache.get(fp)
        pws = list(self.vault.candidates(extra=[cached] if cached else None,
                                         variants=self.cfg.variants))
        total = len(pws)

        # ZIP 的加密头自带校验值（AES 的 pv / ZipCrypto 的头末字节），纯计算就能筛掉
        # 99.6% 的候选。原来每条约 60ms（全花在起 7z 进程），现在约 1.3ms，单包快 40 倍以上。
        # 校验有假阳性（AES 1/65536、ZipCrypto 1/256），所以通过的候选照样丢给 7z 复核。
        fast = zipcrack.FastZip.probe(task.path) if self.cfg.fast_zip else None

        # 续跑偏移：跳过「当前模式」里已经试过的候选，避免重复扫、逐步逼近后半段密码。
        # 基础 / 变体两套候选列表长度差很大（变体是基础的三十倍），偏移必须分模式记录。
        pw_digest = self.vault.digest()
        resume_from = 0
        if self.cfg.track_pending:
            resume_from = self.pending.resume_from(fp, self.cfg.variants, total, pw_digest)

        deadline = (t0 + self.cfg.pw_budget_sec) if self.cfg.pw_budget_sec > 0 else None
        paused = False
        stopped = False     # 用户点了停止（循环内也能立刻响应，不用等一个包跑完）
        found_pw = None  # 仅在「确认命中」时记录；试密码阶段一律不写盘/不删盘
        unsure: list[tuple[int, str]] = []   # 校验超时/无法判定，不能当成「密码不对」

        # 复核超时按体积给：正确密码的 `7z t` 要读完整个包（实测 2.7GB ≈ 23 秒单跑），
        # 旧代码固定 60 秒，多包并发抢盘时正解必然超时 → 被当错密码丢掉。
        # 这是 0721 那次「明明密码在密码本里却报不匹配」的真凶。
        # 分卷包首卷只有几 MB，但 `7z t` 要读完整组；用 group_bytes 才不会
        # 给几十 GB 的分卷组算出一个 120 秒的超时。
        whole = max(task.group_bytes, task.size)
        # ★ 正确密码的校验要读完整包，jobs 路并发抢同一块盘时单路带宽会掉到
        #   1/jobs。旧版按「独占 6MB/s」算，16 并发时正解必然超时被丢。
        conc = max(1, int(self.cfg.concurrent or 1))
        probe_timeout = max(120.0, min(7200.0,
                            whole / (6 * 1024 * 1024) * (conc ** 0.5) + 60))

        skipped = 0
        last_stop = 0.0
        for i, pw in enumerate(pws):
            if skipped < resume_from:
                skipped += 1
                continue
            # 停止检查放在最前面：每 256 条或每 0.5 秒看一次。
            # 变体模式下单包有几万条候选，只在任务边界检查等于「点了停止还要等十几小时」。
            if self.cfg.stop_check is not None and (
                    not (i & 0xFF) or time.time() - last_stop >= 0.5):
                last_stop = time.time()
                try:
                    if self.cfg.stop_check():
                        stopped = True
                        break
                except Exception:
                    pass
            # 时限 / 次数预算都用「本趟已试次数」判断，不能用绝对下标 i——
            # 续跑时 i 已是几千，会一进来就判超预算而从不试那个位置的密码。
            if deadline and time.time() > deadline:
                paused = True
                break
            if self.cfg.max_tries and res.tried >= self.cfg.max_tries:
                paused = True
                break
            if self.cfg.pw_budget_tries and res.tried >= self.cfg.pw_budget_tries:
                paused = True
                break

            res.tried += 1
            if self.cfg.on_pw is not None:
                try:
                    self.cfg.on_pw(1)
                except Exception:
                    pass
            # 快速校验先挡一层：不通过就绝不起 7z 进程（零磁盘副作用）。
            # ★ 但非 ASCII 密码不适用：ZIP 加密头校验按字节算，快速校验用 UTF-8，
            #   7-Zip 对 ZIP 的密码却是另一套编码（实测中文密码连建包都 rc=2）。
            #   这类密码必须让 7z 亲自判一次，绝不能被加密头校验静默筛掉。
            # ★ 抽样直试兜底：加密头校验的参数提取若出偏差（AES 强度读错、
            #   ZIP64 尺寸、多条目只用第一个、非 UTF-8 密码），整本密码本会被
            #   静默筛掉。每 500 条 + 首尾各 20 条绕过快速校验，直接让 7z 判一次。
            bypass_fast = (i - resume_from < 20 or i % 500 == 0
                           or i >= total - 20)
            if fast is not None and pw.isascii() and not bypass_fast:
                if not fast.check(pw):
                    continue
                # 加密头校验已过（ZipCrypto 还验过首块明文），假阳性极低。
                # 再起 `7z t` 是白读一遍整个包（10GB 要 211 秒），而解压本来就要做。
                # 直接真解压：对了就是终点，错了只留几个 0 字节空壳，立刻清掉。
                outcome = self.engine.extract(task.path, out_dir, password=pw,
                                              timeout=self._extract_timeout(task))
                if outcome.ok:   # 含 OK_WARN；删源包仍只认严格 OK（见 _finish）
                    self._record_hit(fp, pw)
                    return self._finish(res, outcome, t0, out_dir, task)
                self._cleanup(out_dir)
                if outcome.status in (E.NEED_PW, E.BAD_PW):
                    continue          # 假阳性，换下一条候选
                unsure.append((i, pw))   # 没判完（超时/损坏），留到兜底
                continue
            # 非 ZIP（RAR/7z）、或非 ASCII 密码：没有可靠的加密头校验值，
            # 只能用 `7z t` 无盘校验（这类候选很少，起进程的成本可忽略）。
            test = self.engine.test_password(task.path, pw, timeout=probe_timeout)
            if test.status in (E.NEED_PW, E.BAD_PW):
                continue  # 密码不对，零磁盘副作用，直接试下一个
            if test.status in (E.OK, E.OK_WARN):
                found_pw = pw  # 确认命中，跳出循环，稍后只做一次真解压
                break
            # TIMEOUT / ERROR / CORRUPT：`t` 没能给出结论 —— **绝不等于密码不对**。
            # 正确密码的 `t` 要读完整个包，大包并发时超时是常态；丢了它就永远解不开。
            # 先记下来，等整包候选跑完再用真解压复核（解压本来就是命中后必经的一步）。
            unsure.append((i, pw))

        # 兜底复核：上面没能判定的候选，用真解压下定论。
        # ★ 旧版只复核 unsure[:3]，第 4 条起的正解会被永远漏掉（并发时超时很常见）。
        #   现在全量复核，但每条前都检查「停止」，且严格只认无警告的成功。
        if found_pw is None and unsure and not stopped:
            for _idx, pw in unsure:
                if self.cfg.stop_check is not None:
                    try:
                        if self.cfg.stop_check():
                            stopped = True
                            break
                    except Exception:
                        pass
                outcome = self.engine.extract(task.path, out_dir, password=pw,
                                              timeout=self._extract_timeout(task))
                if outcome.ok:   # 含 OK_WARN；删源包仍只认严格 OK（见 _finish）
                    self._record_hit(fp, pw)
                    return self._finish(res, outcome, t0, out_dir, task)
                # 假阳性 / 包损坏：清掉半成品，继续下一条
                self._cleanup(out_dir)

        # 只有确认命中的密码才做一次真解压（解压前 _cleanup 只清空壳，无残留删除）
        if found_pw is not None:
            outcome = self.engine.extract(task.path, out_dir, password=found_pw,
                                         timeout=self._extract_timeout(task))
            if outcome.ok:   # 与 test_password 的 OK_WARN 口径保持一致
                self._record_hit(fp, found_pw)
                return self._finish(res, outcome, t0, out_dir, task)
            # t 判 OK 但 x 仍失败：包可能损坏/超时。★ 绝不能清掉队列——
            # 旧版在这里 _forget_pending，这个包以后再也不会被扫到，密码明明
            # 猜对了却永久失联。记回待续试，并优先复用这个密码。
            res.status = outcome.status
            res.message = (outcome.message or "校验通过但解压未成功") + "（保留原包，下次优先重试）"
            res.elapsed = time.time() - t0
            self._cleanup(out_dir)
            self.vault.remember(fp, found_pw)
            if self.cfg.track_pending and task.path.exists():
                self.pending.add(task, 0, len(self.vault.items), res.message,
                                 mode="var" if self.cfg.variants else "base",
                                 cand_len=total, pw_digest=pw_digest)
            return res

        self._cleanup(out_dir)
        res.exhausted = not (paused or stopped)
        tested_total = resume_from + res.tried
        # 有「没判完」的候选时，绝不能宣称已穷尽：那样会把整包永久划进「密码不在本里」，
        # 而真正的原因只是校验超时。
        blocked = bool(unsure) and found_pw is None and not (paused or stopped)
        safe_tried = res.tried
        if blocked:
            first_bad = unsure[0][0] - resume_from
            safe_tried = max(0, min(res.tried, first_bad))
        if stopped:
            res.status = PAUSED
            remain = max(1, total - tested_total)
            res.message = f"已手动停止（已试 {tested_total} 条，还剩约 {remain} 条）"
        elif paused:
            res.status = PAUSED
            remain = max(1, total - tested_total)
            res.message = f"试了 {tested_total} 条未中，还剩约 {remain} 条未试（可稍后继续）"
        elif blocked:
            res.status = PAUSED
            res.exhausted = False
            hint = (f"，这个包 {fmt_size(task.size)}，校验要整包读一遍"
                    if task.size >= 512 * 1024 * 1024 else "")
            res.message = (f"有 {len(unsure)} 条候选没能判完（校验超时{hint}），"
                           f"下次会优先重试")
        elif self.vault.items:
            res.status = E.BAD_PW
            # 这句以前写死「含变体」，但基础趟根本没开变体，会让人以为已经穷尽了。
            scope = "密码本+变体" if self.cfg.variants else "密码本（未开变体）"
            res.message = f"{scope} {total} 条已全部试完，均不匹配"
        else:
            res.status = E.NEED_PW
            res.message = "没有密码本，且该包需要密码"

        if self.cfg.track_pending and task.path.exists():
            if paused or stopped or blocked:
                # 预算用完 / 用户叫停 / 有候选没判完 → 记回待续试，下次从断点续跑
                self.pending.add(task, safe_tried, len(self.vault.items), res.message,
                                 mode="var" if self.cfg.variants else "base",
                                 cand_len=total, pw_digest=pw_digest)
            elif not self.cfg.variants:
                # 基础密码本这一轮全试完仍无匹配 → 留着给变体模式继续试
                self.pending.add(task, res.tried, len(self.vault.items), res.message,
                                 mode="base", cand_len=total, pw_digest=pw_digest)
            else:
                # 变体也真跑完了仍无匹配 → 标记为「已穷尽/待决策」**保留**在待续试队列。
                # ★ 必须把本轮密码本指纹/长度写进记录，否则补了新密码后
                #   「是否到期」永远算不对（旧版只更新 note，pwAtTry 停在 1615）。
                self.pending.mark_exhausted(
                    fp, res.message,
                    pw_count=len(self.vault.items), cand_len=total,
                    pw_digest=pw_digest, path=str(task.path),
                    name=task.path.name, size=task.size,
                    members=[str(m) for m in getattr(task, "members", [task.path])])

        res.elapsed = time.time() - t0
        return res

    def _attempt(self, task: Task, out_dir: Path, pw: str | None) -> E.Outcome:
        if pw is not None:
            self._cleanup(out_dir)  # 上一轮失败留下的空壳清掉，避免混入
        return self.engine.extract(task.path, out_dir, password=pw,
                                   timeout=self._extract_timeout(task))

    def _extract_timeout(self, task: Task) -> float:
        """解压超时按包体积给。

        写死 300 秒会直接坑死大包：10.2GB 的 zip 解到一半被砍，然后半成品被清掉，
        界面显示「超时中断」——密码明明是对的，白跑 8 分钟。
        8MB/s 是保守下限，再加 180 秒余量。
        """
        if self.cfg.timeout:
            return float(self.cfg.timeout)
        whole = max(task.group_bytes, task.size)
        conc = max(1, int(self.cfg.concurrent or 1))
        return max(600.0, min(10800.0,
                   whole / (8 * 1024 * 1024) * (conc ** 0.5) + 180))

    def _finish(self, res: Result, outcome: E.Outcome, t0: float,
                out_dir: Path | None = None, task: Task | None = None) -> Result:
        res.status = outcome.status
        res.password = outcome.password or ""
        res.files = outcome.files
        if outcome.size:
            res.size = outcome.size
        res.message = outcome.message if outcome.status == E.OK_WARN else ""

        if out_dir is not None and not self.cfg.flat:
            # 解开 tar.gz 套 zip 这类双层包
            if self.cfg.nested:
                try:
                    self._unwrap_nested(out_dir, outcome.password)
                except OSError:
                    pass
            # 以磁盘实际内容为准统计文件数（及缺失时的体积）：
            # 个别 RAR 的 7z 汇总行把 Files 打在 “Folders: 0 Files: 1” 同一行，
            # 锚点匹配会漏记导致 files=0，进而在开启“删除原包”时误判成功包为空。
            # 直接数磁盘最稳。
            try:
                allf = [p for p in out_dir.rglob("*") if p.is_file()]
                if allf:
                    res.files = len(allf)
                    if not res.size:
                        res.size = sum(p.stat().st_size for p in allf)
            except OSError:
                pass

        # 只有严格成功才落完成标记；带警告的包下次仍要重解
        if task is not None and outcome.status == E.OK and out_dir is not None:
            self._write_done(out_dir, task, outcome)
        # 二次解压出来的内层加密包，自动回炉排队（用完整密码本重试），
        # 不再等用户手工发现。
        if task is not None and out_dir is not None:
            self._queue_nested(out_dir, task)

        res.elapsed = time.time() - t0
        if self.cfg.flat:
            res.out_dir = str(self.cfg.out_root)

        # 成功且用户要求删原包。★ 只认严格 OK：7z rc=1(有警告/部分文件失败)
        # 以前也算 ok=True，会把「只解出 0 字节空壳」的包当成成功并把原包删掉。
        suspicious = False
        if task is not None and self.cfg.delete_after and outcome.status == E.OK:
            n, err = self._delete_sources(task, res, outcome.files)
            res.deleted = n
            if err:
                res.message = (res.message + "；" if res.message else "") + err
            suspicious = bool(err and "未删除原包" in err)
        elif task is not None and self.cfg.delete_after and outcome.ok:
            res.message = (res.message + "；" if res.message else "") + \
                "解压带警告，未删除原包（请人工复核产物）"
            suspicious = True

        # 产物可疑时**不要**把包从待续试队列摘掉：源包还在、密码没确认，
        # 摘掉以后「续跑」就再也找不到它了。
        if task is not None:
            if suspicious and self.cfg.track_pending and task.path.exists():
                self.pending.add(task, 0, len(self.vault.items),
                                 res.message or "产物可疑，保留原包待复核",
                                 mode="base", cand_len=0,
                                 pw_digest=self.vault.digest())
            else:
                self._forget_pending(self.vault.fingerprint(task.path))

        return res

    def _queue_nested(self, out_dir: Path, task: Task) -> None:
        """产物里还有没解开的加密压缩包 → 记进待续试，下一轮用完整密码本重试。"""
        if not self.cfg.track_pending or self.cfg.flat or not out_dir.is_dir():
            return
        try:
            from .probe import scan as _scan
            inner = _scan([out_dir])
        except Exception:
            return
        # 上限 20 个：正常资源包里常混着 APK/JAR，逐个起 7z 探查会拖慢收尾
        for t in inner[:20]:
            try:
                if t.path.resolve() == task.path.resolve():
                    continue
                info = self.engine.inspect(t.path, timeout=15)
            except Exception:
                continue
            if info.get("encrypted") or not info.get("ok", True):
                self.pending.add(
                    t, 0, len(self.vault.items),
                    "二次解压出来的内层加密包，待完整密码本重试",
                    mode="base", cand_len=len(self.vault.items),
                    pw_digest=self.vault.digest())

    def _record_hit(self, fp: str, pw: str) -> None:
        """命中密码三处归档：本次优先列表 / 本包指纹缓存 / **回灌密码本**。"""
        self.vault.mark_hit(pw)
        self.vault.remember(fp, pw)
        self.vault.remember_hit(pw)

    # ---------------- 删除原压缩包 ----------------

    def _delete_sources(self, task: Task, res: Result,
                        expected_files: int = 0) -> tuple[int, str]:
        """删除原始压缩包（分卷整组删）。

        五道闸，缺一不可：
          1. 只认严格 OK（rc=0 无警告），有警告根本不调用
          2. 平铺模式禁止删除：产物与别的包混在一个目录，无法确认归属
          3. 输出里必须有文件，且**至少有一个非空文件**——错密码解出的全是
             0 字节空壳，旧版只看「有没有文件」就放行了（沙盘实测删掉原包）
          4. 只删扫描阶段记录下来的 members，绝不按通配符扩大范围
          5. 删除失败逐个记账，绝不假装成功
        """
        if res.files <= 0:
            return 0, "未删除原包：解压产出为空，保守起见保留"
        if self.cfg.flat:
            return 0, "未删除原包：平铺模式无法确认产物归属，保守起见保留"

        od = Path(res.out_dir)
        if not od.exists():
            return 0, "未删除原包：输出目录不存在，保守起见保留"
        try:
            real = [p for p in od.rglob("*") if p.is_file()]
            if not real:
                return 0, "未删除原包：输出目录里没有文件，保守起见保留"
            if not any(p.stat().st_size > 0 for p in real):
                return 0, "未删除原包：产物全是 0 字节空壳，保守起见保留"
        except OSError:
            return 0, "未删除原包：无法确认输出内容，保守起见保留"

        # 部分加密的 ZIP 可能「只解出没加密的那几个文件」还返回 rc=0。
        # 7z 汇总里声明的文件数比磁盘实际多 → 说明没解全，绝不能删源包。
        if expected_files and res.files < expected_files:
            return 0, (f"未删除原包：归档声明 {expected_files} 个文件、"
                       f"实际只解出 {res.files} 个，保守起见保留")

        # 产物里还留着没解开的加密压缩包时，外层源包是它的唯一副本。
        from .probe import is_archive_name
        try:
            cands = [p for p in od.rglob("*")
                     if p.is_file() and p.name != DONE_MARK
                     and is_archive_name(p.name)][:8]
        except OSError:
            cands = []
        for c in cands:
            try:
                inf = self.engine.inspect(c, timeout=20)
            except Exception:
                continue
            if inf.get("encrypted") or not inf.get("ok", True):
                return 0, ("未删除原包：产物里还有未解开的加密压缩包"
                           "（外层是唯一副本），保守起见保留")

        members = list(getattr(task, "members", None) or [task.path])
        n = 0
        skipped: list[str] = []
        for m in members:
            try:
                if not m.exists():
                    continue
                if self.cfg.trash_dir:
                    self.cfg.trash_dir.mkdir(parents=True, exist_ok=True)
                    dest = self.cfg.trash_dir / m.name
                    if dest.exists():
                        # 秒级时间戳在同一批里会撞名（同名分卷/重跑），
                        # 撞了就把之前移走的那份覆盖掉。改用纳秒 + 递增兜底。
                        dest = self.cfg.trash_dir / (
                            m.stem + f"_{time.time_ns()}" + m.suffix)
                    shutil.move(str(m), str(dest))
                else:
                    delutil.rm_file(m)
                n += 1
            except OSError as exc:
                skipped.append(f"{m.name}({exc.__class__.__name__})")

        if skipped:
            return n, f"原包 {len(skipped)} 个未能删除: {', '.join(skipped[:3])}"
        return n, ""

    def _forget_pending(self, fp: str) -> None:
        try:
            self.pending.remove(fp)
        except Exception:
            pass

    # ---------------- 嵌套包 ----------------

    def _unwrap_nested(self, out_dir: Path, password: str | None, depth: int = 0) -> int:
        """tar.gz / zip 套 zip 这类双层包：解到底，返回额外解开的层数。

        只在「输出目录里恰好只剩一个文件且它还是压缩包」时动作，
        所以不会误伤正常内容，也天然避免无限递归。
        """
        if depth >= 3 or not out_dir.is_dir():
            return 0
        files = [p for p in out_dir.rglob("*") if p.is_file()]
        if len(files) != 1:
            return 0
        only = files[0]
        if not is_archive_name(only.name):
            return 0
        tmp = out_dir.parent / (out_dir.name + ".__nested")
        delutil.rmtree(tmp)
        try:
            # 旧版这里没给超时，套娃包损坏时会永久挂住整个工作线程
            out = self.engine.extract(only, tmp, password=password,
                                      timeout=max(600.0, only.stat().st_size / (8 * 1024 * 1024) + 180))
            if not out.ok:
                return 0
            delutil.rm_file(only)
            out_dir.mkdir(parents=True, exist_ok=True)
            for item in list(tmp.iterdir()):
                dest = out_dir / item.name
                if dest.exists():
                    dest = out_dir / (item.name + ".2")
                shutil.move(str(item), str(dest))
        finally:
            delutil.rmtree(tmp)
        return 1 + self._unwrap_nested(out_dir, password, depth + 1)

    def _cleanup(self, out_dir: Path) -> None:
        """只删「本轮新建」的内容，本轮之前就存在的成品一律不动。

        旧版直接 rmtree(out_dir)：flat 模式 out_dir 就是输出根（装着以前所有
        成品），一次失败清理会把整批产物删光；overwrite 模式同理。沙盘已复现。
        """
        if not out_dir.exists():
            return
        base = getattr(self, "_baseline", None)
        if base is None:
            return                      # 没有基线，宁可留垃圾也绝不误删
        if not out_dir.is_dir():
            if str(out_dir) not in base:
                delutil.rm_file(out_dir)
            return
        try:
            for child in list(out_dir.iterdir()):
                if str(child) not in base:
                    delutil.rmtree(child)
        except OSError:
            return
        if str(out_dir) not in base:
            try:
                if not any(out_dir.iterdir()):
                    delutil.rmtree(out_dir)
            except OSError:
                pass


def _snapshot(p: Path) -> set[str]:
    """记录本轮开始前输出目录里已有的顶层项（7z 只会往里新建条目）。"""
    try:
        if p.is_dir():
            return {str(p)} | {str(c) for c in p.iterdir()}
    except OSError:
        pass
    return set()


_RESERVED = {"con", "prn", "aux", "nul"} | {
    f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


def _safe_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    s = "".join("_" if c in bad else c for c in name).strip(" .")
    # Windows 设备保留名（CON/PRN/AUX/NUL/COM1…）会让 mkdir / 写入失败
    if s.lower().split(".")[0] in _RESERVED:
        s = "_" + s
    # 单级目录名过长会撞 MAX_PATH，截断时保留可辨识前缀
    if len(s) > 120:
        s = s[:120].rstrip(" .") or "archive"
    return s or "archive"


def _space_short(target: Path, need: int) -> str:
    """返回空间不足的提示；够用返回空串。"""
    probe = Path(target)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return ""
    if need > free:
        return f"空间不足: 需 {need / 2**30:.1f}GB, 剩余 {free / 2**30:.1f}GB"
    return ""
