"""待续试队列。

解决「密码本还没试完就先跳过，回头再试」这件事。

记录内容（cache/pending.json）：
    fingerprint -> {path, name, size, members, tried_base, tried_var, tried,
                    pwAtTry, pwDigest, candLen, lastTry, note, exhausted, decision}

关键字段（★ 2026-11-14 加固）：
  - candLen   = 上次尝试时「候选列表」的长度。列表增删 → 旧下标作废，断点归零。
  - pwDigest  = 上次尝试时「密码本内容」的指纹。**条数不变但内容改了**也要归零重扫，
                否则「换掉一条密码」后，已穷尽的包永远不会被重新排队。
  - pwAtTry   = 上次尝试时密码本条数（兼容旧数据/展示用）。
  - exhausted = 当前密码本(含变体)全试完仍不匹配，留在队列里等用户决策。
  - decision  = wait(默认) | enumerate(挂机枚举) | retry(立即再试)。

★ 断点绝不能「累加」：密码本一变，上一轮试过的条数属于**另一条候选列表**，
  继续往上加会让下次从第 5 万条续跑，新补的密码全被静默跳过（实测 9.21HH.zip
  旧 var=50608，新列表只试了 3000 条却记成 53608）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .probe import Task


_INSTANCES: dict[str, "PendingQueue"] = {}
_CLASS_LOCK = threading.Lock()


class PendingQueue:
    """同一个 cache 目录全局共用一个实例。

    ★ 旧版 webui 里到处写 PendingQueue(BASE/"cache")，每个实例各自持一份
      items 快照；api_decide / api_forget 用新实例改一条、_save() 就把正在
      跑的那份 Processor 写的结果整份覆盖掉（跨实例丢记录）。
    """

    def __new__(cls, cache_dir: Path):
        key = str(Path(cache_dir).resolve()).lower()
        with _CLASS_LOCK:
            inst = _INSTANCES.get(key)
            if inst is None:
                inst = super().__new__(cls)
                inst._ready = False
                _INSTANCES[key] = inst
            return inst

    def __init__(self, cache_dir: Path):
        if getattr(self, "_ready", False):
            return
        self.path = Path(cache_dir) / "pending.json"
        self._lock = threading.RLock()
        self.items: dict[str, dict] = self._load()
        self._ready = True

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            # ★ 旧版把损坏文件当空队列直接返回 {}，断点记录静默全丢。
            #   先留一份现场，便于人工恢复。
            try:
                bad = self.path.with_name(
                    self.path.name + ".bad." + time.strftime("%Y%m%d_%H%M%S"))
                self.path.replace(bad)
                print(f"[pending] 队列文件损坏已另存 {bad.name}: {exc}", flush=True)
            except OSError:
                pass
            return {}

    def _save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # ★ 多包并发 add() 时，旧版共用 pending.tmp，会互相覆盖 / 文件被占用。
            #   每线程独立临时名 + 锁，保证不丢记录。
            tmp = self.path.with_name(
                self.path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=1), "utf-8")
                tmp.replace(self.path)
            except OSError as exc:
                print(f"[pending] 写入失败(本轮断点可能未保存): {exc}", flush=True)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    # ---------------- 写 ----------------

    def add(self, task: Task, tried: int, pw_count: int, note: str = "",
            mode: str = "base", cand_len: int = 0, pw_digest: str = "") -> None:
        """记回待续试队列。

        mode="base" / "var" 两套候选长度差几十倍，偏移必须分模式累计。
        ★ 只要 candLen 或 pwDigest 与上次不同（或旧记录缺这两个字段），
          就说明候选列表换了，旧偏移**一律作废**，从本趟重新计。
        """
        from .passwords import Vault
        fp = Vault.fingerprint(task.path)
        with self._lock:
            prev = self.items.get(fp, {})
            mode_key = "var" if mode == "var" else "base"
            lens = dict(prev.get("candLens") or {})
            if not lens and prev.get("candLen"):
                lens = {prev.get("lastMode") or "base": prev["candLen"]}
            old_mode_len = lens.get(mode_key, 0)
            old_digest = prev.get("pwDigest") or ""
            digest_changed = (not old_digest
                              or (pw_digest and pw_digest != old_digest))
            len_changed = bool(cand_len and old_mode_len
                               and cand_len != old_mode_len)
            if digest_changed:
                # 密码本换了 → 两套偏移都作废
                tb = tv = 0
            elif not old_mode_len or len_changed:
                # 当前模式第一次记账 / 长度变了：只重置「当前模式」的偏移。
                # ★ 旧版在这里把两套一起清零，导致基础趟试完后一切到变体趟，
                #   基础的 100 条记录也归零；再切回来又清掉变体的 3000 条，
                #   两边永远累加不起来。
                tb = 0 if mode_key == "base" else int(prev.get("tried_base", 0) or 0)
                tv = 0 if mode_key == "var" else int(prev.get("tried_var", 0) or 0)
            else:
                tb = int(prev.get("tried_base", 0) or 0)
                tv = int(prev.get("tried_var", 0) or 0)
            if mode == "var":
                tv += tried
            else:
                tb += tried
            lens[mode_key] = cand_len or old_mode_len
            self.items[fp] = {
                "path": str(task.path),
                "name": task.path.name,
                "size": task.size,
                "members": [str(m) for m in getattr(task, "members", [task.path])],
                "tried_base": tb,
                "tried_var": tv,
                "tried": tb + tv,
                "pwAtTry": pw_count,
                "pwDigest": pw_digest or old_digest,
                "candLen": cand_len or old_mode_len,
                "candLens": lens,
                "lastMode": mode_key,
                "lastTry": time.strftime("%Y-%m-%d %H:%M:%S"),
                "note": note or prev.get("note", ""),
                "exhausted": False,                       # 重新排入 = 仍尝试中
                "decision": prev.get("decision", "wait"),  # 保留用户决策
            }
            self._save()

    def mark_exhausted(self, fp: str, note: str = "", pw_count: int = 0,
                       cand_len: int = 0, pw_digest: str = "",
                       path: str = "", name: str = "", size: int = 0,
                       members: list | None = None) -> None:
        """密码本(含变体)全试完仍无匹配：标记「已穷尽/待决策」，**保留在队列**。

        ★ 必须同时把 pwAtTry / pwDigest / candLen 更新成「这一轮用的密码本」，
          否则补了新密码后 pw_count > 旧 pwAtTry 会一直成立，或反过来永远不成立。
        """
        with self._lock:
            v = self.items.get(fp)
            if not v:
                # 没有前置记录（例如基础趟没暂停过）也要补一条，否则这个包
                # 连「已穷尽」状态都没有，下次会被当成新包反复全量重扫。
                # ★ path 必须由调用方给全，空 path 会让 alive=False，
                #   界面永远看不到、也永远不会再重试这个包。
                v = self.items[fp] = {
                    "path": path, "name": name or (path.rsplit("\\", 1)[-1] if path else ""),
                    "size": size, "members": [str(m) for m in (members or [])],
                    "tried_base": 0, "tried_var": 0, "tried": 0,
                    "decision": "wait",
                }
            v["exhausted"] = True
            v["lastTry"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if pw_count:
                v["pwAtTry"] = pw_count
            if pw_digest:
                v["pwDigest"] = pw_digest
            if cand_len:
                v["candLen"] = cand_len
                lens = dict(v.get("candLens") or {})
                lens["var"] = cand_len
                v["candLens"] = lens
                v["lastMode"] = "var"
            if note:
                v["note"] = note
            self._save()

    def set_decision(self, fp: str, decision: str) -> bool:
        """用户决策：wait(等密码本) | enumerate(挂机枚举) | retry(立即再试)。"""
        if decision not in ("wait", "enumerate", "retry"):
            return False
        with self._lock:
            v = self.items.get(fp)
            if not v:
                return False
            v["decision"] = decision
            if decision in ("retry", "enumerate"):
                v["exhausted"] = False
            self._save()
        return True

    def resume_from(self, fp: str, variants: bool, total: int = 0,
                    pw_digest: str = "") -> int:
        """该包在「当前模式」下已经试过多少个候选，续跑时跳过它们。

        ★ 偏移量只有在「候选列表逐条一致」时才有意义。以下任一情况一律归零：
            - 旧记录没有 candLen / pwDigest（旧格式，实测本体 pending.json 有 44 条）
            - 候选长度变了（补密码本、开/关变体）
            - 密码本内容指纹变了（改密码、回灌命中密码）
            - 记录的偏移超过了当前列表长度（脏数据，防止「一条都不试就报全部试完」）
        """
        with self._lock:
            v = self.items.get(fp, {})
            mode_key = "var" if variants else "base"
            lens = v.get("candLens") or {}
            old_len = lens.get(mode_key) or v.get("candLen") or 0
            old_digest = v.get("pwDigest") or ""
            if not old_len or not old_digest:
                return 0
            if total and old_len != total:
                return 0
            if pw_digest and old_digest != pw_digest:
                return 0
            off = int(v.get("tried_var" if variants else "tried_base", 0) or 0)
            limit = total or old_len
            return max(0, min(off, limit))
        return 0

    def remove(self, fp: str) -> bool:
        with self._lock:
            if fp in self.items:
                del self.items[fp]
                self._save()
                return True
        return False

    def remove_by_path(self, path: str) -> bool:
        with self._lock:
            for fp, v in list(self.items.items()):
                if v.get("path") == path:
                    del self.items[fp]
                    self._save()
                    return True
        return False

    # ---------------- 读 ----------------

    @staticmethod
    def _outdated(x: dict, pw_count: int, pw_digest: str) -> bool:
        """这个包用的密码本，和现在的是否不同。"""
        if pw_digest:
            return (x.get("pwDigest") or "") != pw_digest
        return pw_count > (x.get("pwAtTry") or 0)

    def all(self) -> list[dict]:
        with self._lock:
            snap = [(fp, dict(v)) for fp, v in self.items.items()]
        out = []
        for fp, rec in snap:
            rec["fp"] = fp
            # Path("") 在 Windows 上等价于 "."，exists() 会返回 True，
            # 空 path 的脏记录会被当成「文件还在」永远排在队列里。
            rec["alive"] = bool(rec.get("path")) and Path(rec["path"]).exists()
            rec.setdefault("exhausted", False)
            rec.setdefault("decision", "wait")
            rec["stuck"] = bool(rec["exhausted"])
            out.append(rec)
        out.sort(key=lambda x: x.get("lastTry", ""), reverse=True)
        return out

    def stuck(self) -> list[dict]:
        return [x for x in self.all() if x["stuck"]]

    def due(self, pw_count: int = 0, pw_digest: str = "") -> list[dict]:
        """密码本内容变了（补/改了密码），或用户标记挂机枚举 → 该包到期可再试。"""
        return [x for x in self.all()
                if x["alive"]
                and (self._outdated(x, pw_count, pw_digest)
                     or x.get("decision") == "enumerate")]

    def select_for_retry(self, pw_count: int, include_wait: bool = False,
                         pw_digest: str = "") -> list[dict]:
        out = []
        for x in self.all():
            if not x["alive"]:
                continue
            if x["stuck"]:
                if (self._outdated(x, pw_count, pw_digest)
                        or x.get("decision") in ("enumerate", "retry")
                        or include_wait):
                    out.append(x)
            else:
                out.append(x)
        return out

    def paths_due(self, pw_count: int = 0, pw_digest: str = "") -> list[str]:
        return [v["path"] for v in self.due(pw_count, pw_digest)]

    def count(self) -> int:
        with self._lock:
            return len(self.items)
