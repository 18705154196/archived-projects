# -*- coding: utf-8 -*-
"""归档前门禁：检查要进 GitHub 仓库的文件是否合规，并输出归档白名单。

为什么需要它
------------
这个项目要放进公开仓库，必须先把「能进」和「不能进」分清楚，并且有机器可查：
* **禁入**的东西一旦进了仓库，再想删干净就很麻烦（历史里还在）；
* 敏感扫描一旦硬命中，仓库会被标记甚至下架。

本工具做三件事：
1. **白名单存在性** —— 列出可以归档的文件，逐个确认真的在；
2. **编译/语法** —— 所有 .py 能编译（少一个 import 错误在整合包里很难查）；
3. **敏感扫描** —— 扫 9~11 位数字串、账号语义、密钥真值赋值、URL 样本。

用法:
    python tools\\archive_gate.py            # 跑门禁，有问题退出码 1
    python tools\\archive_gate.py --list     # 只打印可归档白名单（给打包脚本用）
    python tools\\archive_gate.py --json     # 输出 JSON（给 CI / 打包脚本用）

退出码: 0 = 全过；1 = 有问题（看输出里标 <<< 的行）
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# 可归档白名单（相对项目根，'/' 表示子目录）
#
# 判定标准：源码/文档/配置模板，不含任何凭据、账号号、聊天内容、私钥、
#           本机绝对路径清单、聊天库导出物。
# --------------------------------------------------------------------------- #
ARCHIVE_WHITELIST = [
    # ---- 入口与文档 ----
    '_build_zip.py',
    'cli.py',
    'redecide.py',
    'webui.py',
    '使用说明.txt',
    '启动.cmd',
    '归档-出口审计.cmd',
    '归档-实体化.cmd',
    '归集-守护.cmd',
    '归集-执行.cmd',
    '归集-预演.cmd',
    '抓密钥-切号用.cmd',
    '清理残留.cmd',
    '统筹入口.cmd',
    '链接整理-新QQ.cmd',
    '链接整理-更新.cmd',
    'web/index.html',
    # ---- 核心库 ----
    'core/__init__.py',
    'core/dedupe.py',
    'core/delutil.py',
    'core/extract.py',
    'core/judge.py',
    'core/paths.py',
    'core/runner.py',
    'core/scanner.py',
    'core/store.py',
    'core/video.py',
    # ---- 工具链 ----
    'tools/archive_private.py',
    'tools/archive_gate.py',
    'tools/audit_hardlinks.py',
    'tools/audit_store.py',
    'tools/collect_local.py',
    'tools/export_passbook.py',
    'tools/export_stage.py',
    'tools/extract_hits.py',
    'tools/filedel.py',
    'tools/fix_cmd_encoding.py',
    'tools/localcfg.py',
    'tools/merge_archive.py',
    'tools/mem_probe.py',
    'tools/orchestrate.py',
    'tools/qq_links.py',
    'tools/qq_links_pipeline.py',
    'tools/retry_forever.py',
    'tools/rmfast.py',
    'tools/selftest_mediaextract.py',
    'tools/split_covers.py',
    'tools/work_cleanup.py',
    'tools/xlsxwriter_lite.py',
    # ---- 配置模板（**只含模板，不含真实值**）----
    'tools/_local_config.example.json',
]

#: 禁入清单（相对项目根的目录/文件，以及理由）。
#: 打包脚本应当把这些路径排除掉。
ARCHIVE_DENYLIST = [
    ('_pcqq/', 'QQ 消息库导出、账号密钥表 accounts_keys.json、'
               '密钥抓取脚本、好友分组清单、聊天日志'),
    ('_tmp/', '编排日志、临时件、QA 基线、备份；含本机路径与账号号'),
    ('data/', '判定库 index.db（82MB，含全盘命中文件的绝对路径）'),
    ('out/', '提取暂存区（命中文件的硬链接）'),
    ('logs/', '运行日志（含本机路径）'),
    ('命中清单-20261030.csv', '30352 行命中清单，含全盘文件绝对路径与判定分数'),
    ('tools/_local_config.json', '本机私有配置，含真实 QQ 号与本机路径 —— '
                                  '仅留 example 模板进仓库'),
    ('__pycache__/', 'Python 字节码缓存（应加进 .gitignore，不入库）'),
]

#: 数字串白名单：已知的技术常量，非账号语义。
ALLOW_DIGITS = {
    '11644473600',        # FILETIME 纪元偏移（work_cleanup.py）
}

SKIP_DIRS = {'_pcqq', '_tmp', 'data', 'out', 'logs', 'python', 'models', 'bin',
             '__pycache__', '.git'}

NUM = re.compile(r'(?<![0-9])[0-9]{9,11}(?![0-9])')
ASSIGN = re.compile(
    r'(?i)\b(pass(word|wd)?|pwd|token|secret|api[_-]?key|private[_-]?key|'
    r'account[_-]?key|sid|uin|qq[_-]?uin)\b\s*[=:]\s*[\'"][^\'"]{3,}[\'"]')
URL = re.compile(r'(?<![A-Za-z0-9])(https?://[^\s\'"<>）)]{8,})')


def _read(rel):
    """读白名单文件内容（.cmd/.txt 走 GBK，其余 UTF-8）。"""
    path = os.path.join(ROOT, rel.replace('/', os.sep))
    raw = open(path, 'rb').read()
    enc = 'gbk' if (rel.endswith('.cmd') or rel.endswith('.txt')) else 'utf-8'
    try:
        return raw.decode(enc)
    except UnicodeDecodeError:
        return raw.decode('utf-8', 'replace')


def check_whitelist():
    """白名单存在性；返回问题列表。"""
    problems = []
    for rel in ARCHIVE_WHITELIST:
        path = os.path.join(ROOT, rel.replace('/', os.sep))
        if not os.path.exists(path):
            problems.append('白名单文件不存在: %s' % rel)
    return problems


def check_compile():
    """所有 .py 能否编译；返回问题列表。"""
    problems = []
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            if not f.endswith('.py'):
                continue
            path = os.path.join(dp, f)
            rel = os.path.relpath(path, ROOT)
            try:
                compile(open(path, encoding='utf-8').read(), path, 'exec')
            except SyntaxError as exc:
                problems.append('语法错误 %s 第 %s 行: %s' % (rel, exc.lineno, exc.msg))
    return problems


def check_sensitive():
    """敏感扫描；返回问题列表（每条都带文件与行号）。"""
    problems = []
    for rel in ARCHIVE_WHITELIST:
        path = os.path.join(ROOT, rel.replace('/', os.sep))
        if not os.path.exists(path):
            continue
        for i, line in enumerate(_read(rel).splitlines(), 1):
            for m in NUM.finditer(line):
                if m.group(0) in ALLOW_DIGITS:
                    continue
                problems.append('数字串 %s:%d  %s' % (rel, i, m.group(0)))
            for m in ASSIGN.finditer(line):
                problems.append('真值赋值 %s:%d  %s' % (rel, i, m.group(0)))
            for m in URL.finditer(line):
                u = m.group(1)
                if re.search(r'(?i)example\.(com|org|net)|localhost|127\.0\.0\.1|'
                             r'github\.com/|\.invalid|placeholder', u):
                    continue
                if 'schemas.openxmlformats.org' in u or 'schemas.microsoft.com' in u:
                    continue          # OOXML 官方命名空间常量
                if '{' in u or '}' in u:
                    continue          # 带占位符的 URL 模板
                problems.append('URL 样本 %s:%d  %s' % (rel, i, u[:100]))
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description='归档前门禁：白名单 + 语法 + 敏感扫描')
    ap.add_argument('--list', action='store_true', help='只打印可归档白名单')
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    args = ap.parse_args(argv)

    if args.list:
        for rel in ARCHIVE_WHITELIST:
            print(rel)
        return 0

    if args.json:
        out = {
            'whitelist': ARCHIVE_WHITELIST,
            'denylist': [{'path': p, 'reason': r} for p, r in ARCHIVE_DENYLIST],
            'problems': check_whitelist() + check_compile() + check_sensitive(),
        }
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if not out['problems'] else 1

    print('=' * 88)
    print('  归档前门禁')
    print('=' * 88)

    print('\n[1] 白名单存在性（%d 个文件）' % len(ARCHIVE_WHITELIST))
    p1 = check_whitelist()
    print('    %s' % ('全部在位' if not p1 else '缺 %d 个' % len(p1)))
    for x in p1:
        print('      <<< %s' % x)

    print('\n[2] 语法编译')
    p2 = check_compile()
    print('    %s' % ('全部通过' if not p2 else '有 %d 个文件编译不过' % len(p2)))
    for x in p2:
        print('      <<< %s' % x)

    print('\n[3] 敏感扫描（9~11 位数字串 / 真值赋值 / URL 样本）')
    p3 = check_sensitive()
    print('    硬命中: %d' % len(p3))
    for x in p3:
        print('      <<< %s' % x)

    print('\n[4] 禁入清单（打包时必须排除）')
    for path, reason in ARCHIVE_DENYLIST:
        print('    %-28s %s' % (path, reason))

    total = len(p1) + len(p2) + len(p3)
    print('\n' + '=' * 88)
    print('  结论：%s（问题 %d）' % ('通过' if total == 0 else '不通过', total))
    print('=' * 88)
    return 0 if total == 0 else 1


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main(sys.argv[1:]))
