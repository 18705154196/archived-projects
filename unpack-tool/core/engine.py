"""解压引擎封装。

主引擎: 7-Zip 25.01 (覆盖 7z/zip/rar/rar5/tar/gz/bz2/xz/zst/cab/iso/wim/msi 等)
备用引擎: WinRAR 的 UnRAR.exe (RAR 分卷 / -hp 加密头更稳)

设计要点
- 永远 stdin=DEVNULL 且显式传 -p: 不给密码时 7z 会交互式提问并卡死
- 永远 -sccUTF-8: 否则中文文件名在 stderr 里是 GBK，无法可靠解析
- 永远 CREATE_NO_WINDOW: 批量跑的时候不要弹黑框
- 失败一律由调用方清理输出目录: 错误密码会留下 0 字节空壳文件
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000

# 结果状态
OK = "ok"
OK_WARN = "ok_warn"
NEED_PW = "need_password"
BAD_PW = "bad_password"
CORRUPT = "corrupt"
UNSUPPORTED = "unsupported"
ERROR = "error"
TIMEOUT = "timeout"

_UNRAR_CANDIDATES = (
    r"C:\Program Files\WinRAR\UnRAR.exe",
    r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
)
_SZ_CANDIDATES = (
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
)

# 报错文本 -> 状态
_NEED_PW_PAT = re.compile(
    r"wrong password|cannot open encrypted archive|encrypted archive|"
    r"password is incorrect|密码错误",
    re.I,
)
_CORRUPT_PAT = re.compile(
    r"data error|crc failed|crc error|checksum error|unexpected end of data|"
    r"headers error|is not archive|data is corrupted",
    re.I,
)
_UNSUPPORTED_PAT = re.compile(
    r"cannot open the file as archive|is not supported|unsupported method|"
    r"can not open the file as|no files to process",
    re.I,
)


def _decode(raw: bytes) -> str:
    """7z 输出已是 UTF-8；UnRAR 在中文系统是 GBK。两者都兜住。"""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        pass
    return raw.decode("utf-8", "replace")


@dataclass
class Outcome:
    status: str
    rc: int = 0
    password: str | None = None
    files: int = 0
    size: int = 0
    engine: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in (OK, OK_WARN)


class Engine:
    """封装 7z / unrar 的调用。线程安全（无共享可变状态）。"""

    def __init__(self, seventh: str | Path | None = None, unrar: str | Path | None = None):
        self.seven = self._resolve(seventh, _SZ_CANDIDATES, "7z.exe")
        self.unrar = self._resolve(unrar, _UNRAR_CANDIDATES, "UnRAR.exe")
        # 由 Processor 注入：点「停止」时能立刻杀掉正在跑的 7z 子进程，
        # 不必等一个几十 GB 的包解压完（旧版只能等 timeout）。
        self.stop_check = None

    @staticmethod
    def _resolve(explicit, candidates, name):
        if explicit:
            p = Path(explicit)
            if p.exists():
                return p
            raise FileNotFoundError(f"指定的 {name} 不存在: {explicit}")
        here = Path(__file__).resolve().parent.parent / "bin" / "7z" / name
        if here.exists():
            return here
        for c in candidates:
            if Path(c).exists():
                return Path(c)
        if name == "7z.exe":
            raise FileNotFoundError("找不到 7z.exe，请把 7-Zip 放到 bin/7z/ 下")
        return None  # UnRAR 是可选的

    # ---------------- 低层调用 ----------------

    def _run(self, cmd: list[str], timeout: float | None = None) -> tuple[int, str]:
        """跑外部命令：可超时、**可被「停止」立刻打断**。

        旧版 subprocess.run(timeout=...) 一旦开始就会一直等到结束/超时，
        点停止要等一个 10GB 包解压完（最长 3600 秒）。改成 Popen + 轮询，
        用两个后台线程抽干 stdout/stderr，避免 PIPE 写满导致死锁。
        """
        t0 = time.monotonic()
        try:
            p = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            return 1, f"OSERROR: {exc}"
        chunks = [b"", b""]

        def _drain(i, stream):
            try:
                chunks[i] = stream.read()
            except OSError:
                pass

        readers = [threading.Thread(target=_drain, args=(i, s), daemon=True)
                   for i, s in enumerate((p.stdout, p.stderr))]
        for t in readers:
            t.start()
        while True:
            if p.poll() is not None:
                break
            if self.stop_check is not None:
                stop = False
                try:
                    stop = bool(self.stop_check())
                except Exception:
                    pass
                if stop:
                    p.kill()
                    try:
                        p.wait(timeout=5)
                    except Exception:
                        pass
                    return 124, "STOPPED"
            if timeout is not None and time.monotonic() - t0 > timeout:
                p.kill()
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
                return 124, "TIMEOUT"
            time.sleep(0.15)
        for t in readers:
            t.join(timeout=5)
        return p.returncode, _decode(chunks[0]) + "\n" + _decode(chunks[1])

    def version(self) -> str:
        _, txt = self._run([str(self.seven)], timeout=30)
        m = re.search(r"7-Zip\s+([\d.]+)", txt)
        return m.group(1) if m else "?"

    # ---------------- 归档探查 ----------------

    def inspect(self, path: Path, password: str | None = None, timeout: float = 120) -> dict:
        """列出归档内容，返回 {files, size, encrypted, type, ok, message}。"""
        cmd = [str(self.seven), "l", "-slt", "-sccUTF-8", "-bd", "-p"]
        if password is not None:
            cmd[-1] = f"-p{password}"
        cmd.append(str(path))
        rc, txt = self._run(cmd, timeout=timeout)

        info = {"files": 0, "size": 0, "encrypted": False, "type": "", "ok": rc == 0, "message": ""}
        if rc != 0:
            if _NEED_PW_PAT.search(txt):
                info["encrypted"] = True
                info["message"] = "需要密码才能读取文件列表"
            else:
                info["message"] = self._first_error(txt) or f"列表失败 rc={rc}"
            return info

        for line in txt.splitlines():
            if line.startswith("Type = "):
                info["type"] = line[7:].strip()
            elif line.startswith("Physical Size = "):
                pass
            elif line.startswith("Encrypted = "):
                info["encrypted"] = line[12:].strip() == "+"
            elif line.startswith("Path = "):
                info["files"] += 1  # 首条是归档自身，下面修正
            elif line.startswith("Size = "):
                try:
                    info["size"] += int(line[7:].strip())
                except ValueError:
                    pass
        info["files"] = max(0, info["files"] - 1)
        return info

    def test_password(self, path: Path, password: str | None, timeout: float = 120) -> Outcome:
        """用 `7z t` 校验密码：完整解密 + CRC 校验，全程不写盘、不删盘。

        为什么必须有它：旧流程每试一个密码都「rmtree 输出目录 + 7z x 真解压」，
        上万次尝试的失败残留删除会被 aES 内核影子复制进回收站（实测 2 小时攒出
        2 万多条回收站条目，直接拖垮资源管理器）。
        `t` 命令密码错时在第一个数据块的 CRC 校验就快速失败（头加密包更是毫秒级），
        所以错误密码几乎零成本、零磁盘副作用；密码正确时才让调用方做一次真解压。

        返回：OK/OK_WARN=密码正确；NEED_PW/BAD_PW=密码错误；
        其它状态（CORRUPT/UNSUPPORTED/TIMEOUT/ERROR）= test 无法判定，
        调用方应回落旧的 extract 试探路径（保留 unrar 兜底）。
        """
        cmd = [str(self.seven), "t", "-y", "-sccUTF-8", "-bd", "-p"]
        if password is not None:
            cmd[-1] = f"-p{password}"
        cmd.append(str(path))
        rc, txt = self._run(cmd, timeout=timeout)
        return self._classify(rc, txt, password, "7z-t")

    @staticmethod
    def _first_error(txt: str) -> str:
        for line in txt.splitlines():
            s = line.strip()
            if s.upper().startswith("ERROR"):
                return s
        return ""

    # ---------------- 解压 ----------------

    def extract(
        self,
        path: Path,
        out_dir: Path,
        password: str | None = None,
        timeout: float | None = None,
    ) -> Outcome:
        """解压到 out_dir。调用方负责在失败时清理 out_dir。"""
        out_dir.mkdir(parents=True, exist_ok=True)
        res = self._extract_7z(path, out_dir, password, timeout)

        # 7z 对个别 RAR（非标准分卷 / 强加密头）会失败，回落 UnRAR。
        # ★ 旧版只认 .rar 后缀，part1.rar / .001 / .r00 这类 RAR 分卷首卷
        #   拿不到兜底机会，明明装了 UnRAR 也直接报「不支持」。
        low = path.name.lower()
        rar_like = (low.endswith((".rar", ".rev"))
                    or bool(re.search(r"\.(?:r\d{2}|part\d+\.rar|\d{3})$", low)))
        if res.status in (CORRUPT, UNSUPPORTED) and self.unrar and rar_like:
            alt = self._extract_unrar(path, out_dir, password, timeout)
            if alt.status in (OK, OK_WARN) or (
                alt.status == NEED_PW and res.status != NEED_PW
            ):
                return alt
        return res

    def _extract_7z(self, path, out_dir, password, timeout) -> Outcome:
        cmd = [str(self.seven), "x", "-y", "-sccUTF-8", "-bd", f"-o{out_dir}"]
        cmd.append("-p" if password is None else f"-p{password}")
        cmd.append(str(path))
        rc, txt = self._run(cmd, timeout=timeout)
        return self._classify(rc, txt, password, "7z")

    def _extract_unrar(self, path, out_dir, password, timeout) -> Outcome:
        cmd = [str(self.unrar), "x", "-y", "-o+", "-idq", "-p" + (password or "")]
        cmd.append(str(path))
        cmd.append(str(out_dir) + os.sep)
        rc, txt = self._run(cmd, timeout=timeout)
        res = self._classify(rc, txt, password, "unrar")
        if res.status in (CORRUPT, ERROR) and re.search(r"crc|checksum|密码|password", txt, re.I):
            res.status = NEED_PW if password is None else BAD_PW
        return res

    def _classify(self, rc: int, txt: str, password, engine: str) -> Outcome:
        low = txt
        # 部分加密的 ZIP / 头未加密但数据加密的包，即使 rc=0，输出里也可能
        # 明确写着密码错误或「Sub items Errors」。旧版只看 rc 就报成功，
        # 会把「只解出了没加密的那几个文件」当成全解并删掉原包。
        bad_in_text = (_NEED_PW_PAT.search(low)
                       or re.search(r"Sub items Errors:\s*[1-9]", low, re.I)
                       or _CORRUPT_PAT.search(low))
        if rc == 0:
            if bad_in_text:
                # ★ 必须细分：包损坏不能归成「密码不对」，否则 runner 会
                #   continue 换下一条候选，白跑整本密码本，最后报「全试完不匹配」。
                if _CORRUPT_PAT.search(low):
                    status = CORRUPT
                elif _NEED_PW_PAT.search(low):
                    status = BAD_PW if password is not None else NEED_PW
                else:
                    status = ERROR
                return Outcome(status, rc, password, engine=engine,
                               message=self._first_error(txt) or "部分条目解压失败")
            files, size = self._parse_summary(txt)
            return Outcome(OK, rc, password, files, size, engine, "Everything is Ok")
        if rc == 1:
            if bad_in_text:
                status = (BAD_PW if _NEED_PW_PAT.search(low)
                          else CORRUPT if _CORRUPT_PAT.search(low) else ERROR)
                return Outcome(status, rc, password, engine=engine,
                               message=self._first_error(txt) or "解压未完成（有错误）")
            files, size = self._parse_summary(txt)
            return Outcome(OK_WARN, rc, password, files, size, engine, "解压完成但有警告")
        if rc == 124:
            return Outcome(TIMEOUT, rc, password, engine=engine, message="超时中断")
        if _NEED_PW_PAT.search(low):
            return Outcome(
                NEED_PW if password is None else BAD_PW,
                rc, password, engine=engine, message=self._first_error(txt) or "需要密码",
            )
        if _UNSUPPORTED_PAT.search(low):
            return Outcome(UNSUPPORTED, rc, password, engine=engine,
                           message=self._first_error(txt) or "格式不支持")
        if _CORRUPT_PAT.search(low):
            return Outcome(CORRUPT, rc, password, engine=engine,
                           message=self._first_error(txt) or "数据损坏")
        return Outcome(ERROR, rc, password, engine=engine,
                       message=self._first_error(txt) or f"rc={rc}")

    @staticmethod
    def _parse_summary(txt: str) -> tuple[int, int]:
        files = size = 0
        # 不加 ^ 锚点：7z 偶尔把 Files 行打在 “Folders: 0 Files: 1” 同一行，
        # 锚点会漏匹配导致 files=0（Size 通常独占一行所以正常）。
        m = re.search(r"Files:\s*(\d+)", txt)
        if m:
            files = int(m.group(1))
        m = re.search(r"Size:\s*(\d+)", txt)
        if m:
            size = int(m.group(1))
        return files, size
