# -*- coding: utf-8 -*-
r"""测试落盘路径总闸：所有样本树 / 临时目录 / 测试产物**只认这一个根**。

背景（v2.2 起的硬约束）：
    用户会在 D 盘跑大批量解压，测试再往 D 盘写样本就是跟用户抢 IO。
    之前各脚本把 `_vidfix` / `_vid_api` / `_vidqa_verify` 等路径写死在
    ``PROJ``（= D:\file-dedupe）下面，搬盘要满地改。现在统一收敛到本模块：

        FD_TEST_ROOT（环境变量，可选）
            默认 ``E:\fd-test``

改一个环境变量即可整体搬家，脚本里不再出现第二处落盘根：

    set FD_TEST_ROOT=F:\qa-tmp
    python tests/test_videos.py

约定：
  * **本模块只管"写"，不管"读"**：读源码仍走 ``PROJ/src``（只读，不改）。
  * 所有目录名都相对 ``ROOT``，互不嵌套，互不覆盖。
  * ``ROOT`` 不允许是盘根（防止 once 写错把 D:\ 或 E:\ 整盘当样本目录）。
"""
import os
import tempfile

ENV = "FD_TEST_ROOT"
DEFAULT_ROOT = r"E:\fd-test"

# 各脚本共用的子目录名（新增落盘位置请加在这里，不要各写各的字符串）
FIXTURES = "fixtures"        # make_video_fixtures 生成的已知答案样本
DB = "db"                    # 测试期 sqlite 库
TMP = "tmp"                  # 每次运行一个 mkdtemp
API_TREE = "api_tree"        # test_api 的 HTTP E2E 样本树
API_DATA = "api_data"        # test_api 的服务端数据目录
API_CACHE = "api_cache"      # test_api 的 R1 缓存专用样本树
API_COLL = "api_coll"        # test_api 的 S3 合集只读组样本树
EXEC_SANDBOX = "exec_sandbox"  # 执行层安全闸用例文件
CORE_DATA = "core_data"      # test_core 的三层识别样本
WALK_DATA = "walk_data"      # acceptance_user_walk 的服务端数据目录
VERIFY = "verify"            # reverify_release 的闸门输出 + 源码基线
V20_SRC = "v20src"           # v2.0 旧代码解压位置（回归对照用）
PYCACHE = "pycache"          # 字节码缓存（配合 PYTHONPYCACHEPREFIX，别写进 D 盘源码树）


def _resolve(raw):
    raw = (raw or "").strip()
    p = os.path.abspath(raw or DEFAULT_ROOT)
    if len(p) <= 3 or os.path.dirname(p) == p:
        raise ValueError(
            "%s=%r 指向盘根，拒绝把它当测试样本目录（会毁盘）。"
            "请给一个子目录，例如 E:\\fd-test" % (ENV, raw))
    return p


ROOT = _resolve(os.environ.get(ENV))


def root():
    """测试落盘根（绝对路径）。"""
    return ROOT


def path(*parts):
    """ROOT 下的路径（不创建）。"""
    return os.path.join(ROOT, *parts)


def mkdir(*parts):
    """ROOT 下的目录，确保存在并返回。"""
    p = path(*parts)
    os.makedirs(p, exist_ok=True)
    return p


def mkdtemp(prefix="qa_"):
    """在 ROOT/tmp 下开一个独占临时目录（不落 %TEMP%，避免又跑回 C/D 盘）。"""
    return tempfile.mkdtemp(prefix=prefix, dir=mkdir(TMP))


def describe():
    """一行说明当前落盘根来自哪里（报告里用，防止"以为搬了其实没搬"）。"""
    src = "环境变量 %s" % ENV if os.environ.get(ENV) else "默认值"
    return "%s（%s，%s）" % (ROOT, src,
                            "存在" if os.path.isdir(ROOT) else "待创建")


def apply_env(env):
    """给子进程的 env 打上同一个落盘根 + 字节码缓存前缀。

    ``PYTHONPYCACHEPREFIX`` 让 import 产生的 .pyc 也落到 FD_TEST_ROOT，
    这样跑测试连几十字节都不会写进 D 盘的源码树（用户正在 D 盘解压）。
    """
    env[ENV] = ROOT
    env["PYTHONPYCACHEPREFIX"] = mkdir(PYCACHE)
    return env
