# -*- coding: utf-8 -*-
"""core/classify.py —— 分类 + 证件判定（M6 / M7）。

优先级（DESIGN §5.1 + 补充，自上而下）：
``证件 > 图片 > 视频 > 音频 > 种子 > 安装包 > 凭证 > 加密待解 > 压缩包 > 加密压缩包 >
文档 > 文档其他 > _failed``

「文档」(``DOCUMENT``) 收电子书/办公文档/电子表格/演示稿；「文档其他」(``DOC``)
收零散文本/配置/日志/数据库。两者都以 ``categories.yaml`` 的扩展名映射为准。

`加密待解/`（``Category.ENC_PENDING``）**不由本模块判定**：它属于「无法判定——等人给 key」。
约定：:func:`decide` 对 ``wechat_dat`` 返回 ``None``，由 pipeline 先解密；解密失败
（``E_NO_KEY`` / key 不对）时 pipeline 把它归 ``ENC_PENDING``，**不要塞进 ``_failed/``**。
``_failed/`` 只留给真正读不了/权限/损坏的文件。

证件判定的三道证据（只对**图片**生效，Q3：不内置 OCR）：

1. 路径/文件名关键词（``身份证``/``证件``/``idcard``/``护照``/``驾照``/``银行卡``/``户口``/``社保``…）
2. 图片长宽比落在 ``[1.25, 1.62]``（竖版或横版都算）
3. 可选 ``ocr_hook``（默认关闭；开启时用 subprocess 调外部命令，失败一律**降级**不报错）

本模块**不碰磁盘写、不建目录**；只有证件判定会读取图片尺寸（Pillow）或调外部 OCR，
读失败/OCR 不可用都只是“判不了”，绝不影响主流程。
"""

from __future__ import annotations

import os
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import common, typer

__all__ = ["IdCardJudge", "decide", "decide_from_sniff", "category_from_ext", "is_cred_name"]

_CREATE_NO_WINDOW = 0x08000000

#: 文件名命中即当凭证（PRD FR-22 / §5）
_CRED_NAME_HINTS: Sequence[str] = (
    "password", "passwd", "pwd", "账号", "帐号", "密码", "cookie", "login", "登录",
    "account", "wallet", "钱包", "secret", "token", "密钥", "私钥", "credential",
)
#: 扩展名命中即当凭证
_CRED_EXTS = frozenset({
    ".kdbx", ".kdb", ".1pux", ".1pif", ".key", ".pem", ".pfx", ".p12", ".wallet",
})
#: 凭证类“同名但其实是媒体”的例外（避免把 photo_password.jpg 误判成凭证）
_CRED_EXCEPT_FAMILIES = frozenset({"image", "video", "audio"})

#: 文档家族（含文本/SQLite）
_DOC_FAMILIES = frozenset({"pdf", "ooxml", "text", "sqlite"})


# ---------------------------------------------------------------- 证件

class IdCardJudge:
    """证件判定器（关键词 + 长宽比 + 可选 OCR hook）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None) -> None:
        self.cfg = cfg or common.load_config()
        node = self.cfg.get("idcard") or {}
        self.keywords: List[str] = [str(k).lower() for k in (node.get("keywords") or [])]
        ar = node.get("aspect_ratio") or [1.25, 1.62]
        try:
            self.ar_min, self.ar_max = float(ar[0]), float(ar[1])
        except (TypeError, ValueError, IndexError):
            self.ar_min, self.ar_max = 1.25, 1.62
        hook = node.get("ocr_hook") or {}
        self.ocr_enabled = bool(hook.get("enabled", False)) and bool(str(hook.get("cmd", "")).strip())
        self.ocr_cmd = str(hook.get("cmd", "") or "")
        self.ocr_failed = False
        self._cats = common.load_categories()
        extra = (self._cats.get("keywords") or {}).get("证件") or []
        for kw in extra:
            kws = str(kw).lower()
            if kws and kws not in self.keywords:
                self.keywords.append(kws)

    # -------------------------------------------------- 1) 关键词
    def match_keywords(self, path: str, name: Optional[str] = None) -> bool:
        """路径任意一段或文件名命中关键词。"""
        hay = (str(path) + " " + str(name or "")).lower()
        return any(kw and kw in hay for kw in self.keywords)

    # -------------------------------------------------- 2) 长宽比
    def match_aspect(self, path: str) -> bool:
        """图片长宽比落在证件区间（竖版/横版都接受）。取不到尺寸返回 False。"""
        size = typer.image_size(path)
        if not size:
            return False
        w, h = size
        if w <= 0 or h <= 0:
            return False
        ratio = max(w, h) / float(min(w, h))
        return self.ar_min <= ratio <= self.ar_max

    # -------------------------------------------------- 3) OCR hook
    def match_ocr(self, path: str) -> bool:
        """调外部 OCR 命令；``{path}`` 会被替换。任何异常/超时都降级为 False。"""
        if not self.ocr_enabled:
            return False
        cmd = self.ocr_cmd.replace("{path}", str(path))
        try:
            proc = subprocess.run(cmd, shell=True, capture_output=True, timeout=20,
                                  creationflags=_CREATE_NO_WINDOW, check=False)
        except (OSError, subprocess.SubprocessError):
            self.ocr_failed = True
            if not getattr(self, "_warned", False):
                common.logx("WARN", "OCR hook 调用失败，本次降级为关键词/长宽比", errcode=common.E_OCR_OFF)
                self._warned = True
            return False
        if proc.returncode != 0:
            self.ocr_failed = True
            return False
        out = (proc.stdout or b"").decode("utf-8", "replace").lower()
        return any(kw and kw in out for kw in self.keywords)

    # -------------------------------------------------- 综合
    def judge(self, kind: str, path: str, name: str = "") -> bool:
        """判定一张图片是否为证件。**非图片一律 False**（这是硬约束）。"""
        if typer.family_of(kind) != "image":
            return False
        if self.match_keywords(path, name):
            return True
        if self.match_aspect(path):
            return True
        return self.match_ocr(path)

    @property
    def degraded(self) -> bool:
        """是否处于「OCR 未启用/失败」的降级模式（报告要注明）。"""
        return (not self.ocr_enabled) or self.ocr_failed


# ---------------------------------------------------------------- 判定

def category_from_ext(ext: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[common.Category]:
    """按 ``categories.yaml`` 的 ``ext`` 映射取类别（扩展名兜底）。"""
    e = str(ext or "").lower()
    if not e:
        return None
    if not e.startswith("."):
        e = "." + e
    cats = (cfg or {}).get("_categories") if isinstance(cfg, dict) else None
    table = (cats or common.load_categories()).get("ext") or {}
    name = table.get(e) or table.get(e.lstrip("."))
    if not name:
        return None
    # 兼容用户把值写成枚举名（如 "VIDEO" / "视频"）
    if str(name) in common.CATEGORY_BY_NAME:
        return common.CATEGORY_BY_NAME[str(name)]
    try:
        return common.Category(str(name))
    except ValueError:
        return None


def is_cred_name(name: str, kind: str = "", ext: str = "") -> bool:
    """文件名/扩展名像凭证（媒体家族不参与，避免误伤 ``photo_password.jpg``）。"""
    fam = typer.family_of(kind)
    if fam in _CRED_EXCEPT_FAMILIES:
        return False
    e = (ext or os.path.splitext(str(name))[1]).lower()
    if e in _CRED_EXTS:
        return True
    low = str(name).lower()
    return any(h in low for h in _CRED_NAME_HINTS)


def decide_from_sniff(res: typer.SniffResult, path: str, *,
                      cfg: Optional[Dict[str, Any]] = None,
                      judge: Optional[IdCardJudge] = None,
                      magnet_check: bool = False) -> Optional[common.Category]:
    """按嗅探结果判类别。``wechat_dat`` 返回 ``None``（必须先解密再判）。"""
    cfg = cfg or common.load_config()
    judge = judge or IdCardJudge(cfg)
    kind = res.kind
    name = os.path.basename(str(path))
    return decide(kind, path=path, name=name, cfg=cfg, judge=judge,
                  magnet_check=magnet_check)


def decide(kind: str, *, path: str = "", name: str = "",
           cfg: Optional[Dict[str, Any]] = None,
           judge: Optional[IdCardJudge] = None,
           magnet_check: bool = False) -> Optional[common.Category]:
    """核心判定。返回 ``None`` 表示「未解密/待定」，由调用方决定下一步。

    约定：``kind == 'wechat_dat'`` 一律返回 ``None``——pipeline 先解密再用
    ``decide_from_sniff`` 重判；解不开（``E_NO_KEY``/key 不对）就归
    ``Category.ENC_PENDING``（``加密待解/``），**不是** ``_failed``。

    Args:
        kind: :mod:`core.typer` 给出的 kind。
        path/name: 原始路径与文件名（证件关键词、扩展名兜底用）。
        magnet_check: 为 True 时对纯文本扫 ``magnet:?xt=urn:btih:``（默认关，
            因为 DESIGN §1 要求 M6 不读内容；PRD 的 magnet 汇总留给上层按需开启）。
    """
    cfg = cfg or common.load_config()
    name = name or os.path.basename(str(path))
    ext = os.path.splitext(name)[1].lower()
    fam = typer.family_of(kind)
    judge = judge if judge is not None else IdCardJudge(cfg)

    # 1) 证件（只对图片；优先级最高）
    if fam == "image":
        return common.Category.IDCARD if judge.judge(kind, path, name) else common.Category.IMAGE
    # 2) 视频 / 音频
    if fam == "video":
        return common.Category.VIDEO
    if fam == "audio":
        return common.Category.AUDIO
    # 3) 种子
    if kind == "torrent":
        return common.Category.TORRENT
    if magnet_check and kind == "text":
        try:
            with open(common.lp(path), "rb") as fh:
                blob = fh.read(64 * 1024).lower()
            if b"magnet:?xt=urn:btih:" in blob:
                return common.Category.TORRENT
        except OSError:
            pass
    # 4) 安装包
    if fam == "apk" or ext in (".apk", ".xapk", ".apks", ".apkm", ".aab"):
        return common.Category.APK
    # 5) 凭证（文件名/扩展名特征，含 kdbx/1pux 等只归档不解析的）
    if is_cred_name(name, kind, ext):
        return common.Category.CRED
    # 6) 电子书/办公文档扩展名优先拦截：这些文件本质是 zip/二进制，
    #    若不拦截会被第 7 步当压缩包(ARCHIVE)或落到未归类。扩展名映射说了算。
    by_ext = category_from_ext(ext, cfg)
    if by_ext == common.Category.DOCUMENT:
        return common.Category.DOCUMENT
    if fam == "archive":
        return common.Category.ARCHIVE
    # 7) 文档/其他
    if fam in _DOC_FAMILIES or kind in ("text", "unknown", "pdf", "docx", "xlsx", "pptx", "ooxml",
                                        "sqlite", "iso"):
        # 扩展名兜底：categories.yaml 有更精确的映射就听它的
        if by_ext in (common.Category.CRED, common.Category.APK, common.Category.ARCHIVE,
                      common.Category.TORRENT, common.Category.IMAGE,
                      common.Category.VIDEO, common.Category.AUDIO, common.Category.DOCUMENT):
            return by_ext
        if kind == "unknown":
            by_ext = by_ext or common.Category.DOC
            return by_ext
        return common.Category.DOC
    # 8) 微信 dat：必须先解密
    if kind == "wechat_dat":
        return None
    # 9) 兜底
    return category_from_ext(ext, cfg) or common.Category.DOC
