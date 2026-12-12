# -*- coding: utf-8 -*-
"""本机私有配置读取器：让整套工具链「离线便携 + 个人信息不入库」。

为什么要它
----------
1. **可移植**：整合包要能整目录拷到别的盘、别的机器直接跑，所以源码里不能把
   ``D:\\media-extract`` / ``F:\\媒体提取`` / ``D:\\organizer`` 这类路径写死。
   凡是写死的都会让「换机后能否直接跑」的结论变成「否」。
2. **不入库**：真实 QQ 号、真实聊天库路径属于个人信息。放进公开仓库会被
   敏感扫描命中（典型规则：**带账号语义的 9~11 位数字串**、真实值赋值）。
   所以这些值必须挪到本机私有文件里，源码只保留占位符/默认值。

取值优先级（从高到低）
----------------------
1. 环境变量 ``MEDIAEXTRACT_<KEY 大写下划线>``，例 ``MEDIAEXTRACT_QQ_UIN``；
2. 同目录的 ``_local_config.json``（**本机私有，禁止归档**）；
3. 本模块内置默认值（全部是「相对项目根」或「公开常识路径」，不含个人信息）。

用法::

    import localcfg
    uin  = localcfg.get('qq_uin')            # 字符串
    out  = localcfg.path('archive_link_dir') # 绝对路径（展开 %VAR% 与 ~）

约定
----
* 键名一律小写下划线；环境变量名 = ``MEDIAEXTRACT_`` + 键名大写。
* 取不到值时返回 ``DEFAULTS`` 里的默认值；``DEFAULTS`` 里没有就返回 ``default``。
* 本模块只读标准库、只读一个 json 文件，不联网、不写盘。
"""
import json
import os

#: 项目根目录（本文件在 tools/ 下，上一级就是根）。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 本机私有配置文件名（**不要归档**，见归档禁入清单）。
CONFIG_NAME = '_local_config.json'

#: 环境变量前缀。
ENV_PREFIX = 'MEDIAEXTRACT_'

#: 内置默认值。
#:
#: 规则：能用「相对项目根」表达的，绝不用绝对路径；
#: 剩下的绝对路径都是「公开常识路径」（QQ 客户端目录之类），不含个人信息。
DEFAULTS = {
    # ---- QQ 相关 ----
    'qq_uin': '',                                  # 真实账号号：只放本机私有配置
    'qq_root': r'D:\Documents\Tencent Files',      # QQ 客户端数据根
    'qq_pcqq_dir': os.path.join(ROOT, '_pcqq'),    # 本项目的 QQ 辅助脚本/密钥目录
    'qq_keys_file': 'accounts_keys.json',          # 密钥表文件名（相对 qq_pcqq_dir）
    'qq_txt_dir': r'D:\qq-local-agent\threads',    # 新 QQ（QQNT）展开出来的文本目录

    # ---- organizer 口径库 ----
    'organizer_dir': r'D:\organizer',
    'organizer_baseline': r'D:\organizer\store\data.json',

    # ---- 归档 / 输出目录 ----
    'archive_stage_dir': r'F:\媒体提取',            # 出口暂存区
    'archive_link_dir': r'F:\媒体提取\链接整理',    # 链接/密码库产物目录
    'archive_out_dir': os.path.join(ROOT, 'out'),  # 提取暂存区（合并归档的源）
    'local_cache_dir': r'F:\媒体提取\本地缓存',     # 多账号本地缓存归集
    'unpack_passwords_dir': r'D:\unpack-tool\passwords',  # 批量解压器密码目录
    'qq_collector_out': r'D:\qq-video-collector\output\私聊',
    'qq_collector_index': (r'D:\qq-video-collector'
                           r'\QQ视频归集器-portable-1020-1929\config\index.db'),
}

#: 缓存过的配置内容（避免每次调用都读盘）。
_cache = None


def _env_name(key):
    """键名 -> 环境变量名。"""
    return ENV_PREFIX + key.upper()


def _load_file():
    """读本机私有配置；读不到或坏了就当没有（返回空字典）。"""
    global _cache
    if _cache is not None:
        return _cache
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)
    data = {}
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
    _cache = data
    return data


def get(key, default=None):
    """取一个配置值。

    优先级：环境变量 > 本机私有配置 > 内置默认值。

    Args:
        key: 配置键名（小写下划线）。
        default: 内置默认值里也没有时返回它。

    Returns:
        配置值的字符串形式（布尔/数字按 ``str()`` 归一）。
    """
    env = os.environ.get(_env_name(key))
    if env not in (None, ''):
        return env
    val = _load_file().get(key)
    if val not in (None, ''):
        return str(val)
    if key in DEFAULTS:
        return DEFAULTS[key]
    return default


def path(key, default=None):
    """取一个「路径型」配置值，返回绝对路径。"""
    raw = get(key, default)
    if raw in (None, ''):
        return ''
    raw = os.path.expandvars(os.path.expanduser(str(raw)))
    return os.path.abspath(raw)


def require_uin():
    """取本轮 QQ 账号号；取不到直接报错退出（不猜、不写死）。"""
    uin = (get('qq_uin') or '').strip()
    if not uin:
        raise SystemExit(
            '没有配置 QQ 账号号。请三选一：\n'
            '  1) 命令行加 --uin <号码>\n'
            '  2) 设置环境变量 %sQQ_UIN\n'
            '  3) 在 tools\\%s 里填 "qq_uin"（本机私有文件，不要归档）'
            % (ENV_PREFIX, CONFIG_NAME))
    return uin


def describe():
    """返回当前生效配置的可读摘要（给「环境诊断」用，不打印敏感值）。"""
    out = []
    for key in sorted(DEFAULTS):
        src = 'env' if os.environ.get(_env_name(key)) else (
            'config' if _load_file().get(key) else 'default')
        val = get(key)
        if key == 'qq_uin':
            val = ('*' * len(val)) if val else '(空)'
        out.append((key, src, val))
    return out
