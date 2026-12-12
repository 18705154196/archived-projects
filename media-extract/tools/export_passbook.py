# -*- coding: utf-8 -*-
"""QQ 聊天链接整理 -> 解压密码本（纯文本，供批量解压器自动识别）。

本脚本只做「读 json + 写 txt」，安全、离线、不碰 QQ 库、不复制任何大文件。

输入两份 organizer 口径的累积库（结构相同），合并它们的 `passwords` 数组：
    1. 按 `pw` 字符串去重分组：同一条 pw 若类型不同，取优先级最高的类型
       （解压密码 > 网盘提取码 > 网盘访问码）；`count` 取最大；`src` 取并集。
    2. 按 `--types` 过滤（默认三种全要）。
    3. 排序：先按类型优先级（解压密码=0 / 网盘提取码=1 / 网盘访问码=2），
       再按 `count` 降序，最后按 `pw` 保证稳定。
    4. 写出纯文本密码本：UTF-8 编码、LF 换行，每行一个密码；
       文件头一行 `#` 注释（批量解压器会把 `#` 开头行当注释自动跳过）。

**读不到 / 库损坏 = 直接报错退出**，绝不静默写出一本空密码本 ——
空密码本会让批量解压器以为「没有密码」，从而整批解压失败且很难排查。

用法：
    python export_passbook.py
    python export_passbook.py --types 解压密码
    python export_passbook.py --qq-store <累积库.json> --baseline <基线库.json> \\
        --out <密码本输出目录>
"""
import argparse
import json
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

DEFAULT_QQ_STORE = os.path.join(localcfg.path('archive_link_dir'), '_store.json')
DEFAULT_BASELINE = localcfg.path('organizer_baseline')
DEFAULT_OUT = localcfg.path('unpack_passwords_dir')
DEFAULT_NAME = '20_QQ聊天链接解压码.txt'

ALL_TYPES = ('解压密码', '网盘提取码', '网盘访问码')
TYPE_PRIORITY = {'解压密码': 0, '网盘提取码': 1, '网盘访问码': 2}
TYPE_NOTE = {
    '解压密码': '归档用解压/提取密码，优先尝试',
    '网盘提取码': '网盘分享提取码',
    '网盘访问码': '网盘链接 ?pwd= 分享访问码',
}


def _read_passwords(path):
    """读一个 store json 的 passwords 数组。

    返回 (记录列表, 错误说明)：
    * 正常          -> (records, '')
    * 文件不存在    -> ([], '文件不存在：%s')
    * 文件存在但坏了 -> ([], '读取 %s 失败：%s')

    **任何非空错误说明都必须让调用方以非 0 退出码收场** —— 静默当成
    「0 条密码」会写出半截密码本，批量解压器以为「这批压缩包没密码」，
    是最难排查的一种失败。
    """
    if not path:
        return [], '未指定库文件路径'
    if not os.path.exists(path):
        return [], '文件不存在：%s' % path
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (ValueError, OSError) as exc:
        return [], '读取 %s 失败：%s' % (path, exc)
    if not isinstance(data, dict):
        return [], '%s 顶层不是对象（不是合法的 store json）' % path
    # 「这文件到底是不是 store」这一级也要查：顶层是 dict、但没有 links/passwords
    # 字段，说明用户把 --qq-store 指错了文件、或某个工具生成了同名但内容不对的
    # json。不查这一级的话，密码本会**少一半**却仍然「成功」退出 0 ——
    # 下游批量解压器以为「这批压缩包就是没密码」，是最难排查的一种失败。
    # （与 tools/qq_links.py 的 load_store 同一套判定。）
    if 'passwords' not in data and 'links' not in data:
        return [], '%s 不是累积库（缺 links/passwords 字段）' % path
    pw = data.get('passwords', [])
    if not isinstance(pw, list):
        return [], '%s 的 passwords 字段不是数组' % path
    return pw, ''


def _parse_types(raw):
    """把 --types 的逗号串解析成列表；空则回退为全部类型。"""
    types = [t.strip() for t in (raw or '').split(',') if t.strip()]
    return types if types else list(ALL_TYPES)


def _to_int(value, default=1):
    """安全转整数，用于 count 字段。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _merge_passwords(records):
    """按 pw 合并去重，返回 pw -> 合并后记录的字典。"""
    merged = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        pw = str(rec.get('pw', ''))
        typ = str(rec.get('type', ''))
        count = _to_int(rec.get('count', 1))
        src = rec.get('src', [])
        if not isinstance(src, list):
            src = [] if src is None else [src]

        if pw not in merged:
            merged[pw] = {'pw': pw, 'type': typ, 'count': count, 'src': []}
        cur = merged[pw]
        # 类型取优先级最高者（数字越小越优先）
        if TYPE_PRIORITY.get(typ, 9) < TYPE_PRIORITY.get(cur['type'], 9):
            cur['type'] = typ
        # count 取最大
        if count > cur['count']:
            cur['count'] = count
        # src 取并集（保序去重）
        for s in src:
            s = str(s)
            if s and s not in cur['src']:
                cur['src'].append(s)
    return merged


def main(argv=None):
    ap = argparse.ArgumentParser(description='生成解压密码本（纯文本，供批量解压器自动识别）')
    ap.add_argument('--qq-store', default=DEFAULT_QQ_STORE,
                    help='QQ 累积库 json（默认 %s）' % DEFAULT_QQ_STORE)
    ap.add_argument('--baseline', default=DEFAULT_BASELINE,
                    help='organizer 基线库 json（默认 %s）' % DEFAULT_BASELINE)
    ap.add_argument('--out', default=DEFAULT_OUT, help='输出目录（默认 %s）' % DEFAULT_OUT)
    ap.add_argument('--name', default=DEFAULT_NAME, help='输出文件名（默认 %s）' % DEFAULT_NAME)
    ap.add_argument('--types', default=','.join(ALL_TYPES),
                    help='逗号分隔的密码类型，默认三种全要')
    args = ap.parse_args(argv)

    types_wanted = _parse_types(args.types)

    print('[export_passbook] 开始生成解压密码本', flush=True)
    qq_recs, qq_err = _read_passwords(args.qq_store)
    base_recs, base_err = _read_passwords(args.baseline)

    # 库读不出来 = **失败**，绝不静默降级成「0 条密码」。
    #
    # 分三种情形：
    #   两个库都读不出来 -> 什么都不写，退出码 3（没有任何可用数据）
    #   只有 QQ 库读不出来 -> 写出「仅含 baseline 部分」的密码本，**退出码 4**
    #   只有 baseline 读不出来 -> 写出「仅含 QQ 库部分」的密码本，**退出码 4**
    # 部分结果会在**文件头**里写明（`#` 开头，批量解压器会当注释跳过），
    # 绝不会让用户以为「这就是完整的密码本」。
    failed = 0
    partial_note = ''
    if qq_err or base_err:
        failed = 1
        if qq_err and base_err:
            print('[export_passbook] 中止：两个库都读取失败', flush=True)
            print('  · %s' % qq_err, flush=True)
            print('  · %s' % base_err, flush=True)
            print('  没有任何文件被写入。', flush=True)
            print('  修复办法：把 <累积库>.bak 复制回 <累积库> 后重跑；', flush=True)
            print('            或用 --qq-store / --baseline 指向别的库文件。', flush=True)
            return 3
        if qq_err:
            partial_note = 'QQ 库读取失败，本次仅含 baseline 部分'
        else:
            partial_note = 'baseline 读取失败，本次仅含 QQ 库部分'
        print('[export_passbook] %s' % partial_note, flush=True)
        print('  · %s' % (qq_err or base_err), flush=True)
        print('  → 下面写出的密码本**不完整**，退出码非 0。', flush=True)

    print('  读取 qq-store : %s -> %d 条密码%s'
          % (args.qq_store, len(qq_recs), '（读取失败）' if qq_err else ''), flush=True)
    print('  读取 baseline : %s -> %d 条密码%s'
          % (args.baseline, len(base_recs), '（读取失败）' if base_err else ''), flush=True)

    raw_total = len(qq_recs) + len(base_recs)
    merged = _merge_passwords(qq_recs + base_recs)
    dedup_total = len(merged)
    all_counter = Counter(v['type'] for v in merged.values())

    want = set(types_wanted)
    filtered = [v for v in merged.values() if v['type'] in want]
    filtered.sort(key=lambda v: (TYPE_PRIORITY.get(v['type'], 9), -v['count'], v['pw']))

    os.makedirs(args.out, exist_ok=True)
    out_path = os.path.abspath(os.path.join(args.out, args.name))
    header = '# 由 QQ 聊天链接整理生成，共 %d 条密码（%s）' % (
        len(filtered), '/'.join(types_wanted))
    with open(out_path, 'w', encoding='utf-8', newline='\n') as f:
        if partial_note:
            # 不完整的结果必须在文件里自曝，别让下游当成完整密码本
            f.write('# [不完整] %s —— 请修好库之后重新生成\n' % partial_note)
        f.write(header + '\n')
        for v in filtered:
            f.write(v['pw'] + '\n')

    print('  去重前（两库原始合计）: %d 条' % raw_total, flush=True)
    print('  合并去重后: %d 条（去重减少 %d 条）' % (dedup_total, raw_total - dedup_total),
          flush=True)
    for t in ALL_TYPES:
        print('    %s: %d' % (t, all_counter.get(t, 0)), flush=True)
    print('  按类型过滤（%s）后写入: %d 条' % ('、'.join(types_wanted), len(filtered)),
          flush=True)
    print('  输出文件: %s' % out_path, flush=True)
    if not filtered:
        print('  ※ 写出了 0 条密码 —— 两个库里的 passwords 都是空的。', flush=True)
        print('    批量解压器会认为这批压缩包没密码，请确认是不是累积库还没建起来。',
              flush=True)
    if failed:
        print('  ※ 本次结果不完整（%s），退出码非 0。' % partial_note, flush=True)
    return 4 if failed else 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
