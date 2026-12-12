# -*- coding: utf-8 -*-
r"""把本机的 .cmd / .bat 统一成「GBK 无 BOM + CRLF」。

为什么必须有这个工具
--------------------
本机控制台代码页是 936（ACP/OEMCP 都是 936），所以 **编码不是问题，换行才是**：

cmd.exe 的批处理解析器遇到「裸 LF」（只有 \\n、没有 \\r）会错位——
连 `echo` 前缀都会被丢掉，把 `echo 抓取 QQ 数据库密钥...` 里的「抓取」
当成命令去执行，于是满屏 `'抓取' 不是内部或外部命令`，看起来像乱码。

实测对照：同一份内容
    裸 LF  → 一屏报错，完全不可用
    CRLF   → 输出完全正常
而编辑器（含直接写文件的工具）默认落 LF，所以「写完 .cmd 看着没错，
双击就炸」是本机反复踩的坑。落盘后必须过本工具。

用法
----
    python fix_cmd_encoding.py                        # 干跑：扫描并报告问题清单
    python fix_cmd_encoding.py --fix                  # 真修（只修问题文件）
    python fix_cmd_encoding.py --check                # 只校验，有问题退出码 1（发布前门禁）

    # 一次扫多个根目录（--root 可重复）
    python fix_cmd_encoding.py --check --root "D:\\media-extract" --root "D:\\image-sorter"

    # 显式排除（--exclude 可重复，路径前缀匹配）
    python fix_cmd_encoding.py --root "D:\\media-extract" \\
        --exclude "D:\\media-extract\\_tmp"

修复逻辑（保守，绝不猜编码）
--------------------------
    1. 按 GBK 严格解码；解不开 → 跳过并报「非 GBK，需人工确认」
       （绝不用 errors='replace' 硬转，那样会把文件彻底毁掉）
    2. 含 UTF-8/UTF-16 BOM → 跳过并报「含 BOM，需人工确认」
    3. 含 `chcp 65001` → 跳过并报「需人工确认」（GBK 文件里切 UTF-8 必然乱码，
       但改哪一行属于业务决定，交给人工）
    4. 通过以上检查的：先把 CRLF/CR 统一成 LF，再把 LF 统一成 CRLF，
       以 GBK 无 BOM 写回（字节级写入，不经过任何换行转换）
    5. 修前自动备份到 <项目根>\\_tmp\\cmd_backup\\<时间戳>\\<盘内相对路径>

默认跳过目录（按名字）：.git / __pycache__ / node_modules / venv / .venv /
    _tmp / cmd_backup / github-backup / .idea / .vscode
再额外默认按路径排除：<项目根>\\_tmp（测试夹工地）
另有 --exclude 可继续追加。
注意：只跳过**子目录**，所以显式 `--root <项目根>\_tmp` 时仍会扫它。
"""
import argparse
import os
import shutil
import sys
import time

#: 项目根目录（本文件在 tools/ 下，上一级就是根）；根随包走，不写死盘符。
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_ROOT = PROJECT_ROOT
BACKUP_ROOT = os.path.join(PROJECT_ROOT, '_tmp', 'cmd_backup')
EXTS = ('.cmd', '.bat')

# 按目录名剪枝
SKIP_DIRS = {
    '.git', '__pycache__', 'node_modules', 'venv', '.venv',
    '_tmp', 'cmd_backup', 'github-backup', '.idea', '.vscode',
}
# 按路径剪枝（默认就排除测试夹工地）
DEFAULT_EXCLUDES = (
    os.path.join(PROJECT_ROOT, '_tmp'),
)
UTF8_BOM = b'\xef\xbb\xbf'
UTF16_BOMS = (b'\xff\xfe', b'\xfe\xff')


# --------------------------------------------------------------------------- #
# 路径工具
# --------------------------------------------------------------------------- #
def norm(p):
    """统一成小写、去尾反斜杠的绝对路径，便于前缀比较。"""
    return os.path.abspath(p).lower().rstrip('\\')


def is_under(path, base):
    """path 是否等于 base 或在其之下。"""
    p, b = norm(path), norm(base)
    return p == b or p.startswith(b + '\\')


def in_excludes(path, excludes):
    """path 是否命中任一被排除的目录。"""
    for e in excludes:
        if e and is_under(path, e):
            return True
    return False


# --------------------------------------------------------------------------- #
# 单文件分析
# --------------------------------------------------------------------------- #
def is_utf16_bom(data):
    """是否带 UTF-16 BOM。"""
    return data[:2] in UTF16_BOMS


def analyze(path):
    """检查一个文件的编码/换行状况，返回 dict。"""
    with open(path, 'rb') as f:
        data = f.read()
    lf = data.count(b'\n')
    crlf = data.count(b'\r\n')
    cr = data.count(b'\r')
    has_bom = data[:3] == UTF8_BOM or is_utf16_bom(data)
    try:
        data.decode('gbk')
        gbk_ok = True
    except UnicodeDecodeError:
        gbk_ok = False
    return {
        'path': path,
        'size': len(data),
        'bom': has_bom,
        'bare_lf': lf - crlf,          # 裸 LF：没有 \r 跟着的 \n
        'lone_cr': cr - crlf,          # 裸 CR：老 Mac 风格
        'gbk_ok': gbk_ok,
        'chcp65001': b'chcp 65001' in data.lower(),
        'crlf': crlf,
        'lf': lf,
    }


def problems_of(info):
    """返回问题描述列表；空列表表示这个文件已经合规。"""
    out = []
    if info['bom']:
        out.append('含 BOM')
    if info['bare_lf']:
        out.append('裸LF %d' % info['bare_lf'])
    if info['lone_cr']:
        out.append('裸CR %d' % info['lone_cr'])
    if not info['gbk_ok']:
        out.append('非 GBK')
    if info['chcp65001']:
        out.append('含 chcp 65001')
    return out


def iter_targets(root, excludes=()):
    """递归找出 root 下所有 .cmd/.bat（按名字与 --exclude 剪枝）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        kept = []
        for d in sorted(dirnames):
            if d.lower() in SKIP_DIRS:
                continue
            full = os.path.join(dirpath, d)
            if in_excludes(full, excludes):
                continue
            kept.append(d)
        dirnames[:] = kept
        for name in sorted(filenames):
            if not name.lower().endswith(EXTS):
                continue
            full = os.path.join(dirpath, name)
            if in_excludes(full, excludes):
                continue
            yield full


def scan(root, excludes=()):
    """扫描一个根目录，返回 (infos, 读不了的文件列表)。"""
    infos, bad_read = [], []
    for p in iter_targets(root, excludes):
        try:
            infos.append(analyze(p))
        except OSError as exc:
            bad_read.append((p, str(exc)))
    return infos, bad_read


# --------------------------------------------------------------------------- #
# 备份与修复
# --------------------------------------------------------------------------- #
def backup(path, stamp):
    """把原文件复制到 _tmp\\cmd_backup\\<stamp>\\<盘内相对路径>，返回备份路径。"""
    drive = os.path.splitdrive(os.path.abspath(path))[0] + '\\'
    rel = os.path.relpath(os.path.abspath(path), drive)
    dst = os.path.join(BACKUP_ROOT, stamp, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(path, dst)
    return dst


def fix_one(info, stamp, do_backup=True):
    """修复一个文件；返回 (ok, 说明)。"""
    if not info['gbk_ok']:
        return False, '非 GBK，需人工确认（未改动）'
    if info['bom']:
        return False, '含 BOM，需人工确认（未改动）'
    if info['chcp65001']:
        return False, '含 chcp 65001，需人工确认（未改动）'

    path = info['path']
    with open(path, 'rb') as f:
        data = f.read()
    text = data.decode('gbk')
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    new_data = normalized.replace('\n', '\r\n').encode('gbk')

    bpath = ''
    if do_backup:
        bpath = backup(path, stamp)
    with open(path, 'wb') as f:          # 字节级写入，不经任何换行转换
        f.write(new_data)
    msg = '修复前裸LF %d → 修复后 0' % info['bare_lf']
    if bpath:
        msg += '（备份 %s）' % bpath
    return True, msg


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def print_table(rows, root):
    """打印扫描结果表。"""
    if not rows:
        print('  （无）')
        return
    print('  %5s %5s %5s %5s %-9s %s'
          % ('裸LF', '裸CR', 'BOM', 'GBK', 'chcp65001', '文件'))
    print('  ' + '-' * 96)
    for i in rows:
        print('  %5d %5d %5s %5s %-9s %s'
              % (i['bare_lf'], i['lone_cr'], '有' if i['bom'] else '-',
                 'OK' if i['gbk_ok'] else 'FAIL',
                 '有' if i['chcp65001'] else '-',
                 os.path.relpath(i['path'], root)))


def report_for_root(root, infos, bad_read, show_good):
    """打印一个根目录的扫描结果，返回问题文件列表。"""
    bad = [i for i in infos if problems_of(i)]
    good = [i for i in infos if not problems_of(i)]
    print('\n--- %s' % root)
    print('    共 %d 个 .cmd/.bat：合规 %d，有问题 %d' % (len(infos), len(good), len(bad)))
    if bad_read:
        for p, err in bad_read:
            print('    [读不了] %s —— %s' % (p, err))
    if bad:
        print('\n  [问题文件]')
        print_table(bad, root)
        print('\n  逐条问题：')
        for i in bad:
            print('    %-58s %s' % (os.path.relpath(i['path'], root),
                                    '、'.join(problems_of(i))))
    if good and show_good:
        print('\n  [合规文件]')
        print_table(good, root)
    return bad


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(
        description='把 .cmd/.bat 统一成 GBK 无 BOM + CRLF'
                    '（本机 cmd.exe 遇裸 LF 会丢 echo 前缀并报「不是内部或外部命令」）')
    ap.add_argument('--root', action='append', default=None, metavar='DIR',
                    help='扫描根目录，可重复指定（默认 %s）' % DEFAULT_ROOT)
    ap.add_argument('--exclude', action='append', default=None, metavar='DIR',
                    help='额外排除的目录（前缀匹配），可重复指定')
    ap.add_argument('--fix', action='store_true', help='真修（只修问题文件，修前自动备份）')
    ap.add_argument('--check', action='store_true', help='只校验，有问题退出码 1')
    ap.add_argument('--no-backup', action='store_true', help='不备份（不建议）')
    args = ap.parse_args(argv)

    roots = args.root or [DEFAULT_ROOT]
    roots = [os.path.abspath(r) for r in roots]
    # 去重（默认排除项与 --exclude 可能重复）
    excludes = []
    _seen = set()
    for e in list(DEFAULT_EXCLUDES) + list(args.exclude or []):
        k = norm(e)
        if k not in _seen:
            _seen.add(k)
            excludes.append(e)

    print('=' * 100)
    print('  .cmd/.bat 编码与换行检查')
    print('  规则: GBK 无 BOM + 全 CRLF')
    print('        （本机 cmd.exe 遇裸 LF 会吞掉 echo 前缀，报「不是内部或外部命令」）')
    for r in roots:
        print('  根目录: %s' % r)
    for e in excludes:
        print('  已排除: %s' % e)
    print('=' * 100)

    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        for r in missing:
            print('根目录不存在：%s' % r)
        return 2
    roots = [r for r in roots if os.path.isdir(r)]

    # 如果某个 --root 本身就在排除目录之内（例如显式 --root D:\media-extract\_tmp），
    # 说明用户明确要求扫它，那就针对这个 root 撤掉「祖先级」排除，
    # 否则文件级 in_excludes 会把它自己也滤掉，扫出 0 个文件。
    excl_by_root = {}
    for r in roots:
        excl_by_root[r] = [e for e in excludes if not is_under(r, e)]

    all_infos = {}
    all_bad = {}
    bad_read_all = {}
    for r in roots:
        infos, bad_read = scan(r, excl_by_root[r])
        all_infos[r] = infos
        bad_read_all[r] = bad_read
        all_bad[r] = report_for_root(r, infos, bad_read, show_good=not args.check)

    total = sum(len(v) for v in all_infos.values())
    n_bad = sum(len(v) for v in all_bad.values())
    print('\n合计：扫描 %d 个文件，合规 %d 个，有问题 %d 个'
          % (total, total - n_bad, n_bad))

    if not args.fix:
        if n_bad and not args.check:
            print('\n[干跑] 未改动任何文件。加 --fix 真正修复（修前自动备份）。')
        if args.check:
            print('\n[校验结论] %s'
                  % ('通过' if not n_bad else '不通过（%d 个文件有问题）' % n_bad))
            return 0 if not n_bad else 1
        return 0

    # ---------- 修复 ----------
    stamp = time.strftime('%Y%m%d_%H%M%S')
    print('\n[修复] 备份目录: %s\\%s' % (BACKUP_ROOT, stamp))
    ok_n = skip_n = 0
    for r in roots:
        if not all_bad[r]:
            continue
        print('\n--- %s' % r)
        for i in all_bad[r]:
            try:
                ok, msg = fix_one(i, stamp, do_backup=not args.no_backup)
            except OSError as exc:
                ok, msg = False, '写入失败：%s' % exc
            rel = os.path.relpath(i['path'], r)
            if ok:
                ok_n += 1
                print('  已修 %-52s %s' % (rel, msg))
            else:
                skip_n += 1
                print('  跳过 %-52s %s' % (rel, msg))

    # ---------- 修完复验 ----------
    print('\n[复验] 重新扫描')
    left_bad = 0
    for r in roots:
        infos2, _ = scan(r, excl_by_root[r])
        bad2 = [i for i in infos2 if problems_of(i)]
        left_bad += len(bad2)
        print('  %-46s 共 %2d 个，合规 %2d，仍有问题 %d'
              % (r, len(infos2), len(infos2) - len(bad2), len(bad2)))
        for i in bad2:
            print('    %-52s %s' % (os.path.relpath(i['path'], r),
                                    '、'.join(problems_of(i))))

    print('\n[结论] 已修 %d 个，跳过 %d 个（需人工），剩余问题 %d 个'
          % (ok_n, skip_n, left_bad))
    return 0 if not left_bad else 1


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main(sys.argv[1:]))
