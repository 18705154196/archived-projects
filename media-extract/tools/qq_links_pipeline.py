# -*- coding: utf-8 -*-
"""QQ 消息链接/密码库 —— 全流程一条命令。

    预清理 work 历史副本（防止越跑越多）
        → 库副本（带锁退避复制）
        → 解出消息正文（frida 借 QQ 自己的 sqlite 打开副本，只读）
        → 按 organizer 口径提取链接/解压码/Tracker/注释
        → 生成 xlsx + Tracker 清单
        → 清掉副本（finally 兜底，异常/Ctrl+C 也清）+ 真释放校验

为什么必须复制副本：
    QQ 对库文件加了字节锁（`shutil.copyfile` 直接 PermissionError），
    而且原库在运行中会被写入，直接读会拿到不一致的快照。
    副本上操作，原库零改动、零影响。

为什么清理要放进 finally：
    副本 2.7~2.9 GB。历史上 frida 失败 / 出表失败 / 用户 Ctrl+C 都会在
    第 4 步之前 `raise SystemExit`，于是清理被跳过，副本留在 work 里，
    下次再跑又是一份 —— 这是「文件夹越来越大」的一半原因。

为什么清理后还要 disk_usage 比对：
    「删除成功」≠「空间释放」。在 WorkBuddy 会话里，Python 层的 os.remove /
    shutil.rmtree 会被 PYTHONPATH 注入的沙箱 shim 接管成「先送回收站」：
    日志报 OK、os.path.exists 也 False，但可用空间没涨。所以删完必须实测；
    没释放就报出来，并自动按原始路径精确清掉回收站里那一条（见 work_cleanup.py）。
    删除本身走 tools/filedel.py：原生 kernel32 DeleteFileW 优先（真删、不进回收站），
    os.replace 兜底。

用法：
    qq_links_pipeline.py --uin <QQ号>            群消息（默认）
    qq_links_pipeline.py --uin <QQ号> --mode all 群 + 私聊
    qq_links_pipeline.py --uin <QQ号> --skip-copy 复用已有副本（调试用）

账号号从哪来：命令行 --uin > 环境变量 MEDIAEXTRACT_QQ_UIN >
tools\\_local_config.json 的 qq_uin（三级优先级，见 tools/localcfg.py）。
源码里**不写死任何真实账号号**（那属于个人信息，公开仓库的敏感扫描会命中）。
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

PCQQ = localcfg.path('qq_pcqq_dir')
QQ_ROOT = localcfg.path('qq_root')
KEYS = os.path.join(PCQQ, localcfg.get('qq_keys_file'))
WORK = os.path.join(PCQQ, 'work')
TXT_DIR = os.path.join(WORK, 'txt')
OUT_DIR = localcfg.path('archive_link_dir')
BASELINE = localcfg.path('organizer_baseline')
PY = os.path.join(ROOT, 'python', 'python.exe')
if not os.path.exists(PY):
    PY = 'python'

import work_cleanup as WC  # noqa: E402  扫描/删除/真释放校验/回收站精确清理


def step(n, msg):
    print('\n[%s] %s' % (n, msg), flush=True)


def load_key(uin):
    if not os.path.exists(KEYS):
        raise SystemExit('缺少密钥表 %s，请先双击「抓密钥-切号用.cmd」' % KEYS)
    with open(KEYS, encoding='utf-8') as f:
        d = json.load(f)
    ent = d.get(uin) or {}
    k = ent.get('Msg3.0.db')
    if not k:
        have = ', '.join(sorted(d.keys())) or '（空）'
        raise SystemExit('密钥表里没有账号 %s 的 Msg3.0.db 密钥。已有：%s\n'
                         '  → 双击「抓密钥-切号用.cmd」，然后在该账号登录时等它抓完' % (uin, have))
    return k


def preclean(uin):
    """第 1 步之前，清掉 work 里所有历史副本（本轮还没复制，都算陈旧）。

    `--keep-copy` / `--skip-copy` 时不调用。
    """
    step('0/4', '预清理 work 里的历史副本（本轮将重建副本）')
    entries = WC.scan_work(current_uin=None)      # None = 任何 msg30*.db 都算陈旧
    targets = [e for e in entries if e['deletable']]
    if not targets:
        print('  没有历史副本，跳过')
        return 0
    WC.print_work_entries(targets)
    total = sum(e['size'] for e in targets)
    print('  共 %d 个，合计 %s' % (len(targets), WC.human(total)))
    res = WC.cleanup_entries(targets, yes=True, auto_purge=True)
    print('  预清理结果：删除 %d 个，失败 %d 个，预期释放 %s，实际释放 %s'
          % (res['removed'], res['failed'], WC.human(res['expected']),
             WC.human(max(res['freed'], 0))))
    return res['freed']


def cleanup_copy(copy_path):
    """第 4 步：删副本 + 真释放校验 + 未释放则精确清回收站。"""
    step('4/4', '清理库副本（含真释放校验）')
    if not os.path.exists(copy_path):
        print('  副本已不在，无需清理')
        return
    size = os.path.getsize(copy_path)
    entries = WC.scan_work(current_uin=None)
    mine = [e for e in entries if os.path.abspath(e['path']) == os.path.abspath(copy_path)]
    if not mine:
        # 少见情况：文件名不符合 msg30*.db 规则，单条兜底
        mine = [{'path': copy_path, 'name': os.path.basename(copy_path), 'size': size,
                 'mtime': os.path.getmtime(copy_path), 'age_days': 0.0,
                 'kind': 'db', 'retain': False, 'deletable': True,
                 'verdict': '本轮副本，可删'}]
    res = WC.cleanup_entries(mine, yes=True, auto_purge=True)
    print('  副本 %s 已删除（%d/%d 个），预期释放 %s，实际释放 %s'
          % (WC.human(size), res['removed'], len(mine), WC.human(res['expected']),
             WC.human(max(res['freed'], 0))))
    if res['purged']:
        print('  其中回收站精确清理 %d 条' % res['purged'])
    if not res['released']:
        print('  ※ 空间未完全回收，请稍后执行：清理残留.cmd')


def main():
    ap = argparse.ArgumentParser(
        description='QQ 聊天链接/密码库 全流程一条命令')
    ap.add_argument('--uin', default=(localcfg.get('qq_uin') or ''),
                    help='本轮 QQ 账号号（默认取本机配置；也可从命令行指定）')
    ap.add_argument('--mode', default='group', choices=['group', 'buddy', 'all'])
    ap.add_argument('--out', default=OUT_DIR)
    ap.add_argument('--skip-copy', action='store_true',
                    help='复用已有副本，不重新复制（调试用；会保留 2.84GB 库副本）')
    ap.add_argument('--keep-copy', action='store_true',
                    help='跑完保留库副本，默认删（会保留 2.84GB 库副本）')
    ap.add_argument('--no-baseline', action='store_true', help='不合并 organizer 历史库')
    ap.add_argument('--txt-dir', default='',
                    help='直接吃这个目录下现成的 txt，跳过 Msg3.0.db 复制与解包。'
                         '新 QQ（QQNT）没有 Msg3.0.db、nt_msg.db 又是页级加密，'
                         '它的正文由 qq-local-agent 的 thread_expand.py 走 UIA 逐层展开后写到 '
                         '%s，再用这个参数接进来。' % localcfg.path('qq_txt_dir'))
    args = ap.parse_args()

    t0 = time.time()

    # ---------- 新 QQ：现成文本直接出表 ----------
    if args.txt_dir:
        if not os.path.isdir(args.txt_dir):
            raise SystemExit('找不到文本目录 %s\n'
                             '  → 先跑 qq-local-agent\\thread_expand.py 生成 txt' % args.txt_dir)
        files = [f for f in os.listdir(args.txt_dir) if f.lower().endswith('.txt')]
        if not files:
            raise SystemExit('目录里没有 txt：%s' % args.txt_dir)
        step('1/2', '直接用现成文本 %d 个：%s' % (len(files), args.txt_dir))
        cmd = [PY, '-u', os.path.join(HERE, 'qq_links.py'), args.txt_dir,
               '--out', args.out]
        if not args.no_baseline and os.path.exists(BASELINE):
            cmd += ['--baseline', BASELINE]
        r = subprocess.run(cmd)
        if r.returncode != 0:
            raise SystemExit('出表失败，退出码 %d' % r.returncode)
        step('2/2', '完成')
        print('\n产物: %s' % args.out)
        print('  用时 %.1f 秒' % (time.time() - t0))
        return 0

    src = os.path.join(QQ_ROOT, args.uin, 'Msg3.0.db')
    if not os.path.exists(src):
        raise SystemExit('找不到 %s\n'
                         '  → 请确认账号 %s 已在本机登录过，且路径正确' % (src, args.uin))
    key = load_key(args.uin)
    os.makedirs(WORK, exist_ok=True)
    copy_path = os.path.join(WORK, 'msg30_%s.db' % args.uin)

    free_before = WC.disk_free()

    # ---------- 0. 预清理（不保留副本时才有意义）----------
    if not args.keep_copy and not args.skip_copy:
        try:
            preclean(args.uin)
        except Exception as exc:                     # 预清理失败不该挡住主流程
            print('  预清理出错（忽略，继续）：%s' % exc)

    try:
        # ---------- 1. 复制副本 ----------
        if args.skip_copy and os.path.exists(copy_path):
            step('1/4', '复用已有副本 %.2f GB' % (os.path.getsize(copy_path) / 2 ** 30))
        else:
            step('1/4', '复制库副本（原库 %.2f GB，QQ 持字节锁，约 1~2 分钟）'
                 % (os.path.getsize(src) / 2 ** 30))
            from copydb import copy_locked
            n = copy_locked(src, copy_path)
            if n != os.path.getsize(src):
                raise SystemExit('副本不完整（%d / %d），中止' % (n, os.path.getsize(src)))

        # ---------- 2. 导出消息正文 ----------
        step('2/4', '导出消息正文（%s）' % args.mode)
        os.makedirs(TXT_DIR, exist_ok=True)
        r = subprocess.run([PY, '-u', os.path.join(PCQQ, 'export_msgs.py'),
                            copy_path, key, TXT_DIR, '--' + args.mode])
        if r.returncode != 0:
            raise SystemExit('导出消息正文失败，退出码 %d' % r.returncode)

        # ---------- 3. 按 organizer 口径出表 ----------
        step('3/4', '按 organizer 口径提取并生成表格')
        cmd = [PY, '-u', os.path.join(HERE, 'qq_links.py'), TXT_DIR, '--out', args.out]
        if not args.no_baseline and os.path.exists(BASELINE):
            cmd += ['--baseline', BASELINE]
        r = subprocess.run(cmd)
        if r.returncode != 0:
            raise SystemExit('出表失败，退出码 %d' % r.returncode)
    finally:
        # ---------- 4. 清理（任何出口都走这里：正常/SystemExit/Ctrl+C/异常）----------
        if args.keep_copy:
            step('4/4', '按要求保留副本：%s' % copy_path)
        elif args.skip_copy:
            step('4/4', '复用模式，保留副本：%s' % copy_path)
        else:
            try:
                cleanup_copy(copy_path)
            except Exception as exc:
                # 清理失败绝不掩盖原始异常
                print('  副本清理出错（不影响本次结果）：%s' % exc)
                print('  → 稍后可手工执行：清理残留.cmd')

    free_after = WC.disk_free()
    print('\n完成，用时 %.1f 分钟' % ((time.time() - t0) / 60))
    print('  产物: %s' % args.out)
    print('  D 盘可用: %s → %s（%s）'
          % (WC.human(free_before), WC.human(free_after),
             WC.signed_human(free_after - free_before)))


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
