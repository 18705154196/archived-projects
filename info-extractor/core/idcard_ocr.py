"""core/idcard_ocr.py —— 证件图片的「读字判定」。

为什么要这个：原来判定证件只靠「长宽比 1.25~1.62」这一条，而 4:3 照片是 1.333、
A4 横版是 1.414，**全部落在区间里**——实测 84 张"证件"没有一张是证件（全是规划图、
施工现场照、微信图片）。这个模块把它换成"真读文字"：

1. 用 Windows 自带 OCR（Windows.Media.Ocr，中文系统自带 zh-Hans 语言包，不联网、不下载模型）；
2. 把识别文本去掉空白后按证件版式词匹配：`公民身份号码 / 居民身份证 / 签发机关 / 有效期限 /
   护照号码 / 驾驶证 / 行驶证 / 社会保障卡 …`，或同时出现 `姓名+性别+民族`，
   或出现 18 位身份证号（OCR 认歪了也能靠数字兜住）；
3. 命中才判证件，没命中一律回到「图片」。

外部命令 hook（老配置里的 `idcard.ocr_hook.cmd`）仍然保留：设了就以它为准。
"""
from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import common

__all__ = ["available", "ocr_text", "judge_text", "id_checksum_ok", "paper_ratio",
           "looks_like_doc", "STRONG", "WEAK", "ID_RE"]

#: 一票通过：这些词只要出现一个就基本是证件
STRONG: Tuple[str, ...] = (
    "公民身份号码", "居民身份证", "签发机关", "身份证号码", "身份证号",
    "护照号码", "中华人民共和国护照", "驾驶证", "驾驶证号", "准驾车型",
    "行驶证", "号牌号码", "机动车驾驶", "机动车行驶",
    "社会保障卡", "社会保障号码", "往来港澳通行证", "台湾通行证", "居住证",
    "营业执照", "统一社会信用代码", "开户许可证", "不动产权证书", "房屋所有权",
    "结婚证", "离婚证", "毕业证书", "学位证书",
)

#: 版式词：**要 5 个以上**（姓名/性别/出生 这类词在公示、表单、入党材料里满地都是，
#: 单独凑 3 个就会误判，实测 7 张"弱证据"全不是证件）
WEAK: Tuple[str, ...] = ("姓名", "性别", "民族", "出生", "住址", "有效期", "签发日期")
WEAK_MIN = 5

#: 18 位身份证号（末位可能是 X）；OCR 断字时用它兜底
ID_RE = re.compile(r"[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]")

#: 18 位号码的校验（GB 11643）：光看位数会误伤订单号/流水号，必须过分省码 + 校验位
_PROVINCES = {11, 12, 13, 14, 15, 21, 22, 23, 31, 32, 33, 34, 35, 36, 37,
              41, 42, 43, 44, 45, 46, 50, 51, 52, 53, 54, 61, 62, 63, 64, 65, 71, 81, 82, 91}
_W = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CHK = "10X98765432"


def id_checksum_ok(num: str) -> bool:
    """校验 18 位身份证号：省码合法 + GB 11643 校验位正确。"""
    s = str(num or "").strip()
    if len(s) != 18:
        return False
    if not s[:17].isdigit():
        return False
    try:
        if int(s[:2]) not in _PROVINCES:
            return False
        if not (1900 <= int(s[6:10]) <= 2020):
            return False
        total = sum(int(s[i]) * _W[i] for i in range(17))
        return _CHK[total % 11] == s[17].upper()
    except (ValueError, IndexError):
        return False

_LOCK = threading.Lock()
_ENGINE_OK: Optional[bool] = None
_WARNED = False


def _load_winocr():
    try:
        import winocr  # noqa: F401
        return winocr
    except Exception:  # noqa: BLE001 - 没装就退回严格模式，不是错误
        return None


def available() -> bool:
    """本机能不能跑内置 OCR（Windows + 已装 winocr + 有中文语言包）。"""
    global _ENGINE_OK, _WARNED
    with _LOCK:
        if _ENGINE_OK is not None:
            return _ENGINE_OK
        winocr = _load_winocr()
        if winocr is None:
            _ENGINE_OK = False
            return False
        try:
            from PIL import Image

            res = winocr.recognize_pil_sync(Image.new("RGB", (120, 60), (255, 255, 255)), "zh-Hans")
            _ENGINE_OK = isinstance(res, dict) and "text" in res
        except Exception as exc:  # noqa: BLE001 - 缺语言包等
            if not _WARNED:
                common.logx("WARN", "内置 OCR 不可用，证件判定退回关键词", err=str(exc)[:100])
                _WARNED = True
            _ENGINE_OK = False
        return _ENGINE_OK


def _shrink(path: str, max_side: int):
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 400_000_000
    img = Image.open(path)
    # JPEG 可以先让解码器自己按比例抽样，1.39 亿像素的大图只解出 1/8 大小，
    # 省内存也快很多（否则单张要吃几百 MB 内存）。
    try:
        if img.format == "JPEG":
            img.draft("RGB", (max_side or 1600, max_side or 1600))
    except Exception:  # noqa: BLE001
        pass
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    k = max(w, h) / float(max_side or 1600)
    if k > 1:
        img = img.resize((max(1, int(w / k)), max(1, int(h / k))), Image.LANCZOS)
    return img


def paper_ratio(path: str, *, sample: int = 64, thr: int = 200) -> float:
    """粗略估计「画面里有多少接近纯白的纸面」，0~1；读不出来返回 0。

    证件/证书都是白纸黑字，白面占比一定不小；而风景、聚餐、自拍这类照片几乎没有纯白。
    64×64 缩略图算一下亮度直方图即可（约 1ms），用它先把大量普通照片挡在 OCR 之外，
    是「扫描提速」里性价比最高的一刀。阈值由 ``idcard.ocr_white_gate`` 控制，设 0 关闭。
    """
    try:
        from PIL import Image

        im = Image.open(common.lp(path))
        try:
            if im.format == "JPEG":
                im.draft("RGB", (sample * 2, sample * 2))
        except Exception:      # noqa: BLE001
            pass
        im = im.convert("L")
        im.thumbnail((sample, sample))
        px = list(im.getdata())
    except Exception:          # noqa: BLE001
        return 0.0
    if not px:
        return 0.0
    bright = 0
    for v in px:
        if v >= thr:
            bright += 1
    return bright / float(len(px))


def looks_like_doc(path: str, *, min_side: int = 640) -> bool:
    """便宜的预筛：证件照/证书扫描件分辨率都不低，比例也不极端。

    只读图片头（不解码像素），单张约 0.2ms。几十万张聊天小图、表情、头像靠这一步挡掉，
    不用每张都跑一次 OCR（单张 OCR 约 50ms，25 万张就是 3.5 小时）。
    """
    try:
        from PIL import Image

        with Image.open(common.lp(path)) as im:
            w, h = im.size
    except Exception:      # noqa: BLE001 - 打不开的一律不读
        return False
    if not w or not h:
        return False
    if max(w, h) < int(min_side):
        return False
    ratio = float(w) / float(h)
    return 0.35 <= ratio <= 2.9


def _ocr_pil_text(img, lang: str) -> str:
    """比 ``winocr.recognize_pil_sync`` 快得多的同步调用。

    原版每次 ``asyncio.run`` 新建事件循环，还用 ``picklify`` 递归遍历结果对象的属性，
    单张多花 10~20ms；这里每线程复用一个事件循环，直接取 ``.text``。
    """
    import asyncio

    import winocr

    loop = getattr(_TL, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _TL.loop = loop
    res = loop.run_until_complete(winocr.to_coroutine(winocr.recognize_pil(img, lang)))
    return str(getattr(res, "text", "") or "")


_TL = threading.local()


def ocr_text(path: str, *, lang: str = "zh-Hans", max_side: int = 1600) -> str:
    """识别图片文字，返回**去掉所有空白**的字符串；不可用/失败返回空串。"""
    if not available():
        return ""
    winocr = _load_winocr()
    if winocr is None:
        return ""
    try:
        res_text = _ocr_pil_text(_shrink(path, max_side), lang)
    except Exception:  # noqa: BLE001 - 单张读失败不该拖垮整批
        return ""
    return re.sub(r"\s+", "", res_text)


def judge_text(text: str, strong: Optional[Tuple[str, ...]] = None,
               weak: Optional[Tuple[str, ...]] = None) -> Tuple[bool, Dict[str, Any]]:
    """按证件版式词判断一段 OCR 文本是否证件，返回 (是否, 证据明细)。"""
    if not text:
        return False, {"strong": [], "weak": [], "id_no": ""}
    s_hits: List[str] = [k for k in (strong or STRONG) if k in text]
    w_hits: List[str] = [k for k in (weak or WEAK) if k in text]
    id_no = ""
    for m in ID_RE.finditer(text):
        if id_checksum_ok(m.group(0)):
            id_no = m.group(0)
            break
    ok = bool(s_hits) or len(w_hits) >= WEAK_MIN or bool(id_no)
    return ok, {"strong": s_hits, "weak": w_hits, "id_no": id_no}


def quick_white_ratio(path: str, max_side: int = 192) -> Tuple[float, float]:
    """廉价预筛：返回 (近白像素占比, 长宽比)。读不出来返回 (0, 0)。

    真证件大多有白底/浅底；这一步只为**减少 OCR 次数**，不参与最终判定。
    """
    try:
        img = _shrink(path, max_side).convert("L")
        px = list(img.getdata())
        if not px:
            return 0.0, 0.0
        white = sum(1 for v in px if v >= 225) / float(len(px))
        w, h = img.size
        ratio = max(w, h) / float(min(w, h) or 1)
        return white, ratio
    except Exception:  # noqa: BLE001
        return 0.0, 0.0