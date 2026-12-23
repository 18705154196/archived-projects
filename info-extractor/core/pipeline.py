# -*- coding: utf-8 -*-
"""core/pipeline.py —— 主流水线（T10）：阶段 A ``scan``（不落盘）+ 阶段 B ``run``（逐条记账）。
铁律：``files.state`` 唯一写入口在本文件；压缩包三次 sha256（源=落盘=回读）不等即
``tampered``（任务 failed、保留 temp）；微信 V2 无 key/key 错归 ``加密待解/``（enc_pending），
``_failed/`` 只收 E_PERM/E_LOCK/E_IO/E_CORRUPT/E_PATHLONG；单条异常不拖死整批。
"""
from __future__ import annotations
import hashlib
import html
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _fut_wait
from typing import Any, Callable, Dict, List, Optional, Sequence
from . import adb as adb_mod
from . import archiver, audiocache, chatdir, classify, common, creds as creds_mod, idcard_ocr, placer, scanner, store, typer, wechat
from vendor import delutil
__all__ = ["Pipeline", "normalize_roots", "MANIFEST_NAME"]
MANIFEST_NAME = "manifest.jsonl"

#: 批量落库：够 1000 条就提交一次；不够也最多等 5 秒（避免最后一批迟迟不写库）
BATCH_ROWS = 1000

#: 程序零件的后缀。一个压缩包里这类文件占比高，说明它整体是个软件/游戏，
#: 展开只会得到一地脱离原包的 dll/class，谁也跑不起来 —— 这种情况整包留着才有用。
_PROG_EXTS = frozenset((
    ".exe", ".dll", ".sys", ".ocx", ".cpl", ".scr", ".so", ".dylib", ".class",
    ".jar", ".properties", ".pdb", ".lib", ".a", ".o", ".obj", ".resources",
    ".manifest", ".vbs", ".mof", ".inf", ".cat", ".mui", ".msstyles", ".theme",
))

#: 这些后缀本身就是一个完整程序/扩展/安装包（jar 就是 zip、dmg 里是磁盘镜像），
#: 永不递归展开：解出来的只可能是几千上万个碎类文件。
_NO_EXPAND_EXTS = frozenset((
    ".jar", ".xpi", ".crx", ".dmg", ".msi", ".msix", ".appx", ".deb", ".rpm",
    ".apk", ".ipa", ".exe", ".dll", ".sys", ".class", ".pkg", ".snap", ".appimage",
))

#: 纯运行垃圾：QQ 日志、客户端临时碎片、App 缓存资源与崩溃转储，提取出来没有任何用途
_JUNK_EXTS = frozenset((".qqxlog", ".qqxtmp", ".tmp", ".part", ".crdownload",
                        ".0", ".pvr", ".xlog", ".dmp", ".blsp", ".jpg_hevc",
                        ".qbdltmp", ".krc", ".log", ".m3u8"))

#: 魔数认不出也不算垃圾的扩展名：音频缓存要走解密流程，微信库要走聊天流程
_UNKNOWN_KEEP_EXTS = frozenset((".uc", ".uc!", ".uc0", ".kgm", ".kgma", ".kge",
                                ".mflac", ".mgg", ".qmc0", ".qmc1", ".qmc2",
                                ".qmc3", ".qmcflac", ".qmcogg", ".qmcfile",
                                ".db", ".sqlite"))

#: App 私有目录特征：路径带 Android/data、com.* 包名目录、netease/kgmusic 等顶层 App 目录
_APP_DATA_RE = re.compile(
    r"android[\\/]data|(^|[\\/])com\.[\w.]+([\\/])|[\\/]netease[\\/]|[\\/]kgmusic[\\/]|[\\/]kgmusic",
    re.I)

#: App 私有目录里「文本魔数」的数据碎片扩展名：单独拿出来没有任何用途
_APDATA_DATA_EXTS = frozenset((".json", ".dat", ".bin", ".xml", ".js", ".plist",
                               ".cfg", ".ini", ".db", ".sqlite", ".html", ".htm"))

_JUNK_RE = re.compile(r"^[0-9a-fA-F]{32}_t$")

#: **未完成下载**的续传临时文件（v2.15）：迅雷 .xltd（含 .xltd.cfg）、µTorrent .!ut、
#: 比特彗星 .bc!、Firefox/IDM .part / .partN、Chrome .crdownload、aria2 .aria2、迅雷旧版 .td。
#: 这类文件是**下载器自己的半成品数据**：拷到别处既打不开、也无法继续续传，
#: 只有留在原下载目录里由原下载器接管才有意义 —— 所以一律不提取，只在报告里列出来。
_INCOMPLETE_RE = re.compile(
    r"\.(xltd|!ut|bc!|aria2|downloading|crdownload|td)(\.cfg)?$|\.part\d*$", re.I)


def _is_junk_name(name: str) -> bool:
    """压包内/目录里的纯垃圾：QQ 日志、客户端临时碎片。"""
    n = str(name or "")
    if os.path.splitext(n)[1].lower() in _JUNK_EXTS:
        return True
    return bool(_JUNK_RE.match(n))
BATCH_SECONDS = 5.0

#: 运行期剩余空间的安全线：低于它就地暂停（任务进度全部保留），别让盘满把整批写成 failed。
_MIN_FREE_BYTES = 1 << 30          # 1GB

#: 小于 min_size 也照收的小文件扩展名。
#: 体积门槛的作用是滤掉「相册缩略图、缓存碎片」这类成千上万的几 KB 垃圾，
#: 但**用户自己写的文本、脚本、配置**往往只有几百字节，按体积一刀切等于把人写的东西全扔了。
#: v2.9：补上源码/配置类（.py/.spec/.json/...）与流媒体清单（.m3u8/.tsv 等）。
DEFAULT_KEEP_SMALL = (
    # 文档与备忘
    ".txt", ".md", ".url", ".lnk", ".webloc", ".nfo", ".srt", ".ass", ".ssa", ".vtt",
    # 配置与源码（用户自己写的脚本常常只有 1~3KB）
    ".ini", ".cfg", ".conf", ".properties", ".json", ".yaml", ".yml", ".toml", ".xml",
    ".csv", ".tsv", ".log", ".sql", ".reg", ".bat", ".cmd", ".ps1", ".sh", ".vbs",
    ".py", ".pyw", ".js", ".ts", ".spec", ".lua", ".r", ".m", ".c", ".h", ".cpp",
    ".hpp", ".java", ".kt", ".cs", ".go", ".rs", ".html", ".htm", ".css", ".svg",
    # HLS 清单：本身只有几百字节，少了它那一堆分片就没法合成整段视频
    ".m3u8", ".m3u",
)

#: 体积门槛永不生效的扩展名：压缩包/安装包/镜像哪怕只有几 KB 也可能是配置包、引导器、
#: 补丁包；按体积丢掉等于丢一个「整体」（本次实测 239 个小压缩包被误丢）。
_SIZE_EXEMPT_EXTS = frozenset((
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".cab", ".iso",
    ".jar", ".xpi", ".crx", ".apk", ".ipa", ".msi", ".msix", ".appx", ".deb", ".rpm",
    ".dmg", ".pkg", ".exe", ".dll", ".db", ".sqlite", ".sqlite3", ".mdb",
))

#: 体积门槛永不生效的类别（值见 common.Category）
_SIZE_EXEMPT_CATS = ("压缩包", "加密压缩包", "安装包", "种子", "凭证")


#: 只有这些「文件头能一锤定音」的类型才允许改扩展名（文本/压缩包等不动）
_SAFE_RENAME_KINDS = frozenset((
    "jpeg", "png", "gif", "webp", "bmp", "tiff", "heic", "heif", "avif",
    "mp4", "mov", "m4v", "3gp", "mkv", "webm", "avi", "flv", "ts", "wmv",
    "mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "amr", "pdf",
))


class _DedupeView:
    """给 :mod:`core.placer` 用的去重候选视图。

    批量提交后，同一批里刚落的文件还没写进库；只查库会让「本来重复的两张图」都被复制。
    这里把**本批内存里的**候选和历史库里的候选并在一起给，重复合并一个不落。
    """

    def __init__(self, pipe: "Pipeline") -> None:
        self._p = pipe

    def dedupe_lookup(self, size: int, sig: str) -> List[Dict[str, Any]]:
        p = self._p
        with p._dedupe_lock:
            mem = list(p._dedupe_mem.get((int(size), str(sig)), ()))
        try:
            db = p.store.dedupe_lookup(size, sig)
        except Exception:                       # noqa: BLE001 - 查库失败不影响落盘
            db = []
        return mem + db if mem else db

    def size_known(self, size: int) -> bool:
        """这个尺寸有没有可能重复的对象（本批内存 + 库内历史）。

        placer 用它决定「要不要在复制之前先算 sig」：库里根本没有同尺寸的行，
        先算 sig 就等于白开一次文件、白读头尾 128KB —— 几十万个小文件时这是实打实的几分钟。
        """
        p = self._p
        with p._dedupe_lock:
            if int(size) in p._dedupe_sizes:
                return True
        if p._db_sizes:                     # 已整体装入内存，直接内存判，不再查库
            return int(size) in p._db_sizes
        try:
            return bool(p.store.size_known(int(size)))
        except Exception:                       # noqa: BLE001
            return True                         # 查不了就按「可能有」处理，宁可多算


def _ls(path: str) -> List[str]:
    """``os.listdir`` 的静默版（目录不存在/无权限 → 空表，卷基线不该因此炸）。"""
    try:
        return os.listdir(common.lp(path))
    except OSError:
        return []


def normalize_roots(roots: Sequence[Any]) -> List[Dict[str, Any]]:
    """用户给的根（字符串或 dict）→ ``[{"kind":"dir","root":...}]``。"""
    out: List[Dict[str, Any]] = []
    for r in roots or []:
        if isinstance(r, dict):
            kind = str(r.get("kind", "dir") or "dir")
            if kind == "adb":
                out.append({"kind": "adb", "serial": str(r.get("serial", "")), "root": str(r.get("root", "/sdcard") or "/sdcard")})
            else:
                out.append({"kind": "dir", "root": os.path.abspath(common.unlp(str(r.get("root", ""))))})
        elif str(r).strip():
            out.append({"kind": "dir", "root": os.path.abspath(common.unlp(str(r)))})
    return out
class Pipeline:
    def __init__(self, cfg: Optional[Dict[str, Any]] = None, *, db_path: Optional[str] = None) -> None:
        self.cfg: Dict[str, Any] = cfg or common.load_config()
        self.store: store.Store = store.Store(db_path, self.cfg)
        self.paths: Dict[str, str] = common.ensure_dirs(self.cfg)
        self.judge: classify.IdCardJudge = classify.IdCardJudge(self.cfg)
        # 扫描期只做关键词判定（零成本）；真正读字放到批次末尾并行做。
        # 以前每张图都串行 OCR（单张约 0.05 秒），25 万张图光扫描就要 3.5 小时。
        self.judge_kw: classify.IdCardJudge = classify.IdCardJudge(self.cfg)
        try:
            self.judge_kw.mode = "fast"
        except Exception:      # noqa: BLE001
            pass
        self.ocr_hits: int = 0
        self.archiver: archiver.Archiver = archiver.Archiver(self.cfg)
        self.key: Optional[bytes] = wechat.load_key(self.cfg)
        self.out_root: str = ""
        self.mode: str = "copy"
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._busy: Dict[int, bool] = {}
        self._processed: Dict[int, int] = {}
        self._current: int = 0
        # 多线程落盘：计数与 manifest 追加都要串行（store 自己已加锁）
        self._cnt_lock = threading.Lock()
        self._manifest_lock = threading.Lock()
        # 批量落库：1000 条一次事务，兜底 5 秒；逐条提交时上千碎文件全卡在 fsync 上
        self._buf_lock = threading.Lock()
        self._pending: List[Any] = []            # [(file_id, state, 字段字典)]
        self._pending_manifest: List[int] = []   # 待写台账的 file_id
        self._last_flush: float = time.time()
        # 本批刚落的文件（还没提交）：去重时先看这里，避免同批重复被复制两遍
        self._dedupe_mem: Dict[Any, List[Dict[str, Any]]] = {}
        self._dedupe_sizes: set = set()   # 本批出现过的 size（placer 判「要不要先算 sig」用）
        self._db_sizes: set = set()       # 库里已落盘过的尺寸（执行开始时一次性装入内存）
        self._dedupe_lock = threading.Lock()
        self._dedupe_view = _DedupeView(self)
        # 小于 min_size 也照收的「小文本」：记了链接/备忘的 txt、网址快捷方式、字幕，
        # 这些往往只有几十字节，按体积一刀切会把用户自己写的东西全丢掉。
        _sel0 = self.cfg.get("select") or {}
        raw_keep = _sel0.get("keep_small_ext") or (self.cfg.get("app") or {}).get("keep_small_ext") \
            or DEFAULT_KEEP_SMALL
        try:
            # v2.9：配置里的白名单是**在默认基础上追加**，不是整表替换。
            # 以前用户配置里那份老清单（只有 txt/url/srt…）会把代码新增的源码/配置类全挡回去，
            # 表现为「改完默认值，跑起来还是把 py/spec 丢掉」。
            conf = {str(e).lower() if str(e).startswith(".") else "." + str(e).lower() for e in raw_keep}
            self.keep_small_ext = conf | {e.lower() for e in DEFAULT_KEEP_SMALL}
        except TypeError:
            self.keep_small_ext = {e.lower() for e in DEFAULT_KEEP_SMALL}
        chat_cfg = self.cfg.get("chat") or {}
        self.chat_enabled = bool(chat_cfg.get("enabled", True))
        self.split_thumb = bool(chat_cfg.get("split_thumb", True))
        # 压缩包内层是否展开。**此前这个开关只写在 config.yaml 里、代码里从没读过**，
        # 于是"只收原件不解压"怎么写都在解压（实测把 dmg/jar 里的 class 全倒了出来）。
        # 默认值与 config.yaml 必须一致：以前这里写 True、config 写 false，同一份代码
        # 两处默认相反，QA 套件（合成配置，不带 archive 段）按"不展开"写期望就必挂。
        # 用户的既定口径是「压缩包整包保留、不拆散」，所以默认 False，需要时再显式打开。
        arch_cfg = self.cfg.get("archive") or {}
        self.arch_extract = bool(arch_cfg.get("extract", False))
        # 选择性归档：这些类别**只登记不复制**，否则 100GB 微信目录“全量搬一份”
        # 等于没腾出空间（搬完删源，净增益接近 0）。
        sel = self.cfg.get("select") or {}
        self.skip_cats = {str(x) for x in (sel.get("skip_categories") or [])}
        try:
            self.min_size = int(sel.get("min_size_kb") or 0) * 1024
        except (TypeError, ValueError):
            self.min_size = 0
        # 扫描期「按扩展名定类型」的快速模式（默认开）：不打开文件、不读文件头。
        # .dat/.ts/.txt 等仍需读内容的扩展名在 typer.FAST_SLOW_EXTS 里单独走慢路径。
        self.fast_sniff = bool((self.cfg.get("app") or {}).get("fast_sniff", True))
        # 进度：scan_seen/scan_total_est 供界面算百分比（total 只有执行期才精确）
        self.scan_seen: Dict[int, int] = {}
        self.scan_total: Dict[int, int] = {}
        self.scan_phase: Dict[int, str] = {}
        self.scan_total_est: Dict[int, bool] = {}   # 分母是历史估算（True）还是本轮清点（False）
        self.exec_total: Dict[int, int] = {}
    def close(self) -> None: self.store.close()

    def __enter__(self) -> "Pipeline": return self

    def __exit__(self, *exc: Any) -> None: self.close()
    def _work_root(self) -> str:
        wd = str((self.cfg.get("app") or {}).get("work_dir", "work"))
        return wd if os.path.isabs(wd) else os.path.join(common.project_root(), wd)
    def _temp(self, task_id: int, *parts: str) -> str:
        p = os.path.join(self._work_root(), "temp", str(int(task_id)), *parts)
        os.makedirs(common.lp(p), exist_ok=True)
        return p
    def _scan_out_base(self) -> Dict[str, Any]:
        """扫 ``out/<类别>/<NNN>/`` → ``{类别: (最大卷号, 该卷已用数)}`` —— base 的唯一产出口。

        只认三位数字目录；``used`` 只数该目录内**常规文件**（不递归、不数子目录）。
        整数基线丢掉了「最后一卷装了多少」，拿它复用会把满卷当空卷灌；``_failed/`` 无卷概念，跳过。
        """
        res: Dict[str, Any] = {}
        root = common.unlp(self.out_root)
        for cat in _ls(root):
            if cat == common.Category.FAILED.value:
                continue
            vols = sorted((v for v in _ls(os.path.join(root, cat))
                           if v.isdigit() and int(v) >= 1), key=lambda s: int(s))
            if vols:
                last = os.path.join(root, cat, vols[-1])
                res[cat] = (int(vols[-1]), sum(1 for f in _ls(last) if os.path.isfile(os.path.join(last, f))))
        return res
    def _init_volumes(self) -> Dict[str, Any]:
        """**每轮 scan 开头必调**：唯一 base 产出口 → ``store.init_volumes``（唯一重置点，allocate 前置）。"""
        base = self._scan_out_base()
        self.store.init_volumes(base, self.cfg.get("limits") or {})
        return base
    def _take_volume(self, cat: common.Category, row: Optional[Dict[str, Any]] = None) -> str:
        """**全工程唯一取号入口**：一律按磁盘基线现场取号，**绝不复用** ``row["volume"]``。

        ``row["volume"]`` 是 scan 期 ``allocate_volumes`` 的**预览值**。预览链与执行期现场链
        若混用，两条计数互不知情，同一个卷目录会被灌两遍（实测：5 个散装图片复用 001，
        压缩包内 5 张图现场取号又从 001 起，落成 ``001=7 > limit=5``）。因此执行期只认
        ``store.next_volume`` 一条链；``row`` 参数保留仅为调用点签名稳定，不参与取号。
        """
        return str(self.store.next_volume(self._current, cat.value))
    def _settle_volume(self, cat: common.Category, pr: Any) -> None:
        """只有落盘失败才回退名额；``placed``/``dup_merged`` 都保留已消耗的号。"""
        if pr.state == "failed":
            self.store.release_volume(cat.value)
    # -------------------------------------------------- 空间闸门（v2.9）
    def _free_bytes(self) -> int:
        """输出根所在卷的剩余字节；探测失败返回 -1（当作「不知道」，不拦任务）。"""
        try:
            return int(shutil.disk_usage(common.lp(self.out_root)).free)
        except OSError:
            return -1

    def _ensure_free_space(self, task_id: int, rows: Sequence[Dict[str, Any]]) -> None:
        """执行前预估写入量，空间不够直接拒绝（而不是写到一半失败）。"""
        if self.mode == "link":
            return                          # 硬链不占额外空间
        need = 0
        for r in rows:
            try:
                need += int(r.get("size") or 0)
            except (TypeError, ValueError):
                continue
        if need <= 0:
            return
        margin = 1.10
        try:
            margin = float((self.cfg.get("app") or {}).get("space_margin", 1.10) or 1.10)
        except (TypeError, ValueError):
            margin = 1.10
        need = int(need * max(1.0, margin))
        free = self._free_bytes()
        if free < 0:
            return
        if free < need:
            msg = (f"输出盘剩余空间不足：需要约 {need / (1 << 30):.1f}GB，"
                   f"可用 {free / (1 << 30):.1f}GB（{self.out_root}）")
            common.logx("ERROR", msg, task_id=task_id, need_gb=round(need / (1 << 30), 2),
                        free_gb=round(free / (1 << 30), 2))
            self.store.update_task(task_id, state="paused")
            raise ValueError(msg + "；腾出空间后点「继续」即可，已扫的清单不会丢")

    def cancel(self) -> None: self._cancel.set()
    def pause(self) -> None: self._pause.set()
    def resume(self) -> None:
        """清除暂停/取消标记（Web UI 的「继续」与重复点「执行」都走这里）。

        **这是修掉的一个真实缺陷**：原版只有 ``pause()`` 没有 ``resume()``，
        ``webui._run`` 却调用 ``p.resume()``，于是网页上点「执行」必然
        ``AttributeError`` → 500；点过「暂停」之后也再没有恢复路径。
        """
        self._pause.clear()
        self._cancel.clear()
        common.logx("INFO", "流水线已恢复（清除暂停/取消标记）")
    def create_task(self, mode: str, roots: Sequence[Any], out_root: str, config_json: Optional[str] = None) -> int:
        self.out_root = os.path.abspath(common.unlp(out_root)) if out_root else self.paths["out"]
        os.makedirs(common.lp(self.out_root), exist_ok=True)
        return self.store.create_task(str(mode), normalize_roots(roots), self.out_root, config_json)
    # -------------------------------------------------- 阶段 A
    def scan(self, task_id: int, *, progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
             incremental: bool = True) -> Dict[str, Any]:
        """阶段 A：枚举源目录并登记到库。

        ``incremental=True``（默认）：复用同一任务时，大小与修改时间都没变的文件
        直接沿用原行——不嗅探、不重写库，重新扫一遍几万个文件只要几十秒。
        规则指纹变了会自动作废缓存（否则会沿用旧的错误归类）。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        self.out_root = os.path.abspath(common.unlp(str(task.get("out_root") or self.paths["out"])))
        roots = json.loads(str(task.get("roots") or "[]"))
        self.store.update_task(task_id, state="scanning", started_at=common.now_ts(), pid=os.getpid())
        sc = scanner.Scanner(self.cfg, audit_cb=lambda a, t, r, d: self.store.audit(task_id, a, t, r, d), task_id=task_id)
        keep: List[int] = []
        degraded: List[str] = []
        buf: List[Dict[str, Any]] = []
        seen = 0
        # 分母：先把目录清点一遍（只枚举不读文件，38 万个约 2~3 分钟），
        # 换来扫描阶段的真实百分比；清点不出来就退回「同根目录上一次任务的数字」。
        self.scan_phase[task_id] = "count"
        self.scan_seen[task_id] = 0
        self.scan_total[task_id] = 0
        dir_roots = [str(r.get("root", "")) for r in roots
                     if str(r.get("kind", "dir")) != "adb"]
        hist = self._estimate_total(task_id, roots)     # 同根目录上一次跑完的扫描数
        if hist > 0:
            # 同目录重跑（最常见的场景）直接用历史数当分母，省掉一遍全盘清点
            self.scan_total[task_id] = hist
            self.scan_total_est[task_id] = True
            self.scan_phase[task_id] = "scan"
        elif dir_roots and bool((self.cfg.get("app") or {}).get("prescan_count", True)):
            try:
                est = scanner.Scanner(self.cfg).count(
                    dir_roots, progress_cb=lambda n: self.scan_seen.__setitem__(task_id, int(n)))
                self.scan_total[task_id] = int(est.get("files") or 0)
                self.scan_total_est[task_id] = False
            except Exception as exc:  # noqa: BLE001 - 清点失败只是没有百分比
                common.logx("WARN", "预清点失败，改用历史估算", err=str(exc)[:80])
        self.scan_phase[task_id] = "scan"
        self.scan_seen[task_id] = 0
        # ---- 增量续扫：复用同一个任务时，大小+修改时间都没变的文件直接跳过嗅探与重写
        cache: Dict[str, Any] = {}
        ocr_items: List[Dict[str, Any]] = []
        self.ocr_hits = 0
        cur_fp = self.rules_fp()
        try:
            prev = json.loads(str((self.store.get_task(task_id) or {}).get("counters") or "{}"))
        except ValueError:
            prev = {}
        if incremental and self.rules_ok(prev.get("_rules")):
            cache = self.store.load_scan_cache(task_id)
        self.scan_cache_hits = 0
        last_ckpt = time.time()
        # v2.9 扫描并行：嗅探（读文件头/嗅内容）是纯 CPU+小 IO，串行时几十万文件全排一队。
        # 现在按 256 个一批丢进线程池，主线程只负责判缓存、攒批写库、报进度与落断点。
        # 实测（SSD 源 + 8 核）按扩展名快判场景约 1.6~2 倍，机械盘收益小一些（受随机读限制）。
        try:
            scan_workers = int((self.cfg.get("app") or {}).get("scan_workers", 4) or 4)
        except (TypeError, ValueError):
            scan_workers = 4
        scan_workers = max(1, min(scan_workers, 16))

        def _consume(pairs: Sequence[Any]) -> None:
            nonlocal buf, ocr_items, seen, last_ckpt
            for item, row in pairs:
                buf.append(row)
                # 只有「判定为图片、且内容确实是图片」的才值得读字（.dat 密文读了也白读）
                if row.get("category") == common.Category.IMAGE.value \
                        and typer.family_of(str(row.get("typer_kind") or "")) == "image":
                    ocr_items.append({"row": row, "path": item.path})
                if len(buf) >= BATCH_ROWS:
                    self._ocr_patch(ocr_items)
                    ocr_items = []
                    keep.extend(self.store.upsert_files_bulk(buf))
                    buf = []
                seen += 1
                self.scan_seen[task_id] = seen
                if progress_cb and seen % 200 == 0:
                    progress_cb({"phase": "scan", "files": seen})
                if time.time() - last_ckpt >= 30:
                    self._checkpoint(task_id, seen)   # 每 30 秒落一次进度，进程被杀也有痕迹
                    last_ckpt = time.time()

        with ThreadPoolExecutor(max_workers=scan_workers, thread_name_prefix="scan") as pool:
            for root in roots:
                if str(root.get("kind")) == "adb":
                    keep.extend(self._scan_adb(task_id, root, degraded))
                    continue
                chunk: List[Any] = []
                for item in sc.scan(str(root.get("root", ""))):
                    hit = cache.get(os.path.normcase(item.path))
                    if (hit is not None and hit[1] == int(item.size)
                            and abs(float(hit[2]) - float(item.mtime)) <= 1.0):
                        keep.append(hit[0])          # 没变过：沿用原行与状态，不嗅探、不写库
                        self.scan_cache_hits += 1
                        seen += 1
                        self.scan_seen[task_id] = seen
                        if progress_cb and seen % 200 == 0:
                            progress_cb({"phase": "scan", "files": seen})
                        if time.time() - last_ckpt >= 30:
                            self._checkpoint(task_id, seen)
                            last_ckpt = time.time()
                        continue
                    chunk.append(item)
                    if len(chunk) >= 256:
                        _consume(list(zip(chunk, pool.map(
                            lambda it: self._scan_fields(task_id, it), chunk))))
                        chunk = []
                if chunk:
                    _consume(list(zip(chunk, pool.map(
                        lambda it: self._scan_fields(task_id, it), chunk))))
        if buf:
            self._ocr_patch(ocr_items)
            keep.extend(self.store.upsert_files_bulk(buf))
        self.store.prune_pending(task_id, keep)
        # 顺序固定：init（按磁盘重算基线）→ allocate（真消耗号）；执行期 next 接续其后
        self._init_volumes()
        self.store.allocate_volumes(task_id, self.cfg.get("limits") or {})
        eq = self.store.verify_equations(task_id)
        counters = {"scanned": eq["total"], "by_category": eq["by_category"],
                    "by_state": eq["by_state"], "degraded": degraded,
                    "_rules": cur_fp, "incremental": bool(cache),
                    "unchanged": int(self.scan_cache_hits),
                    "scan_seen": seen}
        self.store.set_counters(task_id, counters)
        self.store.update_task(task_id, state="pending")
        common.logx("INFO", "阶段A扫描完成", task_id=task_id, files=eq["total"],
                    closed=eq["closed"], unchanged=self.scan_cache_hits)
        return counters

    def _checkpoint(self, task_id: int, seen: int) -> None:
        """扫描进度落库（每 30 秒一次）：进程被杀/断电后仍能看到「扫到哪了」。"""
        try:
            cur = self.store.get_task(task_id) or {}
            try:
                cnt = json.loads(str(cur.get("counters") or "{}"))
            except ValueError:
                cnt = {}
            cnt["scan_seen"] = int(seen)
            cnt["_rules"] = self.rules_fp()
            self.store.set_counters(task_id, cnt)
        except Exception:      # noqa: BLE001 - 进度落库失败不影响扫描
            pass

    def rules_fp(self) -> str:
        """归类规则的指纹（类别表 + 选择/证件/聊天相关配置）。

        规则一改（比如把 .url 归到种子），旧任务的分类就过期了：指纹不一致时
        增量缓存必须整体作废，否则会一直沿用旧的错误归类。
        """
        if getattr(self, "_fp_memo", ""):
            return self._fp_memo
        h = hashlib.sha1()
        try:
            cats = common.load_categories()
            h.update(json.dumps(cats, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        except Exception:                      # noqa: BLE001
            pass
        for key in ("select", "chat", "archive", "video"):
            h.update(json.dumps(self.cfg.get(key) or {}, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        # 证件这一段只取「判定口径」：mode 与关键词。
        # ocr_max_side / ocr_white_gate / ocr_lang 只是**读字的执行参数**，调它们不该让几十万
        # 文件的历史分类全部作废（以前就是这样：改一下缩放边，整盘要重扫 45 分钟）。
        idc = self.cfg.get("idcard") or {}
        h.update(json.dumps({"mode": idc.get("mode"), "keywords": idc.get("keywords")},
                            ensure_ascii=False, sort_keys=True).encode("utf-8"))
        self._fp_memo = h.hexdigest()[:16]
        return self._fp_memo

    def _rules_fp_legacy(self) -> str:
        """旧算法指纹（``idcard`` 整段参与）：只用于**认出**老任务，避免升级后白扫一遍。

        差别仅在证件段的 ``ocr_max_side`` / ``ocr_white_gate`` / ``ocr_lang`` 这些
        执行参数；判定口径（mode、keywords）两套算法都含，所以兼容识别不会放过真正的规则改动。
        """
        h = hashlib.sha1()
        try:
            cats = common.load_categories()
            h.update(json.dumps(cats, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        except Exception:                      # noqa: BLE001
            pass
        for key in ("select", "idcard", "chat", "archive", "video"):
            h.update(json.dumps(self.cfg.get(key) or {}, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        return h.hexdigest()[:16]

    def rules_ok(self, prev_fp: str) -> bool:
        """旧任务的指纹是否仍然适用（新旧两套算法任一命中即算适用）。"""
        fp = str(prev_fp or "")
        if not fp:
            return False
        return fp == self.rules_fp() or fp == self._rules_fp_legacy()

    def _estimate_total(self, task_id: int, roots: Sequence[Any]) -> int:
        """同根目录上一次跑完（或跑到扫描结束）的任务，其扫描数当分母。

        只是个「≈百分比」的参照，取不到就返回 0（界面就只显示已扫数量，不显示百分比）。
        挪过文件、加删过目录都会让分母偏，所以界面对它一律标「≈」。
        """
        try:
            want = sorted(str(r.get("root", "")).lower() for r in normalize_roots(roots)
                          if str(r.get("kind", "dir")) == "dir")
            if not want:
                return 0
            rows = self.store.conn.execute(
                "SELECT roots, counters FROM tasks WHERE id<? ORDER BY id DESC LIMIT 30",
                (int(task_id),)).fetchall()
            for r in rows:
                try:
                    prev = json.loads(str(r[0] or "[]"))
                except ValueError:
                    continue
                got = sorted(str(x.get("root", "")).lower() for x in prev
                             if str(x.get("kind", "dir")) == "dir")
                if got == want:
                    cnt = json.loads(str(r[1] or "{}"))
                    return int(cnt.get("scanned") or 0)
            return 0
        except Exception:  # noqa: BLE001 - 估算失败绝不影响扫描
            return 0

    def _scan_fields(self, task_id: int, item: scanner.RawItem,
                     judge: Optional[Any] = None) -> Dict[str, Any]:
        """算一条扫描结果要写库的字段（不落库，由 scan 攒批一次提交）。

        ``judge`` 默认 ``self.judge_kw``：扫描期只做关键词判定，读字（OCR）由
        :meth:`_ocr_patch` 在批次末尾多线程补，避免每张图串行 0.05 秒把扫描拖成几小时。
        """
        judge = judge or getattr(self, "judge_kw", None) or self.judge
        res = typer.sniff(item.path, fast=self.fast_sniff, size=item.size)
        tag = chatdir.detect(item.path) if self.chat_enabled else None
        fam = typer.family_of(res.kind)
        cat: Optional[common.Category]
        if tag is not None and tag.area in ("db", "export"):
            # 消息库原件 / 导出的聊天记录：一律进「聊天记录」，不和普通文档混
            cat = common.Category.CHAT
        elif (tag is not None and self.split_thumb
              and tag.area in ("thumb", "emoji", "avatar")
              and (fam == "image" or fam == "wechat" or res.kind == "unknown")):
            # 缩略图/表情/头像：单列，避免几万张小图把重要照片淹没
            cat = common.Category.CHAT_THUMB
        else:
            cat = (common.Category.CRED
                   if bool((self.cfg.get("creds") or {}).get("enabled", False))
                   and creds_mod.is_login_data(item.path)
                   else classify.decide_from_sniff(res, item.path, cfg=self.cfg, judge=judge,
                                                   magnet_check=True))
        if cat is None:                       # wechat_dat：先看是不是压根不用钥匙的 V0
            if self.key is not None:
                dr = wechat.decrypt_file(item.path, self.key, cfg=self.cfg)
                cat = (classify.decide(dr.kind, path=item.path, name=item.name, cfg=self.cfg, judge=judge) if dr.ok else common.Category.ENC_PENDING)
            else:
                probe = wechat.probe_dat(item.path)
                if probe and probe[0] == "v0_xor" and probe[1]:
                    # V0 单字节 XOR：不需要 key 就能还原，扫描期直接定性为图片/视频
                    cat = (classify.decide(probe[1], path=item.path, name=item.name,
                                           cfg=self.cfg, judge=judge)
                           or common.Category.IMAGE)
                else:
                    cat = common.Category.ENC_PENDING
        return {"task_id": task_id, "src_kind": item.src_kind, "src_root": item.root, "src_path": item.path,
                "rel_path": item.rel_path, "size": item.size, "mtime": item.mtime, "magic": res.magic,
                "typer_kind": res.kind, "category": cat.value if cat else "",
                "ext_mismatch": int(res.ext_mismatch), "state": "pending",
                "chat_platform": (tag.platform if tag else ""),
                "chat_account": (tag.account if tag else ""),
                "chat_area": (tag.area if tag else "")}

    def _ocr_patch(self, items: List[Dict[str, Any]]) -> int:
        """批次末尾并行给候选图片读字定「证件」，返回命中数。

        ``items`` 每项 ``{"row": {...}, "path": "..."}``；命中就把 row 的 category 改成「证件」。
        只在 ``idcard.mode == ocr`` 时跑；图片太小/比例太怪的直接不读（证件照分辨率都够高），
        这样几十万张聊天小图不会把扫描时间全吃掉。
        """
        if not items:
            return 0
        idc = self.cfg.get("idcard") or {}
        if str(idc.get("mode") or "fast").lower() != "ocr":
            return 0
        try:
            if not idcard_ocr.available():
                if not getattr(self, "_ocr_off_warned", False):
                    common.logx("WARN", "内置 OCR 不可用，证件判定退回关键词")
                    self._ocr_off_warned = True
                return 0
        except Exception:      # noqa: BLE001
            return 0
        lang = str(idc.get("ocr_lang") or "zh-Hans")
        max_side = int(idc.get("ocr_max_side") or 1600)
        try:
            white_gate = float(idc.get("ocr_white_gate", 0.12))
        except (TypeError, ValueError):
            white_gate = 0.12
        want = common.Category.IDCARD.value

        def _one(it: Dict[str, Any]) -> bool:
            path = it["path"]
            if not idcard_ocr.looks_like_doc(path):
                return False
            # 白纸黑字的证件/证书白面占比不会小；风景、聚餐、自拍这类几乎没纯白，
            # 用 1ms 的缩略图直方图先把它们挡在 OCR 之外（阈值设 0 即关闭这道闸）。
            if white_gate > 0 and idcard_ocr.paper_ratio(path) < white_gate:
                return False
            try:
                text = idcard_ocr.ocr_text(path, lang=lang, max_side=max_side)
            except Exception:      # noqa: BLE001 - 单张读失败不影响整批
                return False
            try:
                ok, _ev = idcard_ocr.judge_text(text)
            except Exception:      # noqa: BLE001
                return False
            return bool(ok)

        hits = 0
        workers = max(2, min(12, (os.cpu_count() or 4)))
        try:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for it, ok in zip(items, ex.map(_one, items, chunksize=16)):
                    if ok:
                        it["row"]["category"] = want
                        hits += 1
        except Exception as exc:   # noqa: BLE001 - 并行 OCR 崩了就当没读到
            common.logx("WARN", "并行 OCR 出错，本批退回关键词判定", err=str(exc)[:80])
            return hits
        self.ocr_hits += hits
        return hits

    def run(self, task_id: int, *, mode: str = "copy",
            progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
            workers: Optional[int] = None) -> Dict[str, Any]:
        """阶段 B：逐条落盘。

        ``workers`` > 1 时，**普通文件**（非 ADB、非微信 .dat、非压缩包）走线程池并行
        复制/哈希——旧手机里几十万张聊天小图逐个串行会跑到天荒地老。压缩包要保
        「源=落盘=回读」三次 sha256、.dat 要走临时区，两者仍串行，保证不可变校验干净。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        self.out_root = os.path.abspath(common.unlp(str(task.get("out_root") or self.paths["out"])))
        # 去重候选只在本次输出根内找：换目录重跑时不能把旧目录的文件当"已提取"。
        self.store.dedupe_root = self.out_root
        # 尺寸表一次装进内存：执行期每个文件都要判「有没有可能重复」，逐条查库就是几十万次 SQL
        try:
            self._db_sizes = self.store.distinct_sizes()
        except Exception:                       # noqa: BLE001 - 装不进来就退回逐条查库
            self._db_sizes = set()
        self.mode = mode if mode in ("copy", "link", "move") else "copy"
        if workers is None:
            try:
                workers = int((self.cfg.get("app") or {}).get("workers", 2) or 2)
            except (TypeError, ValueError):
                workers = 2
        workers = max(1, min(int(workers), 16))
        self._busy[task_id] = True
        self._processed[task_id] = 0
        self._current = int(task_id)
        # 执行期**一律按磁盘重算基线**再逐条取号：scan 预分配的 `files.volume` 只作预览，
        # 落盘时不复用（类别可能在执行期变更、进程也可能重启，复用陈旧号会灌满卷）。
        self._init_volumes()
        self.store.update_task(task_id, state="executing", started_at=common.now_ts(), pid=os.getpid())
        rows = [r for r in self.store.iter_files(task_id, states=["pending"], order_by="id") if not int(r.get("from_archive") or 0)]   # 内层行只在展开父包时处理
        total = len(rows)
        self.exec_total[task_id] = total
        # v2.9：开跑前算一次「要写多少」。以前完全没有这道闸，盘满时写到一半整批 failed，
        # 事后还得逐条分辨哪些是脏的。这里宁可提前拒绝，也不让任务半途而废。
        self._ensure_free_space(task_id, rows)
        failed_task = False
        common.logx("INFO", "阶段B开始", task_id=task_id, pending=total, mode=self.mode,
                    workers=workers)
        if workers > 1 and total > 20:
            plain = [r for r in rows if self._is_parallel_row(r)]
            others = [r for r in rows if not self._is_parallel_row(r)]
        else:
            plain, others = [], rows
        if plain:
            # 碎文件（相册缩略图、语音、表情）基本是「打开-读-关」的等待型 I/O，
            # 平均不到 4MB 时线程翻倍，吞吐明显上去；大视频则不翻（顺序读已贴着盘的上限）。
            try:
                avg = sum(int(r.get("size") or 0) for r in plain) / max(1, len(plain))
            except (TypeError, ValueError):
                avg = 0.0
            if 0 < avg < 4 * 1024 * 1024:
                workers = min(16, workers * 2)
                common.logx("INFO", "碎文件多，线程加倍", task_id=task_id, avg_kb=int(avg // 1024),
                            workers=workers)
            common.logx("INFO", "并行落盘区", task_id=task_id, files=len(plain), workers=workers,
                        serial=len(others))
            failed_task = self._run_pool(task_id, plain, total, workers, progress_cb)
        if not failed_task:
            for row in others:
                if self._pause.is_set() or self._cancel.is_set():
                    break
                try:
                    if self._process_one(row):
                        failed_task = True
                        break                      # tampered：立即停，保留 temp
                except Exception as exc:  # noqa: BLE001 - 单条崩了不拖死整批
                    fid = int(row["id"])
                    self._mark(fid, "failed", errcode=common.E_IO, reason=f"未预期异常:{exc.__class__.__name__}")
                    self._manifest(fid)
                    common.logx("ERROR", "单条处理异常", file_id=fid, err=f"{exc.__class__.__name__}: {str(exc)[:80]}")
                self._bump_processed(task_id, progress_cb, total)
        self.flush_marks()                       # 收尾必须把最后一批（不足 1000 / 不足 5 秒）写进库
        eq = self.store.verify_equations(task_id)
        if self._cancel.is_set():
            self.store.update_task(task_id, state="cancelled", finished_at=common.now_ts())
        elif self._pause.is_set():
            self.store.update_task(task_id, state="paused")
        else:
            self.store.update_task(task_id, state="failed" if failed_task else "done", finished_at=common.now_ts())
            # 收尾：把 .ts 收拾干净（合并 HLS 分片、解密 AES-128 分片、给伪图片改名）
            if bool((self.cfg.get("video") or {}).get("tsfix_auto", True)) and not failed_task:
                try:
                    from . import tsfix
                    common.logx("INFO", "开始整理 .ts 分片", task_id=task_id)
                    tsfix.run(task_id, db=self.store.db_path, apply=True,
                              log=lambda m: common.logx("INFO", "tsfix: %s" % m, task_id=task_id))
                except Exception as exc:                     # noqa: BLE001 - 整理失败不影响已归档结果
                    common.logx("WARN", "整理 .ts 分片出错", task_id=task_id,
                                err="%s: %s" % (exc.__class__.__name__, str(exc)[:120]))
        by = eq["by_state"]
        # skipped = 用户主动排除（缩略图/加密/过小），属于“已处理”，不该拦住格式化
        can = bool(eq["closed"] and eq["unhandled"] == 0 and not by.get("pending") and not by.get("failed") and not by.get("enc_pending"))
        common.logx("INFO", "等式闭合结论", task_id=task_id, closed=eq["closed"], unhandled=eq["unhandled"], can_format=can)
        processed = int(self._processed.get(task_id, 0))
        counters = {"scanned": eq["total"], "processed": processed, "by_state": eq["by_state"],
                    "by_category": eq["by_category"], "closed": eq["closed"],
                    "unhandled": eq["unhandled"], "unhandled_by_code": eq["unhandled_by_code"],
                    "cancelled": self._cancel.is_set(), "paused": self._pause.is_set(),
                    "workers": workers}
        self.store.set_counters(task_id, counters)
        self._busy[task_id] = False
        common.logx("INFO", "阶段B结束", task_id=task_id, processed=processed, closed=eq["closed"], unhandled=eq["unhandled"])
        return counters

    # -------------------------------------------------- 人工纠错（v2.9）
    def move_category(self, file_id: int, new_cat: str) -> Dict[str, Any]:
        """把**已落盘**的一个文件改到另一个类别目录（真移动，库同步）。

        报告页「改类别」用。只处理 ``placed``/``dup_merged`` 且有 ``dst_path`` 的行；
        跨卷用 copy+校验+删除，同卷用 ``os.replace``（快且原子）。
        """
        row = self.store.get_file(int(file_id))
        if not row:
            raise ValueError(f"文件不存在: {file_id}")
        cat = common.CATEGORY_BY_NAME.get(str(new_cat) or "")
        if cat is None:
            raise ValueError(f"未知类别: {new_cat}")
        if str(row.get("state")) not in ("placed", "dup_merged"):
            raise ValueError("只有已落盘的普通文件可以改类别（压缩包/内层文件请用清单处理）")
        dst = str(row.get("dst_path") or "")
        if not dst:
            raise ValueError("这一行没有落盘路径")
        if str(row.get("category") or "") == cat.value:
            return {"changed": False, "reason": "类别没变", "category": cat.value}
        # 不改卷号计数：人工挪动的文件统一进「<类别>\手工纠错\」，
        # 免得和自动分卷共用同一条取号链，把卷号挤出上限。
        vol = cat.value + "/手工纠错"
        name = os.path.basename(dst)
        target_dir = os.path.join(self.out_root, cat.value, "手工纠错")
        os.makedirs(common.lp(target_dir), exist_ok=True)
        target = os.path.join(target_dir, common.unique_name(target_dir, name))
        try:
            if os.path.splitdrive(os.path.abspath(common.unlp(dst)))[0].lower() == \
                    os.path.splitdrive(os.path.abspath(common.unlp(target)))[0].lower():
                os.replace(common.lp(dst), common.lp(target))
            else:
                shutil.copy2(common.lp(dst), common.lp(target))
                if os.path.getsize(common.lp(target)) != os.path.getsize(common.lp(dst)):
                    raise OSError("跨卷复制后大小不一致，已保留原文件")
                delutil.rm_file(dst)
        except OSError as exc:
            raise ValueError(f"移动失败（原文件未删）：{exc}") from exc
        self.store.set_file_action(int(file_id), category=cat.value, volume=str(vol),
                                   dst_path=target, reason="人工改类别")
        self.store.audit(int(row["task_id"]), "manual_category", str(row.get("src_path") or ""),
                         "ok", f"{row.get('category')} -> {cat.value}")
        return {"changed": True, "category": cat.value, "dst_path": target}

    def mark_pack(self, file_id: int, *, keep: Optional[bool] = None,
                  expand: Optional[bool] = None) -> Dict[str, Any]:
        """压缩包人工判定：整包保留 / 下次强制拆开。

        只写标记，不动磁盘。之后再点「执行」时，未处理的行按标记走；
        已经落盘的行要重新判定，得先把它复位成 pending（界面会提示）。
        """
        row = self.store.get_file(int(file_id))
        if not row:
            raise ValueError(f"文件不存在: {file_id}")
        kw: Dict[str, Any] = {}
        if keep is True:
            kw = {"keep_pack": 1, "force_expand": 0, "reason": "人工判定：整包保留"}
        elif expand is True:
            kw = {"keep_pack": 0, "force_expand": 1, "reason": "人工判定：强制拆开"}
        else:
            kw = {"keep_pack": 0, "force_expand": 0, "reason": "清除人工判定"}
        if str(row.get("state")) in ("placed", "dup_merged"):
            kw["state"] = "pending"          # 复位才会被下一次「执行」重新处理
            kw["dst_path"] = ""
            kw["volume"] = ""
        self.store.set_file_action(int(file_id), **kw)
        self.store.audit(int(row["task_id"]), "manual_pack", str(row.get("src_path") or ""),
                         "ok", kw.get("reason", ""))
        return {"ok": True, "state": kw.get("state", row.get("state")), **kw}

    # -------------------------------------------------- 并发外壳
    def _mark(self, file_id: int, state: str, **kw: Any) -> None:
        """状态写入的批量化入口：攒够 1000 条或满 5 秒才真正提交一次事务。

        旧做法是每个文件一次 ``with conn``（一次 fsync），几万张小图时数据库占了
        整个墙钟时间的一半以上；这里改成批量提交，台账（manifest）也一起延后写。
        """
        need = False
        with self._buf_lock:
            self._pending.append((int(file_id), str(state), kw))
            if (len(self._pending) >= BATCH_ROWS
                    or (time.time() - self._last_flush) >= BATCH_SECONDS):
                need = True
        if need:
            self.flush_marks()

    def flush_marks(self) -> None:
        """把缓冲里的状态与台账一起落库（幂等，可重复调用）。"""
        with self._buf_lock:
            items = self._pending
            self._pending = []
            mans = self._pending_manifest
            self._pending_manifest = []
            self._last_flush = time.time()
        if items:
            try:
                self.store.mark_state_bulk(items)
            except Exception as exc:                     # noqa: BLE001 - 写库失败退回缓冲，下一批重试
                with self._buf_lock:
                    self._pending = items + self._pending
                    self._pending_manifest = mans + self._pending_manifest
                common.logx("WARN", "批量写状态失败，已退回缓冲", err=f"{exc.__class__.__name__}: {str(exc)[:80]}")
                return
        if mans:
            self._write_manifest_bulk(mans)

    def _write_manifest_bulk(self, fids: List[int]) -> None:
        """台账批量追加：一条 SQL 取一批行，一次 open 写完。

        ``manifest.jsonl`` 是「可读、可 diff」的旁路台账，内容与库内一致；批量写只改
        写入方式，不改格式与顺序（顺序即入库顺序，id 升序）。
        """
        if not fids:
            return
        try:
            rows = self.store.get_files_bulk(sorted(int(x) for x in fids))
        except Exception:                                  # noqa: BLE001
            rows = []
            for fid in fids:
                self._write_manifest(fid)
            return
        if not rows:
            return
        lines: List[str] = []
        for f in rows:
            rec = {k: f.get(k) for k in ("task_id", "src_kind", "src_root", "src_path", "rel_path",
                                        "category", "volume", "dst_path", "size", "sha256",
                                        "archive_sha256", "inner_path", "depth", "state", "reason",
                                        "errcode")}
            rec["from_archive"] = bool(f.get("from_archive"))
            rec["archive_sha256"] = f.get("archive_sha256") or None
            rec["inner_path"] = f.get("inner_path") or None
            rec["ext_mismatch"] = bool(f.get("ext_mismatch"))
            rec["chat_platform"] = f.get("chat_platform") or ""
            rec["chat_account"] = f.get("chat_account") or ""
            rec["chat_area"] = f.get("chat_area") or ""
            rec["ts"] = common.now_iso()
            lines.append(json.dumps(rec, ensure_ascii=False))
        blob = "\n".join(lines) + "\n"
        with self._manifest_lock:
            try:
                with open(common.lp(os.path.join(self.out_root, MANIFEST_NAME)), "a",
                          encoding="utf-8") as fh:
                    fh.write(blob)
            except OSError:
                pass

    def _dedupe_note(self, size: int, sig: str, dst: str, sha: str) -> None:
        """记一条「本批刚落的候选」，供同批后续文件去重用（避免同批重复各复制一份）。"""
        if not dst or not sig:
            return
        key = (int(size), str(sig))
        with self._dedupe_lock:
            if len(self._dedupe_mem) > 200000:      # 兜底：极端量级下别把内存吃满
                self._dedupe_mem.clear()
                self._dedupe_sizes.clear()
            self._dedupe_sizes.add(int(size))
            self._dedupe_mem.setdefault(key, []).append(
                {"dst_path": dst, "size": int(size), "sha256": sha or ""})

    def _is_parallel_row(self, row: Dict[str, Any]) -> bool:
        """能不能丢进线程池（ADB 拉取/压缩包必须串行；微信 .dat 现在可以并行）。"""
        if str(row.get("src_kind")) == "adb":
            return False
        return str(row.get("category")) not in (common.Category.ARCHIVE.value,
                                                common.Category.ENC_PENDING.value,
                                                common.Category.ENC_ARCHIVE.value)

    def _bump_processed(self, task_id: int, progress_cb: Optional[Callable[[Dict[str, Any]], None]],
                        total: int) -> None:
        with self._cnt_lock:
            n = self._processed.get(task_id, 0) + 1
            self._processed[task_id] = n
        if n % 200 == 0:
            eq = self.store.verify_equations(task_id)
            common.logx("INFO", "等式中间核对", task_id=task_id, processed=n,
                        closed=eq["closed"], unhandled=eq["unhandled"])
        # v2.9：边跑边看盘。写到一半盘满，几十万条会集体变 failed，而且事后分不清哪条是脏的。
        # 每 2000 个文件探一次剩余空间，低于 1GB 主动暂停（不清空进度，腾出空间后点「继续」即可）。
        if n % 2000 == 0 and not self._pause.is_set():
            free = self._free_bytes()
            if 0 <= free < _MIN_FREE_BYTES:
                self._pause.set()
                common.logx("ERROR", "输出盘剩余空间不足，已自动暂停", task_id=task_id,
                            free_gb=round(free / (1 << 30), 2), processed=n)
        if progress_cb:
            progress_cb({"phase": "run", "processed": n, "total": total})

    def _run_pool(self, task_id: int, rows: List[Dict[str, Any]], total: int,
                  workers: int, progress_cb: Optional[Callable[[Dict[str, Any]], None]]) -> bool:
        """线程池跑普通文件；返回 ``True`` 表示遇到 tampered（需要整任务停下）。

        v2.15 重写。旧版把**全部** rows 一次性 submit 进池、再一个个收结果，导致：

        * 点「暂停」/「取消」只在提交那一刻看标志，而 submit 不阻塞、几万条一瞬间就交完，
          之后收结果的循环里再没有检查点 —— 按钮点了形同虚设，非得等整批跑完
          （实测：31509 条跑到一万多条，按了暂停还在涨）。
        * 想靠 ``Future.cancel()`` 把队列里的收回来也不可靠：CPython 里对已入队的工作项
          经常直接返回 False（实测 200 个在排队，取消成功 0 个）。

        现在改成「滑动窗口」：在途最多 ``workers + 4`` 条，完成一条补一条；
        暂停/取消时**立刻停止补新任务**，等在途的这几条做完就返回。剩下的行仍是 pending，
        点「继续」接着跑，已完成的一条都不重做。
        """
        severe = False
        max_inflight = max(2, workers + 4)
        it = iter(rows)
        exhausted = False
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mh") as ex:
            inflight: Dict[Any, Dict[str, Any]] = {}
            while True:
                while (not exhausted and len(inflight) < max_inflight
                       and not self._pause.is_set() and not self._cancel.is_set()):
                    row = next(it, None)
                    if row is None:
                        exhausted = True
                        break
                    inflight[ex.submit(self._process_one, row)] = row
                if not inflight:
                    break
                done, _ = _fut_wait(list(inflight), return_when=FIRST_COMPLETED)
                for fut in done:
                    row = inflight.pop(fut, None)
                    if row is None:
                        continue
                    try:
                        if fut.result():
                            severe = True
                    except Exception as exc:  # noqa: BLE001
                        fid = int(row["id"])
                        self._mark(fid, "failed", errcode=common.E_IO,
                                   reason=f"未预期异常:{exc.__class__.__name__}")
                        self._manifest(fid)
                        common.logx("ERROR", "单条处理异常（并行）", file_id=fid,
                                    err=f"{exc.__class__.__name__}: {str(exc)[:80]}")
                    self._bump_processed(task_id, progress_cb, total)
                    if severe:
                        break
                if severe:
                    break
                if exhausted and not inflight:
                    break
        self.flush_marks()
        return severe
    # -------------------------------------------------- 单条分派
    def _process_one(self, row: Dict[str, Any]) -> bool:
        fid = int(row["id"])
        src = str(row["src_path"] or "")
        # 选择性归档：命中“不复制”清单的，只登记状态，不落盘、不占卷号
        cat = str(row.get("category") or "")
        if cat and cat in self.skip_cats:
            self._mark(fid, "skipped", reason="按设置跳过（不复制）")
            self._manifest(fid)
            return False
        # App 私有数据碎片：魔数都认不出的配置/缓存数据（网易云加密记录、小程序资源等），
        # 单独拿出来没有任何用途，不提取。音频缓存类（.kge/.uc!/.mflac 等）走解密流程，豁免。
        _ext = os.path.splitext(str(row.get("rel_path") or src).replace("/", "\\"))[1].lower()
        # v2.15：下载器没下完的续传数据（.xltd/.!ut/.partN/.crdownload…）不搬。
        # 它们的「.rar.xltd」形态会被当压缩包、「.mp4.bt.xltd」会被当视频，
        # 看着体积很大，其实一个都打不开，搬过去只是白占盘、还白耗复制时间。
        _basename = str(row.get("rel_path") or src).replace("/", "\\").rsplit("\\", 1)[-1]
        if _INCOMPLETE_RE.search(_basename):
            self._mark(fid, "skipped", reason="未完成下载的续传临时文件，不提取")
            self._manifest(fid)
            return False
        _apdata = _APP_DATA_RE.search(src) is not None
        if _apdata and str(row.get("typer_kind")) == "unknown" and _ext not in _UNKNOWN_KEEP_EXTS:
            self._mark(fid, "skipped", reason="无法识别的数据碎片，不提取")
            self._manifest(fid)
            return False
        # 文本魔数的数据碎片（json/dat/bin/xml 等）只有躺在 App 私有目录里才是垃圾；
        # 用户自己电脑上的同名配置不受影响。
        if _apdata and str(row.get("typer_kind")) in ("text", "sqlite") and _ext in _APDATA_DATA_EXTS:
            self._mark(fid, "skipped", reason="App数据碎片，不提取")
            self._manifest(fid)
            return False
        if _ext in _JUNK_EXTS:
            self._mark(fid, "skipped", reason="缓存/日志垃圾，不提取")
            self._manifest(fid)
            return False
        if self.min_size and 0 < int(row.get("size") or 0) < self.min_size:
            ext = os.path.splitext(str(row.get("rel_path") or src).replace("/", "\\"))[1].lower()
            # 三类不受体积门槛限制：用户自己写的小文本/源码、压缩包与安装包、连同整个程序的容器。
            if (ext not in self.keep_small_ext and ext not in _SIZE_EXEMPT_EXTS
                    and cat not in _SIZE_EXEMPT_CATS):
                self._mark(fid, "skipped", reason=f"小于 {self.min_size // 1024}KB")
                self._manifest(fid)
                return False
        name = (str(row.get("rel_path") or "").replace("/", "\\").rsplit("\\", 1)[-1] or os.path.basename(src))
        if str(row.get("src_kind")) == "adb":
            local = self._pull_adb(row)
            if not local:
                self._mark(fid, "failed", errcode=common.E_ADB_OFFLINE, reason="ADB 拉取失败（设备离线/未授权）")
                self._manifest(fid)
                return False
            return self._dispatch(fid, local, row, name)
        return self._dispatch(fid, src, row, name)
    def _dispatch(self, fid: int, local: str, row: Dict[str, Any], name: str) -> bool:
        kind = str(row.get("typer_kind") or "")
        cat = str(row.get("category") or "")
        # v2.11：音乐 App 缓存壳（网易云 .uc / 酷狗 .kgm / QQ音乐 .mflac）
        # 网易云是单字节 XOR，能真还原；其余只识别不硬解，原样进「加密待解」。
        if audiocache.is_cache(name):
            return self._process_audio_cache(fid, local, row, name)
        if kind == "wechat_dat" or (cat == common.Category.ENC_PENDING.value and name.lower().endswith(".dat")):
            return self._process_dat(fid, local, row, name)
        if cat == common.Category.ARCHIVE.value:
            return self._process_archive(fid, local, row)
        return self._place_plain(fid, local, row)
    # -------------------------------------------------- 普通文件
    def _fixed_name(self, src: str, row: Dict[str, Any]) -> str:
        """按嗅探结果纠正扩展名；只在「内容明确、扩展名对不上」时才改。"""
        name = (str(row.get("rel_path") or "").replace("/", "\\").rsplit("\\", 1)[-1]
                or os.path.basename(src))
        kind = str(row.get("typer_kind") or "")
        want = typer.KIND_EXT.get(kind) or ""
        if not want:
            return ""
        have = os.path.splitext(name)[1].lower()
        if have == want:
            return ""
        if kind in _SAFE_RENAME_KINDS:
            return os.path.splitext(name)[0] + want
        return ""
    def _place_plain(self, fid: int, src: str, row: Dict[str, Any], cat_override: Optional[common.Category] = None) -> bool:
        cat = cat_override or common.CATEGORY_BY_NAME.get(str(row.get("category") or ""), common.Category.DOC)
        vol = self._take_volume(cat, row)
        # 扩展名纠正：内容是真 JPEG/PNG，名字却是 .ts 之类（手机 App 缓存常见），
        # 落盘时改成正确的扩展名，否则双击打不开。
        hint = self._fixed_name(src, row)
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode=self.mode,
                          name_hint=hint, task_id=int(row["task_id"]), db=self._dedupe_view, cfg=self.cfg)
        if pr.action == "dup_merged":
            # 字节一致性已由 placer.dedupe_hit 现场核验（小文件全量 sha256、大文件头/中/尾抽样）。
            # 以前这里还会把源和副本再各读一遍做二次 sha256 比对——重复文件多时等于白搬一遍全量，
            # 属于纯浪费，取消；只做一次「副本还在且尺寸没变」的廉价复核。
            stale = True
            if pr.dst:
                try:
                    stale = os.path.getsize(common.lp(pr.dst)) != int(pr.size or 0)
                except OSError:
                    stale = True
            if stale:
                self.store.audit(int(row["task_id"]), "dup_index_stale", src, "fail",
                                 f"dst={common.unlp(pr.dst or '')} 找不到或尺寸不符，已降级复制")
                pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode=self.mode,
                                  name_hint=hint, task_id=int(row["task_id"]), db=None, cfg=self.cfg)
        self._settle_volume(cat, pr)
        if pr.state in ("placed", "dup_merged") and pr.sig:
            self._dedupe_note(int(row.get("size") or pr.size or 0), pr.sig, pr.dst, pr.sha256)
        if pr.state in ("placed", "dup_merged"):
            self._mark(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol)
        else:
            self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "落盘失败", category=cat.value)
        self._manifest(fid)
        return False
    # -------------------------------------------------- 音乐缓存壳（v2.11）
    def _process_audio_cache(self, fid: int, src: str, row: Dict[str, Any], name: str) -> bool:
        task_id = int(row["task_id"])
        res = audiocache.restore(src, self._temp(task_id, "audio"))
        if res.ok:
            self.store.audit(task_id, "audio_cache", src, "ok", f"{res.fmt} → {res.ext}")
            row2 = dict(row)
            row2["category"] = common.Category.AUDIO.value
            ok = self._place_plain(fid, res.path, row2, cat_override=common.Category.AUDIO)
            try:
                os.remove(common.lp(res.path))
            except OSError:
                pass
            return ok
        # 解不开：原件一个字节都不动，原样进「加密待解」
        self.store.audit(task_id, "audio_cache", src, "enc", res.reason)
        row2 = dict(row)
        row2["category"] = common.Category.ENC_PENDING.value
        return self._place_plain(fid, src, row2, cat_override=common.Category.ENC_PENDING)

    # -------------------------------------------------- 微信 .dat
    def _process_dat(self, fid: int, src: str, row: Dict[str, Any], name: str) -> bool:
        task_id = int(row["task_id"])
        tmp_dir = self._temp(task_id, "dat")
        stem = common.safe_name(os.path.splitext(os.path.basename(name or src))[0] or "dat")
        plain_path = ""
        dr = wechat.DecryptResult(False, errcode=common.E_IO, reason="读取源文件失败")
        try:
            # 直接只读源文件解密：原先先 copy 一份等于每张图多读写一轮，
            # 8 万张图就是白白多搬 35GB。
            dr = wechat.decrypt_file(src, self.key, cfg=self.cfg)
            if dr.ok:
                plain_path = os.path.join(tmp_dir, f"{stem}.{fid}{dr.ext or '.bin'}")
                with open(common.lp(plain_path), "wb") as fh:
                    fh.write(dr.data)
                cat = classify.decide(dr.kind, path=src, name=name, cfg=self.cfg, judge=self.judge,
                                      read_path=plain_path) or common.Category.IMAGE
                # 解出来的如果本来就是缩略图/表情，别混进“重要图片”里
                if (self.split_thumb and str(row.get("chat_area") or "") in ("thumb", "emoji", "avatar")
                        and cat in (common.Category.IMAGE, common.Category.IDCARD)):
                    cat = common.Category.CHAT_THUMB
                vol = self._take_volume(cat)
                pr = placer.place(plain_path, out_root=self.out_root, category=cat, volume=vol, mode="copy", name_hint=f"{stem}{dr.ext or '.bin'}", task_id=task_id, db=self.store, cfg=self.cfg)
                self._settle_volume(cat, pr)
                if pr.state in ("placed", "dup_merged"):
                    self._mark(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol, reason=f"微信{dr.method}解密")
                else:
                    self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "解密产物落盘失败")
                self._manifest(fid)
                return False
        finally:
            if plain_path:
                delutil.rm_file(plain_path)
        if dr.errcode in (common.E_NO_KEY, common.E_DAT_UNKNOWN):
            # 加密待解类：等人给 key / 等新版容器解析；原样归档，强制 copy（不删源）。
            # v2.9：微信 4.0+ 的新容器也走这里 —— 它不是「坏文件」，扔进 _failed/ 只会制造红字。
            vol = self._take_volume(common.Category.ENC_PENDING)
            pr = placer.place(src, out_root=self.out_root, category=common.Category.ENC_PENDING, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
            self._settle_volume(common.Category.ENC_PENDING, pr)
            self._mark(fid, "enc_pending", dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig,
                                  category=common.Category.ENC_PENDING.value, volume=vol,
                                  errcode=dr.errcode, reason=dr.reason or "缺少微信 4.x key")
            self.store.audit(task_id, "decrypt", src, "waiting", f"{dr.errcode} 原样归档")
        else:
            vol = self._failed_volume(row)
            pr = placer.place(src, out_root=self.out_root, category=common.Category.FAILED, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
            self._mark(fid, "failed", dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig,
                                  category=common.Category.FAILED.value, volume=vol,
                                  errcode=dr.errcode or common.E_DECRYPT, reason=dr.reason or "解密失败")
        self._manifest(fid)
        return False
    def _failed_volume(self, row: Dict[str, Any]) -> str:
        parts = [common.safe_name(p) for p in str(row.get("rel_path") or "").replace("/", "\\").split("\\")[:-1]]
        parts = [p for p in parts if p and p not in (".", "..")]
        return common.Category.FAILED.value + ("/" + "/".join(parts[-6:]) if parts else "/001")
    # -------------------------------------------------- 压缩包
    @staticmethod
    def _looks_like_apk(lst: Any) -> bool:
        """按包内条目判断是不是 Android 安装包（不看后缀）。

        手机下载目录里的 ``base.apk (1).1`` / ``base.apk.1`` / ``xxx_amy`` 全是
        改过后缀的 apk；一旦当压缩包解开，倒出来的是几万个 dex/资源碎片。
        """
        try:
            names = [str(getattr(e, "path", "")).replace("\\", "/").strip("/").lower()
                     for e in lst.entries if not getattr(e, "is_dir", False)]
        except Exception:                        # noqa: BLE001
            return False
        if "androidmanifest.xml" not in names:
            return False
        return any(n.startswith("classes") and n.endswith(".dex") for n in names) or "resources.arsc" in names

    @staticmethod
    def program_pack_reason(lst: Any, src: str) -> str:
        """判断这个包「整体是一个软件/游戏/安装包」；是则返回理由，否则返回空串。

        依据不是单一后缀，而是**包内构成**：程序零件（exe/dll/class/jar/config）
        占比越高越说明它本来是个能跑的东西，拆开就废。
        """
        ext = os.path.splitext(str(src))[1].lower()
        if ext in _NO_EXPAND_EXTS:
            return f"{ext} 是程序/安装包容器"
        files = [e for e in lst.entries if not getattr(e, "is_dir", False)]
        n = len(files)
        if not n:
            return ""
        prog = exe_n = dll_n = 0
        for e in files:
            e2 = os.path.splitext(str(getattr(e, "path", "")))[1].lower()
            if e2 in _PROG_EXTS:
                prog += 1
            if e2 == ".exe":
                exe_n += 1
            elif e2 in (".dll", ".ocx", ".sys"):
                dll_n += 1
        if prog >= 20 and prog * 100 >= n * 25:
            return f"程序零件 {prog}/{n} 个（{prog * 100 // n}%）"
        if exe_n and dll_n >= 8:
            return f"含 {exe_n} 个 exe 与 {dll_n} 个 dll"
        if prog >= 300 and prog * 100 >= n * 10:
            return f"程序零件 {prog}/{n} 个"
        return ""

    def _process_archive(self, fid: int, src: str, row: Dict[str, Any]) -> bool:
        task_id, size = int(row["task_id"]), int(row.get("size") or 0)
        src_sha = self.archiver.sha256_file(src)
        if not src_sha:
            self._mark(fid, "failed", errcode=common.E_IO, reason="源包无法读取")
            self._manifest(fid)
            return False
        lst = self.archiver.list_entries_safe(src)
        pw: Optional[str] = None
        tried = 0
        if (lst.ok and lst.encrypted) or (not lst.ok and lst.errcode == common.E_PWD_FAIL):
            pw, tried = self._try_passwords(src, lst)
            if pw:
                lst = self.archiver.list_entries_safe(src, password=pw)
        if (lst.ok and lst.encrypted and not pw) or (not lst.ok and lst.errcode == common.E_PWD_FAIL):
            return self._to_enc_archive(fid, src, row, src_sha, size, tried)
        # v2.10：老库/异常路径下 apk 也可能被判成压缩包，这里按包内构成再兜一道：
        # 有 AndroidManifest.xml + classes*.dex 的就是安装包，整包收，绝不拆。
        is_apk = bool(lst.ok) and not str(src).lower().endswith(".tbs") and self._looks_like_apk(lst)
        cat = common.Category.APK if is_apk else common.Category.ARCHIVE
        vol = self._take_volume(cat, row)
        # 硬链会让副本与源同 inode：三次哈希退化成自证，写副本还会改源。必须显式 copy。
        assert self.mode in ("copy", "link", "move")
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
        if not pr.ok:
            self.store.release_volume(cat.value)
            self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "原包落盘失败", category=cat.value)
            self._manifest(fid)
            return False
        h1 = self.archiver.sha256_file(pr.dst)      # 对实际落盘文件现场重算，不采信 pr.sha256
        if not h1 or h1 != src_sha:
            return self._tampered(fid, task_id, reason="落盘后 sha256 与源包不一致", dst=pr.dst, sha=h1, src_path=src, size=size)
        self._settle_volume(cat, pr)
        if is_apk:
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="kept",
                                      reason="APK 安装包（按包内 AndroidManifest 判定），整包保留")
            self._mark(fid, pr.state, dst_path=pr.dst, sha256=h1, sig=pr.sig,
                       category=cat.value, volume=vol,
                       reason=f"APK 安装包，整包保留（内含 {len(lst.entries)} 项），不拆散")
            self._manifest(fid)
            return False
        if not lst.ok:
            status = "tool_missing" if lst.errcode == common.E_TOOL_MISSING else "broken"
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size, fmt=typer.sniff(src).kind, dst_path=pr.dst, status=status, reason=lst.reason)
            self._mark(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=lst.errcode, reason=f"未解包:{lst.reason}")
            self._manifest(fid)
            return False
        ok, code, reason = self.archiver.check_bomb(lst, size)
        if not ok:
            # v2.10：只是「条目太多」（手机下载目录里常见：一整包 dex/资源）时不该判失败，
            # 原样整包收下就对了 —— 拆开只会得到几千个看不懂的碎片。
            if code == common.E_BOMB and str(reason).startswith("条目数"):
                self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                          fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                          unpacked_bytes=lst.total_unpacked, status="kept", reason=reason)
                self._mark(fid, pr.state, dst_path=pr.dst, sha256=h1, sig=pr.sig,
                           category=cat.value, volume=vol,
                           reason=f"条目过多（{reason}），整包保留不拆")
                self._manifest(fid)
                return False
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="bomb", reason=reason)
            self._mark(fid, "failed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=code, reason=reason)
            self._manifest(fid)
            return False
        if not self.arch_extract and not int(row.get("force_expand") or 0):
            # 「只收原件、不解压」：仍然登记内层清单（清单本身不落盘，日后可查），
            # 但不产生任何内层文件，避免往输出目录里倒 jar/dmg 里的几十万个碎片。
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="kept",
                                      reason="未解包（archive.extract=false）")
            self._mark(fid, pr.state, dst_path=pr.dst, sha256=h1, sig=pr.sig,
                                  category=cat.value, volume=vol,
                                  reason=f"只收原件，未解包（内含 {len(lst.entries)} 项）")
            self._manifest(fid)
            return False
        why = self.program_pack_reason(lst, src)
        # v2.9 人工判定优先于机器判定：报告页上点过「整包保留」或「强制拆开」的，按人说的来。
        if int(row.get("keep_pack") or 0):
            why = "人工判定：整包保留"
        elif int(row.get("force_expand") or 0):
            why = ""
        if why:
            # 整包是个能跑的东西：原样收走，绝不拆。拆了 dll/class 就是一堆废文件。
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="kept",
                                      reason=f"程序包整包保留（{why}）")
            self._mark(fid, pr.state, dst_path=pr.dst, sha256=h1, sig=pr.sig,
                       category=cat.value, volume=vol,
                       reason=f"程序包整包保留（{why}，内含 {len(lst.entries)} 项），不拆散")
            self._manifest(fid)
            return False
        res, severe = self._expand(pr.dst, src_sha, int(row.get("depth") or 0), "", pw, self._temp(task_id, src_sha[:8]), row)
        if severe:
            self.store.update_task(task_id, state="failed")
            self._mark(fid, "failed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=common.E_TAMPERED, reason="内层处理中断（tampered）")
            self._manifest(fid)
            return True
        if not res.get("ok"):
            self.archiver.purge_temp(task_id, src_sha[:8])
            code = res.get("errcode") or common.E_CORRUPT
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="broken",
                                      reason=res.get("reason", ""))
            self._mark(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=code, reason=f"解压失败:{res.get('reason', '')}")
            self._manifest(fid)
            return False
        h2 = self.archiver.sha256_file(pr.dst)       # 解压动作有没有碰过副本
        if not h2 or h2 != src_sha:
            return self._tampered(fid, task_id, reason="解压后回读落盘包 sha256 不一致", dst=pr.dst, sha=h2, src_path=src, size=size)
        self.archiver.purge_temp(task_id, src_sha[:8])
        h3 = self.archiver.sha256_file(pr.dst)       # 清理动作有没有碰过副本
        if not h3 or h3 != src_sha:
            return self._tampered(fid, task_id, reason="清理 temp 后回读 sha256 不一致", dst=pr.dst, sha=h3, src_path=src, size=size)
        self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                  fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                  unpacked_bytes=lst.total_unpacked, pw_tried=tried,
                                  pw_hit_sha8=(hashlib.sha1(str(pw).encode()).hexdigest()[:8] if pw else ""), status="extracted")
        self._mark(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, reason=f"解出 {len(res.get('files', []))} 个条目")
        self._manifest(fid)
        return False
    def _try_passwords(self, src: str, lst: archiver.Listing) -> Any:
        vault = archiver.load_password_book(self.cfg)
        if vault is None:
            return None, 0
        try:
            return self.archiver.try_passwords(src, vault, listing=lst)
        except Exception:  # noqa: BLE001 - 密码本坏了当没命中
            return None, 0
    def _to_enc_archive(self, fid: int, src: str, row: Dict[str, Any], src_sha: str, size: int, tried: int) -> bool:
        task_id = int(row["task_id"])
        cat = common.Category.ENC_ARCHIVE
        vol = self._take_volume(cat)
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
        if not pr.ok:
            self.store.release_volume(cat.value)
            self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "加密包落盘失败")
            self._manifest(fid)
            return False
        h1 = self.archiver.sha256_file(pr.dst)
        if not h1 or h1 != src_sha:
            return self._tampered(fid, task_id, reason="加密包落盘后 sha256 与源包不一致", dst=pr.dst, sha=h1, src_path=src, size=size)
        self._settle_volume(cat, pr)
        self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size, fmt=typer.sniff(src).kind, dst_path=pr.dst, pw_tried=int(tried), status="encrypted", reason="密码本未命中，原样归档")
        self._mark(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=common.E_PWD_FAIL, reason="加密压缩包：密码本未命中，需人工提供密码")
        self._manifest(fid)
        return False
    def _expand(self, path: str, sha: str, depth: int, prefix: str, password: Optional[str], temp_root: str, outer_row: Dict[str, Any]) -> Any:
        lst = self.archiver.list_entries_safe(path, password=password)
        if not lst.ok:
            return {"ok": False, "errcode": lst.errcode, "reason": lst.reason}, False
        try:
            size = max(1, os.path.getsize(common.lp(path)))
        except OSError:
            size = 1
        ok, code, reason = self.archiver.check_bomb(lst, size)
        if not ok:
            return {"ok": False, "errcode": code, "reason": reason}, False
        er = self.archiver.extract(path, temp_root, password=password, listing=lst)
        if not er.ok:
            return {"ok": False, "errcode": er.errcode, "reason": er.reason}, False
        for rel in er.files:
            full = os.path.join(temp_root, rel)
            if not os.path.isfile(common.lp(full)):
                continue
            inner_rel = (prefix + rel.replace("/", "\\")).strip("\\")
            if self._process_inner(full, inner_rel, depth + 1, outer_row, sha):
                return {"ok": False, "errcode": common.E_TAMPERED, "reason": "内层 tampered"}, True
        return {"ok": True, "files": er.files, "errcode": common.E_OK}, False
    def _process_inner(self, full: str, inner_rel: str, depth: int, outer_row: Dict[str, Any], outer_sha: str) -> bool:
        task_id = int(outer_row["task_id"])
        max_depth = int((self.cfg.get("app") or {}).get("max_depth", 3) or 3)
        res = typer.sniff(full)
        name = os.path.basename(full)
        is_arch = typer.family_of(res.kind) == "archive"
        cat = common.Category.ARCHIVE if is_arch else ( classify.decide_from_sniff(res, full, cfg=self.cfg, judge=self.judge) or common.Category.DOC)
        fid = self.store.upsert_file(
            task_id=task_id, src_kind="archive_inner", src_root=str(outer_row.get("src_root", "")),
            src_path=str(outer_row["src_path"]), rel_path=inner_rel, size=res.size, mtime=0.0,
            magic=res.magic, typer_kind=res.kind, category=cat.value, volume="", from_archive=1,
            archive_sha256=outer_sha, inner_path=inner_rel, depth=depth,
            ext_mismatch=int(res.ext_mismatch), state="pending")
        row = self.store.get_file(fid) or dict(outer_row)
        row["task_id"] = task_id
        state = str(row.get("state") or "pending")
        if _is_junk_name(name):
            # QQ 运行日志、客户端 32 位 hex 临时碎片：占了体积，一点用都没有
            self._mark(fid, "skipped", reason="运行日志/临时碎片，不提取")
            self._manifest(fid)
            return False
        if not is_arch:
            if state != "pending":
                return False               # 已落盘/已跳过：续跑不重复复制
            vol = self._take_volume(cat)
            pr = placer.place(full, out_root=self.out_root, category=cat, volume=vol, mode="copy", name_hint=name, task_id=task_id, db=self.store, cfg=self.cfg)
            if pr.state in ("placed", "dup_merged"):
                self._mark(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol)
            else:
                self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "内层文件落盘失败")
            self._settle_volume(cat, pr)
            self._manifest(fid)
            return False
        sha, dst = str(row.get("sha256") or ""), str(row.get("dst_path") or "")
        h0i = self.archiver.sha256_file(full) or sha
        if state == "pending":
            vol = self._take_volume(common.Category.ARCHIVE)
            pr = placer.place(full, out_root=self.out_root, category=common.Category.ARCHIVE, volume=vol, mode="copy", name_hint=name, task_id=task_id, db=self.store, cfg=self.cfg)
            if pr.state not in ("placed", "dup_merged"):
                self.store.release_volume(common.Category.ARCHIVE.value)
                self._mark(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "内层包落盘失败")
                self._manifest(fid)
                return False
            h1i = self.archiver.sha256_file(pr.dst)
            if not h1i or h1i != h0i:
                return self._tampered(fid, task_id, reason="内层包落盘后 sha256 不一致", dst=pr.dst, sha=h1i, src_path=str(outer_row["src_path"]), size=res.size)
            self._settle_volume(common.Category.ARCHIVE, pr)
            sha, dst = h1i, pr.dst
            self._mark(fid, pr.state, dst_path=dst, sha256=sha, sig=pr.sig, category=common.Category.ARCHIVE.value, volume=vol)
            self._manifest(fid)
            if depth > max_depth:
                self._mark(fid, "skipped", errcode=common.E_DEPTH, reason=f"depth={depth} 超过 max_depth={max_depth}，不再解")
                self._manifest(fid)
                return False
            if os.path.splitext(name)[1].lower() in _NO_EXPAND_EXTS:
                # jar 就是 zip、dmg 里是磁盘镜像：再往里解只会倒出上万个碎类文件
                self.store.upsert_archive(task_id=task_id, src_path=str(outer_row["src_path"]), sha256=sha,
                                          size=res.size, fmt=res.kind, dst_path=dst, entries=0,
                                          status="kept", depth=depth, parent_sha256=outer_sha,
                                          reason="程序容器，整包保留不递归")
                self._mark(fid, "skipped", errcode=common.E_DEPTH,
                           reason=f"程序容器 {os.path.splitext(name)[1]}，整包保留不递归")
                self._manifest(fid)
                return False
        elif depth > max_depth or not sha:
            return False
        else:
            prev = self.store.find_archive(task_id, sha, depth)
            if prev and str(prev.get("status")) == "extracted":
                return False               # 这个内层包之前已完整展开过：不重解
        sub, severe = self._expand(dst, sha, depth, inner_rel, None, self._temp(task_id, sha[:8]), row)
        if not severe:
            h2i = self.archiver.sha256_file(dst) if state == "pending" else sha
            if h2i != h0i:
                return self._tampered(fid, task_id, reason="内层包解压后回读 sha256 不一致", dst=dst, sha=h2i, src_path=str(outer_row["src_path"]), size=res.size)
            self.archiver.purge_temp(task_id, sha[:8])
        self.store.upsert_archive(task_id=task_id, src_path=str(outer_row["src_path"]), sha256=sha,
                                  size=res.size, fmt=res.kind, dst_path=dst, entries=0,
                                  status="extracted" if sub.get("ok") else "broken", depth=depth,
                                  parent_sha256=outer_sha, reason=sub.get("reason", ""))
        return bool(severe)
    def _tampered(self, fid: int, task_id: int, reason: str, *, dst: str = "", sha: str = "", src_path: str = "", size: int = 0) -> bool:
        if src_path and sha:
            self.store.upsert_archive(task_id=task_id, src_path=src_path, sha256=sha, size=size, fmt="", dst_path=dst, status="tampered", reason=reason)
        self._mark(fid, "failed", errcode=common.E_TAMPERED, reason=reason, dst_path=dst, sha256=sha)
        self.store.update_task(task_id, state="failed")
        self.store.audit(task_id, "extract", reason[:80], "tampered", reason)
        self._manifest(fid)
        common.logx("ERROR", "压缩包不可变校验失败，任务终止并保留 temp", task_id=task_id, reason=reason)
        return True
    # -------------------------------------------------- ADB 拉取 / manifest
    def _pull_adb(self, row: Dict[str, Any]) -> str:
        src = str(row.get("src_path") or "")
        if not src.startswith("adb://"):
            return ""
        serial, _, remote = src[len("adb://"):].partition("/")
        local = os.path.join(self._temp(int(row["task_id"]), "adb"), f"{hashlib.sha1(src.encode()).hexdigest()[:8]}_" f"{common.safe_name(os.path.basename('/' + remote))}")
        if adb_mod.Adb(self.cfg).pull_one(serial, "/" + remote, local, expected_size=int(row.get("size") or -1)):
            self._mark(int(row["id"]), "pulled", reason="已拉取到临时区")
            return local
        return ""
    def _manifest(self, fid: int) -> None:
        """登记一条待写台账的 file_id——**延后到 flush_marks 写**。

        台账内容取自库里的行，所以必须等这批 state 提交完再写，否则记进台账的是旧状态。
        """
        with self._buf_lock:
            self._pending_manifest.append(int(fid))

    def _write_manifest(self, fid: int) -> None:
        f = self.store.get_file(fid)
        if not f:
            return
        rec = {k: f.get(k) for k in ("task_id", "src_kind", "src_root", "src_path", "rel_path",
                                     "category", "volume", "dst_path", "size", "sha256",
                                     "archive_sha256", "inner_path", "depth", "state", "reason",
                                     "errcode")}
        rec["from_archive"] = bool(f.get("from_archive"))
        rec["archive_sha256"] = f.get("archive_sha256") or None
        rec["inner_path"] = f.get("inner_path") or None
        rec["ext_mismatch"] = bool(f.get("ext_mismatch"))
        # 聊天画像三列：并发写时也要带上，报告/索引靠它汇总
        rec["chat_platform"] = f.get("chat_platform") or ""
        rec["chat_account"] = f.get("chat_account") or ""
        rec["chat_area"] = f.get("chat_area") or ""
        rec["ts"] = common.now_iso()
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        # 多线程追加：一把锁保证行不交错（manifest 是 append-only 台账）
        with self._manifest_lock:
            try:
                with open(common.lp(os.path.join(self.out_root, MANIFEST_NAME)), "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass                        # manifest 写不进不能影响主流程
    # -------------------------------------------------- 凭证 / 查询
    def collect_creds(self, task_id: int) -> Dict[str, Any]:
        rows = self.store.iter_files(task_id, states=["placed", "dup_merged"], category="凭证")
        paths = [str(r.get("src_path")) for r in rows if str(r.get("src_path"))]
        outcome = creds_mod.collect(paths, task_id=task_id, cfg=self.cfg, temp_root=self._temp(task_id, "cred"))
        for rec in outcome.records:
            self.store.add_cred(task_id=task_id, source=rec.source, kind=rec.kind, url=rec.url,
                                user=rec.user, secret=rec.secret, secret_state=rec.secret_state,
                                file_path=rec.file_path, line=rec.line, note=rec.note)
        if paths:
            delutil.rmtree(self._temp(task_id, "cred"))
        return {"disabled": outcome.disabled, "records": len(outcome.records), "errcodes": outcome.errcodes, "notes": outcome.notes}

    # -------------------------------------------------- 聊天记录（画像 / 库 / 索引）
    def chat_summary(self, task_id: int) -> Dict[str, Any]:
        """按平台/账号/区域汇总聊天数据，并给出「哪些是真东西、哪些是垃圾小图」。"""
        rows = self.store.chat_summary(task_id)
        accounts: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            plat = str(r.get("platform") or "未识别")
            acct = str(r.get("account") or "默认账号")
            key = f"{plat}-{acct}" if plat != "未识别" else "未识别平台"
            node = accounts.setdefault(key, {"platform": plat, "account": acct, "areas": {},
                                             "files": 0, "bytes": 0})
            area = str(r.get("area") or "other")
            node["areas"][area] = {"n": int(r.get("n") or 0),
                                   "bytes": int(r.get("bytes") or 0),
                                   "label": chatdir.AREA_LABELS.get(area, area)}
            node["files"] += int(r.get("n") or 0)
            node["bytes"] += int(r.get("bytes") or 0)
        return {"accounts": accounts, "rows": rows,
                "accounts_n": len(accounts),
                "files": sum(int(x["files"]) for x in accounts.values()),
                "bytes": sum(int(x["bytes"]) for x in accounts.values())}

    def collect_chatdb(self, task_id: int) -> Dict[str, Any]:
        """处理聊天消息库：识别 → 派生密钥 → （有组件时）解密导出。

        没有 SQLCipher 组件或缺密钥时，库文件**照常归档**，只是标 ``E_DB_KEY``，
        并在报告里列出「差什么」——不会静默跳过，也不会假装成功。
        """
        rows = self.store.iter_files(task_id, states=["placed", "dup_merged"],
                                     category=common.Category.CHAT.value)
        from . import chatdb as chatdb_mod            # 延迟导入：不用聊天功能就不加载 sqlite 重货
        cands = [str(r.get("src_path")) for r in rows
                 if str(r.get("src_path")) and chatdir.is_chat_db_name(str(r.get("src_path")))]
        outcome = chatdb_mod.collect(cands, cfg=self.cfg, task_id=task_id,
                                     temp_root=self._temp(task_id, "chatdb"),
                                     out_root=self.out_root)
        for d in outcome.details:
            self.store.audit(task_id, "chatdb", str(d.get("file", "")), str(d.get("status", "")),
                             str(d.get("reason", ""))[:120])
        delutil.rmtree(self._temp(task_id, "chatdb"))
        return outcome.to_dict()

    def build_chat_index(self, task_id: int) -> Dict[str, Any]:
        """在 ``聊天记录/索引.html`` 写一份人看的账：谁、哪个平台、多少东西。"""
        summ = self.chat_summary(task_id)
        dest_dir = os.path.join(self.out_root, common.Category.CHAT.value)
        os.makedirs(common.lp(dest_dir), exist_ok=True)
        path = os.path.join(dest_dir, "索引.html")
        parts = ["<!DOCTYPE html><meta charset='utf-8'><title>聊天数据索引</title>",
                 "<style>body{font-family:'Microsoft YaHei',sans-serif;font-size:14px;color:#222}"
                 "table{border-collapse:collapse;margin:8px 0}td,th{border-bottom:1px solid #eee;"
                 "padding:4px 10px;text-align:left}th{background:#f6f8fa}"
                 ".muted{color:#888}td.n{text-align:right}</style>",
                 "<h2>聊天数据索引</h2>",
                 f"<div class='muted'>任务 {task_id} · 共识别 {summ['accounts_n']} 个账号目录、"
                 f"{summ['files']} 个文件、{common.human_size(summ['bytes'])}</div>"]
        if not summ["accounts"]:
            parts.append("<p class='muted'>没有识别到 QQ/微信 聊天目录。"
                         "如果你确认拷过 tencent/MobileQQ、tencent/MicroMsg 这类目录，"
                         "检查 config.yaml 里 chat.enabled 是否为 true。</p>")
        for key, node in sorted(summ["accounts"].items()):
            parts.append(f"<h3>{_esc(key)}</h3><table><tr><th>类型</th><th>文件数</th>"
                         f"<th>体积</th></tr>")
            for area, a in sorted(node["areas"].items(), key=lambda x: -x[1]["n"]):
                parts.append(f"<tr><td>{_esc(a['label'])}</td><td class='n'>{a['n']}</td>"
                             f"<td>{common.human_size(a['bytes'])}</td></tr>")
            parts.append("</table>")
        parts.append("<p class='muted'>说明：缩略图/表情已单独归到「聊天缩略图」，"
                     "它们通常占聊天目录文件的绝大多数，但不值得占用重要资料的注意力；"
                     "确认无用后可以整类删除。</p>")
        try:
            with open(common.lp(path), "w", encoding="utf-8") as fh:
                fh.write("\n".join(parts))
        except OSError:
            return {"index": "", "summary": summ}
        self.store.audit(task_id, "chat_index", common.redact_path(path), "ok",
                         f"accounts={summ['accounts_n']}")
        return {"index": path, "summary": summ}


def _esc(s: Any) -> str:
    """HTML 转义（索引页用，避免账号名/文件名里的尖括号打断页面）。"""
    return html.escape(str(s), quote=True)
