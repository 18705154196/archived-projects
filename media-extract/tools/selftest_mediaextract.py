# -*- coding: utf-8 -*-
"""media-extract 自检（最小回归用例，纯逻辑、离线、不碰 QQ 库、不写 F 盘）。

覆盖本轮三处改动 + 打包红线：

1. **删除语义**（tools/filedel.py）
   - 普通文件：目录项消失 **且** 空间真的释放
   - 硬链接：删一条 -> 另一端 nlink 2->1，空间**不该**释放
   - 目录树：整树删干净
   - 「已删除」与「空间已释放」是两个状态，输出里必须能区分
2. **累积库原子写 + 损坏恢复**（tools/qq_links.py）
   - 主库被写坏 -> 能从备份恢复，且不丢基线
   - 两个都坏 -> 中止，**不静默从零开始**
   - 原子写不留下 .tmp 半成品
3. **硬编码真实账号号**（tools/localcfg.py + 各工具）
   - 源码/脚本里不得出现真实 QQ 号
   - 账号号只能来自 环境变量 / _local_config.json / 占位符
4. **打包红线**（_build_zip.py）
   - ``_pcqq/`` 与 ``_local_config.json`` 绝不能进包
   - ``verify_zip()`` 命中红线必须 SystemExit

用法:
    python tools\\selftest_mediaextract.py
    python tools\\selftest_mediaextract.py -v      # 打印每条用例细节

退出码: 0 = 全过；1 = 有失败
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

import filedel            # noqa: E402
import localcfg           # noqa: E402
import qq_links            # noqa: E402

MB = 1024 * 1024
SANDBOX = os.path.join(ROOT, '_tmp', 'selftest_mediaextract')

_passed = 0
_failed = 0
_verbose = '-v' in sys.argv or '--verbose' in sys.argv


def check(name, cond, detail=''):
    """记一条用例结果。"""
    global _passed, _failed
    if cond:
        _passed += 1
        print('  [PASS] %s' % name)
    else:
        _failed += 1
        print('  [FAIL] %s%s' % (name, ('  —— ' + detail) if detail else ''))
    if _verbose and detail:
        print('         %s' % detail)
    return bool(cond)


def section(title):
    print('\n%s' % title)
    print('-' * 72)


def write_file(path, size_mb):
    """真实写入 size_mb MB（不 truncate，避免稀疏文件测不出空间）。"""
    chunk = b'\0' * MB
    with open(path, 'wb') as f:
        for _ in range(size_mb):
            f.write(chunk)
    return os.path.getsize(path)


def free_bytes(path):
    return shutil.disk_usage(path).free


# --------------------------------------------------------------------------- #
# 1. 删除语义
# --------------------------------------------------------------------------- #
def test_delete_semantics():
    section('【1】删除语义（tools/filedel.py）')
    os.makedirs(SANDBOX, exist_ok=True)

    # --- 1.1 普通文件：已删除 + 空间已释放 ---
    p = os.path.join(SANDBOX, 'plain.bin')
    write_file(p, 2)
    before = free_bytes(SANDBOX)
    res = filedel.unlink_file(p)
    time.sleep(0.2)
    after = free_bytes(SANDBOX)
    check('1.1 普通文件 status=deleted', res['status'] == 'deleted',
          'status=%s' % res['status'])
    check('1.1 普通文件 路径已消失', not os.path.exists(p))
    check('1.1 普通文件 空间已释放（实测 >= 1MB）', (after - before) >= MB,
          'delta=%+.2f MB, 报告 freed=%d' % ((after - before) / MB, res['freed']))
    check('1.1 两个状态是分开的：deleted 才带 freed', res['freed'] > 0,
          'freed=%d' % res['freed'])

    # --- 1.2 硬链接：删一条 -> 另一端 nlink 2->1，空间不释放 ---
    a = os.path.join(SANDBOX, 'hl_a.bin')
    b = os.path.join(SANDBOX, 'hl_b.bin')
    write_file(a, 2)
    try:
        os.link(a, b)
    except OSError as exc:
        check('1.2 建硬链接', False, str(exc))
        return
    nlink_before = os.stat(b).st_nlink
    before = free_bytes(SANDBOX)
    res = filedel.unlink_file(a)
    time.sleep(0.2)
    after = free_bytes(SANDBOX)
    nlink_after = os.stat(b).st_nlink
    check('1.2 硬链接 status=unlinked', res['status'] == 'unlinked',
          'status=%s' % res['status'])
    check('1.2 另一端 nlink %d->1' % nlink_before,
          nlink_before == 2 and nlink_after == 1,
          '%d -> %d' % (nlink_before, nlink_after))
    check('1.2 硬链接不该释放空间（freed=0）', res['freed'] == 0,
          'freed=%d' % res['freed'])
    check('1.2 另一份仍在', os.path.exists(b))
    filedel.unlink_file(b)

    # --- 1.3 目录树 ---
    d = os.path.join(SANDBOX, 'tree')
    os.makedirs(os.path.join(d, 'sub'), exist_ok=True)
    write_file(os.path.join(d, 'sub', 'x.bin'), 1)
    write_file(os.path.join(d, 'y.bin'), 1)
    before = free_bytes(SANDBOX)
    res = filedel.purge_dir(d)
    time.sleep(0.2)
    after = free_bytes(SANDBOX)
    check('1.3 目录树 删干净', not os.path.exists(d))
    check('1.3 目录树 failed=0', res['failed'] == 0, res['msg'])
    check('1.3 目录树 空间已释放（>= 1MB）', (after - before) >= MB,
          'delta=%+.2f MB' % ((after - before) / MB))

    # --- 1.4 不存在的文件 ---
    res = filedel.unlink_file(os.path.join(SANDBOX, 'nope.bin'))
    check('1.4 不存在的文件 status=missing（不抛异常）', res['status'] == 'missing',
          'status=%s' % res['status'])


# --------------------------------------------------------------------------- #
# 2. 累积库原子写 + 损坏恢复
# --------------------------------------------------------------------------- #
def test_store_atomic():
    section('【2】累积库原子写 + 损坏恢复（tools/qq_links.py）')
    box = os.path.join(SANDBOX, 'store')
    os.makedirs(box, exist_ok=True)
    store = os.path.join(box, '_store.json')

    good = {'version': 2, 'processed_files': [], 'links': [{'url': 'u1'}],
            'passwords': [{'pw': 'p1', 'type': '解压密码', 'count': 1, 'src': ['s']}],
            'deleted': [], 'nonlinks': []}

    # --- 2.1 原子写：不留 .tmp 半成品 ---
    qq_links.save_store(good, store)
    check('2.1 原子写后主库可解析', os.path.exists(store))
    with open(store, encoding='utf-8') as f:
        data = json.load(f)
    check('2.1 内容正确', len(data['links']) == 1 and len(data['passwords']) == 1)
    check('2.1 没留下 .tmp 半成品', not os.path.exists(store + '.tmp'))

    # --- 2.1b 第二次写：.bak 存的是**上一版**（不是这一版）---
    newer = dict(good)
    newer['links'] = [{'url': 'u1'}, {'url': 'u2'}]
    qq_links.save_store(newer, store)
    check('2.1b 自动生成 .bak 滚动备份', os.path.exists(store + '.bak'))
    with open(store + '.bak', encoding='utf-8') as f:
        bak_data = json.load(f)
    with open(store, encoding='utf-8') as f:
        main_data = json.load(f)
    check('2.1b .bak 存的是上一版（links=1），主库是新版本（links=2）',
          len(bak_data['links']) == 1 and len(main_data['links']) == 2,
          'bak=%d main=%d' % (len(bak_data['links']), len(main_data['links'])))

    # --- 2.2 主库写坏 -> 从 .bak 恢复，且不丢基线 ---
    with open(store, 'w', encoding='utf-8') as f:
        f.write('{"version": 2, "links": [{"url": "x",\n')      # 故意截断
    data, used = qq_links.load_store(store)
    check('2.2 坏库能从备份恢复', data is not None)
    if data is not None:
        check('2.2 恢复后基线没丢', len(data['links']) >= 1 and len(data['passwords']) == 1,
              'links=%d passwords=%d' % (len(data['links']), len(data['passwords'])))
        check('2.2 用的是备份而不是坏库',
              os.path.normcase(used) != os.path.normcase(store), used)

    # --- 2.3 两个都坏 -> 返回 None（调用方据此中止，不静默从零开始） ---
    with open(store + '.bak', 'w', encoding='utf-8') as f:
        f.write('{"broken"\n')
    data, _used = qq_links.load_store(store)
    check('2.3 主库+备份都坏 -> 返回 None（不得静默从零开始）', data is None)

    # --- 2.4 备份清单能被列出来（报错时要指名道姓） ---
    bak2 = store + '.bak-20261116'
    with open(bak2, 'w', encoding='utf-8') as f:
        json.dump(good, f)
    baks = qq_links.list_backups(store)
    check('2.4 能列出同目录的 *.bak-* 备份', any(p == bak2 for p, _s in baks),
          str([p for p, _s in baks]))


# --------------------------------------------------------------------------- #
# 3. 硬编码真实账号号
# --------------------------------------------------------------------------- #
def test_no_hardcoded_uin():
    section('【3】源码里不得有硬编码的真实账号号')
    uin = (localcfg.get('qq_uin') or '').strip()
    check('3.0 本机配置里能取到账号号（用于比对）', bool(uin),
          'localcfg.get("qq_uin") -> %s' % ('*' * len(uin) if uin else '(空)'))

    targets = []
    for name in sorted(os.listdir(HERE)):
        if name.endswith('.py'):
            targets.append(os.path.join(HERE, name))
    for name in sorted(os.listdir(ROOT)):
        if name.endswith(('.py', '.cmd')):
            targets.append(os.path.join(ROOT, name))

    hits = []
    for p in targets:
        raw = open(p, 'rb').read()
        if p.endswith('.cmd'):
            text = raw.decode('gbk', 'replace')
        else:
            text = raw.decode('utf-8', 'replace')
        if not uin:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            # 排除本机私有配置（那是它的正确归宿）
            if os.path.basename(p) == '_local_config.json':
                continue
            if uin in line:
                hits.append('%s:%d' % (os.path.relpath(p, ROOT), i))
    check('3.1 源码/脚本里没有真实账号号', not hits, '命中: %s' % hits)

    # 账号号只能来自这三处
    src = open(os.path.join(HERE, 'localcfg.py'), encoding='utf-8').read()
    check('3.2 localcfg 支持 环境变量 > 私有配置 > 默认值 三级取值',
          'MEDIAEXTRACT_' in src and 'CONFIG_NAME' in src and 'DEFAULTS' in src)
    check('3.3 localcfg 的默认值里 qq_uin 是空的（占位符，不是真实账号）',
          "'qq_uin': ''" in src.replace('"', "'"))

    # 三个工具的 --uin 默认值必须来自 localcfg，不是字面量
    for mod in ('orchestrate.py', 'qq_links_pipeline.py'):
        text = open(os.path.join(HERE, mod), encoding='utf-8').read()
        check('3.4 %s 的 --uin 默认取自 localcfg' % mod,
              "localcfg.get('qq_uin')" in text)
    arch = open(os.path.join(HERE, 'archive_private.py'), encoding='utf-8').read()
    check('3.5 archive_private.py 的账号目录取自 localcfg',
          "localcfg.get('qq_uin')" in arch)


# --------------------------------------------------------------------------- #
# 4. 打包红线
# --------------------------------------------------------------------------- #
def test_packaging_redline():
    section('【4】打包红线（_build_zip.py）')
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_bz", os.path.join(ROOT, '_build_zip.py'))
    bz = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bz)

    check('4.1 EXCLUDE_DIRS 含 _pcqq', '_pcqq' in bz.EXCLUDE_DIRS,
          str(sorted(bz.EXCLUDE_DIRS)))
    check('4.2 EXCLUDE_FILES 含 _local_config.json',
          '_local_config.json' in bz.EXCLUDE_FILES, str(sorted(bz.EXCLUDE_FILES)))
    check('4.3 should_skip 挡掉 _pcqq/accounts_keys.json',
          bz.should_skip('_pcqq/accounts_keys.json', 'accounts_keys.json'))
    check('4.4 should_skip 挡掉 _pcqq/work/txt/群_假会话.txt',
          bz.should_skip('_pcqq/work/txt/群_假会话.txt', '群_假会话.txt'))
    check('4.5 should_skip 挡掉 tools/_local_config.json',
          bz.should_skip('tools/_local_config.json', '_local_config.json'))
    check('4.6 should_skip 放行 tools/_local_config.example.json（模板要进包）',
          not bz.should_skip('tools/_local_config.example.json',
                             '_local_config.example.json'))
    check('4.7 should_skip 放行 tools/export_stage.py（必需交付物）',
          not bz.should_skip('tools/export_stage.py', 'export_stage.py'))

    # verify_zip 的硬校验：造一个含 _pcqq 的假包，必须 SystemExit
    import zipfile
    fake = os.path.join(SANDBOX, 'fake_bad.zip')
    os.makedirs(SANDBOX, exist_ok=True)
    with zipfile.ZipFile(fake, 'w') as z:
        z.writestr('媒体提取器/_pcqq/accounts_keys.json', '{"x":1}')
        z.writestr('媒体提取器/tools/export_stage.py', '')
        z.writestr('媒体提取器/tools/merge_archive.py', '')
        z.writestr('媒体提取器/tools/retry_forever.py', '')
        z.writestr('媒体提取器/tools/rmfast.py', '')
        z.writestr('媒体提取器/tools/extract_hits.py', '')
    try:
        bz.verify_zip(fake)
        check('4.8 verify_zip 命中 _pcqq 必须 SystemExit', False, '没有抛异常')
    except SystemExit as exc:
        check('4.8 verify_zip 命中 _pcqq 必须 SystemExit', True, str(exc))

    # 再造一个含 _local_config.json 的假包
    fake2 = os.path.join(SANDBOX, 'fake_bad2.zip')
    with zipfile.ZipFile(fake2, 'w') as z:
        z.writestr('媒体提取器/tools/_local_config.json', '{"qq_uin":"x"}')
        for req in bz.REQUIRED_REL:
            z.writestr('媒体提取器/' + req, '')
    try:
        bz.verify_zip(fake2)
        check('4.9 verify_zip 命中 _local_config.json 必须 SystemExit', False,
              '没有抛异常')
    except SystemExit as exc:
        check('4.9 verify_zip 命中 _local_config.json 必须 SystemExit', True, str(exc))


# --------------------------------------------------------------------------- #
# 5. .cmd 门禁（编码 / 换行 / 引用路径）
# --------------------------------------------------------------------------- #
def test_cmd_gate():
    section('【5】.cmd 编码与引用路径')
    import glob
    cmds = sorted(glob.glob(os.path.join(ROOT, '*.cmd')))
    check('5.0 根目录有 .cmd 入口', len(cmds) >= 11, '找到 %d 个' % len(cmds))
    for p in cmds:
        name = os.path.basename(p)
        raw = open(p, 'rb').read()
        crlf = raw.count(b'\r\n')
        bare_lf = raw.count(b'\n') - crlf
        ok_gbk = True
        try:
            text = raw.decode('gbk')
        except UnicodeDecodeError:
            ok_gbk = False
            text = raw.decode('gbk', 'replace')
        check('5.1 %s GBK 无 BOM 无裸 LF' % name,
              ok_gbk and raw[:3] != b'\xef\xbb\xbf' and bare_lf == 0,
              'crlf=%d bareLF=%d BOM=%s' % (crlf, bare_lf, raw[:3] == b'\xef\xbb\xbf'))
        check('5.2 %s 无 chcp 65001 / 无 for /f' % name,
              'chcp 65001' not in text.lower() and not re.search(r'for\s+/f', text.lower()))
        for m in re.finditer(r'"%~dp0([^"]+\.py)"', text):
            full = os.path.join(ROOT, m.group(1).replace('\\', os.sep))
            check('5.3 %s 引用的 %s 存在' % (name, m.group(1)), os.path.exists(full))


# --------------------------------------------------------------------------- #
# 6. 回归：QA 2026-12-06 报的两个漏网点
# --------------------------------------------------------------------------- #
def test_regressions():
    section('【6】QA 报的漏网点回归')
    os.makedirs(SANDBOX, exist_ok=True)

    # --- 6.1 export_passbook：合法 json 但不是 store，必须拒绝 ---
    import export_passbook as EP
    box = os.path.join(SANDBOX, 'notastore')
    os.makedirs(box, exist_ok=True)
    fake = os.path.join(box, 'notastore.json')
    with open(fake, 'w', encoding='utf-8') as f:
        json.dump({'version': 2, 'processed_files': []}, f)   # 合法 json，但不是 store
    recs, err = EP._read_passwords(fake)
    check('6.1 合法 json 但缺 links/passwords -> 判为不是 store',
          bool(err) and not recs, 'err=%r recs=%d' % (err, len(recs)))
    # 正常的 store 必须仍然能读出来（别把真库也拦了）
    good = os.path.join(box, 'good.json')
    with open(good, 'w', encoding='utf-8') as f:
        json.dump({'version': 2, 'links': [], 'passwords': [{'pw': 'x'}]}, f)
    recs, err = EP._read_passwords(good)
    check('6.1 真正的 store 仍然读得出来', not err and len(recs) == 1,
          'err=%r recs=%d' % (err, len(recs)))

    # --- 6.2 archive_private --help：只打印帮助，不触发扫描 ---
    import subprocess
    py = os.path.join(ROOT, 'python', 'python.exe')
    if not os.path.exists(py):
        py = sys.executable
    t0 = time.time()
    p = subprocess.run([py, '-u', os.path.join(HERE, 'archive_private.py'), '--help'],
                       capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=60)
    dt = time.time() - t0
    out = (p.stdout or '') + (p.stderr or '')
    check('6.2 archive_private --help 退出码 0', p.returncode == 0,
          'rc=%d' % p.returncode)
    check('6.2 archive_private --help 打印了用法', '用法' in out and '--go' in out,
          out[:120].replace('\n', ' '))
    check('6.2 archive_private --help 没有触发扫描（10 秒内返回）', dt < 10,
          '耗时 %.1f 秒' % dt)
    check('6.2 archive_private --help 没有扫出源目录统计',
          '源图:' not in out, out[:200].replace('\n', ' '))


    # --- 6.3 全量 CLI 的 --help：只打印帮助，不触发主流程 ---
    import subprocess
    py = os.path.join(ROOT, 'python', 'python.exe')
    if not os.path.exists(py):
        py = sys.executable
    skip = {'localcfg.py', 'filedel.py', 'xlsxwriter_lite.py'}   # 纯模块，无 CLI
    slow = []
    for name in sorted(os.listdir(HERE)):
        if not name.endswith('.py') or name in skip:
            continue
        t0 = time.time()
        try:
            p = subprocess.run([py, '-u', os.path.join(HERE, name), '--help'],
                               capture_output=True, text=True, encoding='utf-8',
                               errors='replace', timeout=30)
        except subprocess.TimeoutExpired:
            slow.append(name)
            check('6.3 %s --help 不应超时（说明触发了主流程）' % name, False,
                  '超过 30 秒')
            continue
        dt = time.time() - t0
        out = (p.stdout or '') + (p.stderr or '')
        check('6.3 %s --help 5 秒内返回且打印用法' % name,
              dt < 5 and ('用法' in out or 'usage' in out.lower()),
              'rc=%d 耗时 %.1fs' % (p.returncode, dt))
    check('6.3 没有工具的 --help 触发超时', not slow, str(slow))

    # --- 6.4 所有 CLI 的 stdout 必须有 UTF-8 编码保护 ---
    # 缺这一行的后果（实测）：非 UTF-8 本地环境（如 cp1252 英文 Windows）下，
    # 界面所有中文被**静默替换成问号**，审计报告里的中文目录名全丢却看不出出错。
    #
    # 判据必须是「**同一条 reconfigure 语句里**同时出现 encoding='utf-8'」。
    # 早期版本用的是两个子串各自存在（'reconfigure' in src and "encoding='utf-8'" in src），
    # 那个判据有可证伪的漏洞：reconfigure(errors='replace') 在一处、
    # 无关文件的 open(..., encoding='utf-8') 在另一处，也会被判成「有保护」——
    # 而这恰好就是修前 export_stage.py 的形状（弱保护 + 无关的 utf-8 文件打开）。
    guard_re = re.compile(r"reconfigure\s*\([^)]*encoding\s*=\s*['\"]utf-8['\"]", re.S)
    no_guard = []
    for name in sorted(os.listdir(HERE)):
        if not name.endswith('.py') or name in skip:
            continue
        src = open(os.path.join(HERE, name), encoding='utf-8').read()
        if not guard_re.search(src):
            no_guard.append(name)
    check('6.4 所有 CLI 都有 stdout 的 UTF-8 编码保护（同一条语句内判定）',
          not no_guard, '缺保护: %s' % no_guard)

    # 哨兵自检：证明这条判据**自己**确实能抓住「弱保护 + 无关 utf-8」的漏洞形态，
    # 而不是「碰巧对现在的 19 个文件成立」。（这组形态是 QA 2026-12-06 实测出来的漏洞。）
    hole = ("stream.reconfigure(errors='replace')\n"
            "with open('x.txt', 'w', encoding='utf-8') as fh:\n"
            "    fh.write('x')\n")
    check('6.4 哨兵自检：识破「弱保护 + 无关 utf-8」的漏洞形态',
          not guard_re.search(hole))
    check('6.4 哨兵自检：正常形态能通过',
          bool(guard_re.search("sys.stdout.reconfigure(encoding='utf-8', errors='replace')\n")))
    check('6.4 哨兵自检：双引号写法也能识别',
          bool(guard_re.search('stream.reconfigure(encoding="utf-8", errors="replace")\n')))

    # 实证：在 cp1252 环境下，中文不能变成问号
    p = subprocess.run([py, '-u', os.path.join(HERE, 'export_stage.py'), '--help'],
                       capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=60,
                       env=dict(os.environ, PYTHONIOENCODING='cp1252'))
    out = (p.stdout or '') + (p.stderr or '')
    check('6.4 cp1252 环境下 export_stage.py 的中文不丢', '出口暂存区工具' in out,
          out[:160].replace('\n', ' '))

    # fsutil 子进程必须保持 gbk（它是 Windows 命令行工具，输出是 OEM 码页）
    es = open(os.path.join(HERE, 'export_stage.py'), encoding='utf-8').read()
    check('6.4 export_stage.py 的 fsutil 子进程仍用 gbk（不能改成 utf-8）',
          'encoding="gbk"' in es)


def main():
    print('=' * 72)
    print('  media-extract 自检（纯逻辑、离线、不碰 QQ 库、不写 F 盘）')
    print('  沙箱: %s' % SANDBOX)
    print('=' * 72)

    # 干净开场
    if os.path.exists(SANDBOX):
        shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX, exist_ok=True)

    try:
        test_delete_semantics()
        test_store_atomic()
        test_no_hardcoded_uin()
        test_packaging_redline()
        test_cmd_gate()
        test_regressions()
    finally:
        shutil.rmtree(SANDBOX, ignore_errors=True)

    print('\n' + '=' * 72)
    print('  结果：通过 %d，失败 %d' % (_passed, _failed))
    print('=' * 72)
    return 0 if _failed == 0 else 1


USAGE = r"""selftest_mediaextract.py —— media-extract 自检（最小回归用例）

用法:
    python tools/selftest_mediaextract.py          # 跑全部用例
    python tools/selftest_mediaextract.py -v       # 附带打印每条用例细节
    python tools/selftest_mediaextract.py --help   # 只打印本帮助

范围: 纯逻辑、离线、不碰 QQ 库、不写 F 盘。沙箱在 <项目根>\_tmp\selftest_mediaextract，
      跑完自动清理。退出码: 0 = 全过；1 = 有失败。
"""

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略后直接进主流程
    #（retry_forever 会启动无限重判循环、mem_probe 会真跑一轮判定）
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    raise SystemExit(main())
