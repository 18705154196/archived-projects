# -*- coding: utf-8 -*-
r"""QQ 聊天链接 -> organizer 出表 -> 解压码成密码本 -> 批量解压器：一条命令统筹编排。

默认流程（双击「统筹入口.cmd」即走这里）：
    1. 跑 qq_links_pipeline.py：
       预清理旧副本 -> 库副本 -> 解出消息正文（frida 只读）-> organizer 口径出表
       -> 清掉副本（finally 兜底 + 真释放校验）；
    2. 跑 export_passbook.py：
       从累积库（含 baseline）重新生成纯文本解压密码本，落到批量解压器的密码目录。

--passbook-only：
    只跑第 2 步，从已有累积库直接重生成密码本；不碰 QQ 库、不联网、不复制大文件。

每步输出都会同时追加到 `<项目根>\_tmp\orchestrate-last.log`（按次覆盖，
不会无限增长），失败时可直接把该文件发给维护者。

用法：
    python orchestrate.py                          # 全流程，范围 all
    python orchestrate.py --passbook-only          # 只重生成密码本
    python orchestrate.py --uin <QQ号> --mode group --skip-copy --no-baseline

账号号从哪来：命令行 --uin > 环境变量 MEDIAEXTRACT_QQ_UIN >
tools\\_local_config.json 的 qq_uin（三级优先级，见 tools/localcfg.py）。
源码里**不写死任何真实账号号**（那属于个人信息，公开仓库的敏感扫描会命中）。
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

# 优先用本项目自带的 Python；找不到就退回系统 python
PY = os.path.join(ROOT, 'python', 'python.exe')
if not os.path.exists(PY):
    PY = 'python'

PIPELINE = os.path.join(HERE, 'qq_links_pipeline.py')
PASSBOOK = os.path.join(HERE, 'export_passbook.py')

TMP_DIR = os.path.join(ROOT, '_tmp')
LOG_PATH = os.path.join(TMP_DIR, 'orchestrate-last.log')

import export_passbook as EP  # noqa: E402  默认参数单一来源，避免两处漂移
import work_cleanup as WC     # noqa: E402  work 残留统计 / 磁盘可用空间

# qq_links.py 出表的固定产物名（与 xlsxwriter_lite 输出一致）
LINK_XLSX = os.path.join(localcfg.path('archive_link_dir'), '链接去重与密码库.xlsx')

# 失败时的可操作提示（用户看得懂的那种）
FAIL_HINT = (
    '[下一步] 常见原因：①旧版 QQ 没启动/只开了新版 QQNT '
    '②Msg3.0.db 密钥过期（双击「抓密钥-切号用.cmd」重抓）'
    '③QQ 正在写库（重试一次）'
)

_log_opened = False


def log_write(text):
    """把一段文本追加到本轮日志（首次调用用 'w' 覆盖上一轮）。"""
    global _log_opened
    try:
        if not _log_opened:
            os.makedirs(TMP_DIR, exist_ok=True)
        mode = 'a' if _log_opened else 'w'
        with open(LOG_PATH, mode, encoding='utf-8', errors='replace') as f:
            f.write(text)
        _log_opened = True
    except OSError:
        # 日志写不进去不能影响主流程
        pass


def emit(line):
    """同时写屏和写日志。"""
    sys.stdout.write(line)
    sys.stdout.flush()
    log_write(line)


def run_step(title, cmd):
    """用本机捆绑 Python 跑一条命令，实时透传 stdout，非 0 退出码即中止。"""
    emit('\n[%s] %s\n' % (title, ' '.join(cmd)))
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            bufsize=1, text=True, encoding='utf-8', errors='replace',
                            env=env)
    for line in proc.stdout:
        emit(line)
    code = proc.wait()
    dt = time.time() - t0
    if code != 0:
        emit('\n[错误] %s 失败，退出码 %d，用时 %.1f 秒\n' % (title, code, dt))
        raise SystemExit(code)
    emit('[完成] %s 用时 %.1f 秒\n' % (title, dt))
    return dt


def print_fail_hint():
    """失败时打印可操作提示 + 日志路径。"""
    emit('\n' + FAIL_HINT + '\n')
    emit('日志：%s\n' % LOG_PATH)


def work_residue():
    """work 下还剩几个 msg30*.db 副本、共多少 MB。"""
    try:
        entries = WC.scan_work(current_uin=None)
    except Exception:
        return 0, 0
    dbs = [e for e in entries if e['kind'] in ('db', 'sidecar')]
    return len([e for e in dbs if e['kind'] == 'db']), sum(e['size'] for e in dbs)


def main(argv=None):
    ap = argparse.ArgumentParser(description='QQ 链接 -> 出表 -> 密码本 一条命令统筹编排')
    ap.add_argument('--uin', default=(localcfg.get('qq_uin') or ''),
                    help='本轮 QQ 账号号（默认取本机配置；也可从命令行给）')
    ap.add_argument('--mode', default='all', choices=['all', 'group', 'buddy'])
    ap.add_argument('--skip-copy', action='store_true', help='复用已有库副本（调试用）')
    ap.add_argument('--no-baseline', action='store_true', help='不合并 organizer 历史库')
    ap.add_argument('--passbook-only', action='store_true',
                    help='只从已有累积库重生成密码本，不碰 QQ 库')
    args = ap.parse_args(argv)

    t0 = time.time()
    times = {}
    free_before = WC.disk_free()
    log_write('=== orchestrate %s ===\nargv=%s\n%s 盘可用(开始) %s\n'
              % (time.strftime('%Y-%m-%d %H:%M:%S'), sys.argv,
                 WC.DRIVE.rstrip('\\'), WC.human(free_before)))

    code = 0
    try:
        if args.passbook_only:
            times['密码本(passbook)'] = run_step(
                '生成密码本(passbook-only)', [PY, '-u', PASSBOOK])
        else:
            cmd = [PY, '-u', PIPELINE, '--mode', args.mode]
            if args.uin:
                cmd += ['--uin', args.uin]
            if args.skip_copy:
                cmd.append('--skip-copy')
            if args.no_baseline:
                cmd.append('--no-baseline')
            times['出表(pipeline)'] = run_step('1/2 链接出表', cmd)
            times['密码本(passbook)'] = run_step('2/2 生成密码本', [PY, '-u', PASSBOOK])
    except SystemExit as exc:            # run_step 抛出的子步骤失败
        code = exc.code if isinstance(exc.code, int) else 1
        print_fail_hint()
    except KeyboardInterrupt:
        emit('\n[中断] 已取消（Ctrl+C）\n')
        code = 130
    except Exception as exc:             # 兜底，不让 traceback 糊住用户
        emit('\n[错误] 未预期异常：%s\n' % exc)
        print_fail_hint()
        code = 1

    # ---------- 结尾汇总 ----------
    free_after = WC.disk_free()
    n_db, db_bytes = work_residue()
    emit('\n=== 统筹%s ===\n' % ('完成' if code == 0 else '中断'))
    if code == 0:
        out_path = os.path.abspath(os.path.join(EP.DEFAULT_OUT, EP.DEFAULT_NAME))
        emit('  链接表产物: %s\n' % LINK_XLSX)
        emit('  密码本产物: %s\n' % out_path)
        for k, v in times.items():
            emit('  %s: %.1f 秒\n' % (k, v))
        emit('  总用时: %.1f 秒\n' % (time.time() - t0))
    emit('  磁盘占用变化: %s 盘可用 %s → %s（%s）\n'
         % (WC.DRIVE.rstrip('\\'), WC.human(free_before), WC.human(free_after),
            WC.signed_human(free_after - free_before)))
    emit('  work 残留: %d 个副本（%s）\n' % (n_db, WC.human(db_bytes)))
    if code != 0:
        emit('  日志：%s\n' % LOG_PATH)
    return code


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
