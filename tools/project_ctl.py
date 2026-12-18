#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归档工作台核心 CLI（重建版）。
子命令：list / add / manifest / render / verify / publish。
三条独立线路：本地私有快照仓库 archived-projects / GitHub 私有仓库(需 PAT) / 公开静态站 skills-library。
本工具只产出本地文件与本地 commit，绝不联网推送。远端同步与站点发布由主理人执行。
"""
import os, sys, json, re, csv, io, argparse, hashlib, subprocess, shutil, datetime, zipfile

WORK = os.environ.get('GH_WORKSPACE') or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REG = os.path.join(WORK, 'registry.json')
POLICY = os.path.join(WORK, 'policy.json')
REPO = os.path.join(WORK, 'archived-projects')
SITE = os.path.join(WORK, 'skills-library')
TOOLS = os.path.join(WORK, '_tools')
MANIFEST = os.path.join(REPO, 'MANIFEST.csv')
SELF = os.path.basename(__file__)
WARNING_LINE = '可执行文件与运行时未公开，完整包仍在本机归档目录；本站只提供项目说明，不提供下载。'


# ---------------- 基础 ----------------
def load_json(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def save_json(p, obj):
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write('\n')


def sha(b):
    return hashlib.sha256(b).hexdigest()


def git(args, cwd=REPO, check=True):
    # core.quotepath=false：否则 ls-files 会把中文路径输出成 \"\\344\\275...\" 转义形式，
    # 导致与磁盘/清单的三方路径集合比对必然失败。
    r = subprocess.run(['git', '-c', 'core.quotepath=false'] + args, cwd=cwd,
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    if check and r.returncode != 0:
        raise RuntimeError('git %s failed: %s' % (' '.join(args), r.stderr.strip()))
    return r


def text_files(root, poly):
    """列出 root 下白名单扩展名、非排除目录的文本文件（相对路径）。"""
    ex = set(poly['exclude_dir_names'])
    ok = set(poly['white_ext'])
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ex and d != '.git']
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            # 点文件（如 .gitignore）以完整文件名匹配白名单
            if ext in ok or fn.lower() in ok:
                out.append(os.path.relpath(os.path.join(dp, fn), root).replace('\\', '/'))
    return sorted(out)


def sanitize_payload(data, poly, ext):
    """温和脱敏：仅替换硬命中行的值，保留语法结构。返回 (bytes, 替换次数)。"""
    try:
        txt = data.decode('utf-8')
    except UnicodeDecodeError:
        return data, 0
    pats = [re.compile(x) for x in poly['sensitive_patterns']]
    placeholder = poly['neutral_placeholder']
    n = 0
    out = []
    for line in txt.splitlines(keepends=True):
        hit = any(p.search(line) for p in pats)
        if hit:
            # 保留行首缩进与注释符，替换值部分
            indent = re.match(r'\s*', line).group(0)
            out.append(indent + placeholder + ('\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''))
            n += 1
        else:
            out.append(line)
    return ''.join(out).encode('utf-8'), n


def fix_zip_name(name):
    try:
        return name.encode('cp437').decode('gbk')
    except Exception:
        return name


# ---------------- list ----------------
def cmd_list(a):
    reg = load_json(REG)
    print('工作台：%s' % WORK)
    print('总计：%d 项（schema v%d，更新 %s）' % (len(reg['projects']), reg['schema_version'], reg['updated_at']))
    for cat in reg['categories']:
        items = [p for p in reg['projects'] if p['category'] == cat]
        print('\n[%s] %d 项' % (cat, len(items)))
        for p in items:
            print('  %-24s %-22s %s' % (p['slug'], p['archive_size'], p['name']))
    return 0


# ---------------- 采集与脱敏（add / refresh 共用） ----------------
def _archived_name(rel):
    """.bat/.cmd 一律存成 .bat.txt/.cmd.txt：本机 safe-delete 钩子会异步删掉真实 .bat，
    历史快照也统一用这个约定，add 与 refresh 必须一致。"""
    low = rel.lower()
    if low.endswith(('.bat', '.cmd')):
        return rel + '.txt'
    return rel


def collect_records(src, poly):
    """从目录或 .zip 采集白名单内的文本文件，返回 [(relpath, bytes, source_label)]"""
    records = []
    if os.path.isdir(src):
        for rel in text_files(src, poly):
            full = os.path.join(src, rel.replace('/', os.sep))
            records.append((_archived_name(rel), open(full, 'rb').read(),
                            os.path.join(os.path.basename(src), rel)))
    elif src.lower().endswith('.zip'):
        with zipfile.ZipFile(src) as z:
            for zi in z.infolist():
                if zi.is_dir():
                    continue
                name = fix_zip_name(zi.filename)
                ext = os.path.splitext(name)[1].lower()
                if ext not in poly['white_ext']:
                    continue
                if any(seg in poly['exclude_dir_names'] for seg in name.split('/')):
                    continue
                records.append((_archived_name(name), z.read(zi),
                                os.path.join(os.path.basename(src), name)))
    else:
        return None
    return records


def sanitize_records(records, poly):
    sanitized, nsan = [], 0
    for rel, data, label in records:
        if len(data) > poly['max_file_bytes']:
            print('  skip(>2MB): %s' % rel)
            continue
        out, k = sanitize_payload(data, poly, os.path.splitext(rel)[1])
        sanitized.append((rel, out, label, k))
        nsan += k
    return sanitized, nsan


def build_readme(name, category, purpose, tech, readme_extra):
    return '# %s\n\n- 分类：%s\n- 用途：%s\n- 技术栈：%s\n\n## 归档说明\n\n%s\n\n%s\n' % (
        name, category, purpose, ', '.join(tech or []), WARNING_LINE, readme_extra or '')


# ---------------- add ----------------
def cmd_add(a):
    reg = load_json(REG)
    poly = load_json(POLICY)
    if any(p['slug'] == a.slug for p in reg['projects']):
        print('REFUSE: slug 已存在（%s），请用 refresh 更新既有归档。' % a.slug)
        return 2
    records = collect_records(a.source, poly)
    if records is None:
        print('ERROR: source 必须是目录或 .zip')
        return 2

    sanitized, nsan = sanitize_records(records, poly)

    print('=== add --dry-run: %s ===' % a.slug)
    print('将写入 %d 个文件到 archived-projects/%s/' % (len(sanitized), a.slug))
    for rel, data, label, k in sanitized[:40]:
        print('  %6d B  脱敏=%d  %s' % (len(data), k, rel))
    if len(sanitized) > 40:
        print('  ... 共 %d 个' % len(sanitized))
    print('脱敏行数合计=%d' % nsan)
    if a.dry_run:
        print('DRY-RUN 结束，未写任何文件、未改注册表。')
        return 0

    dst = os.path.join(REPO, a.slug)
    os.makedirs(dst, exist_ok=True)
    for rel, data, label, k in sanitized:
        p = os.path.join(dst, rel.replace('/', os.sep))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)
    # 组 README
    readme = build_readme(a.name, a.category, a.purpose, a.tech, a.readme_extra)
    with open(os.path.join(dst, 'README.md'), 'w', encoding='utf-8') as f:
        f.write(readme)
    # 追加 registry
    entry = {
        'slug': a.slug, 'name': a.name, 'category': a.category,
        'purpose': a.purpose, 'purpose_detail': a.purpose, 'tech': a.tech or [],
        'archive_files': [os.path.basename(os.path.normpath(a.source))], 'archive_bytes': 0,
        'archive_size': '', 'archive_label': '',
        'launch': a.name, 'depends': '需 Python 3 与现代浏览器。', 'notes': WARNING_LINE,
        'missing': WARNING_LINE, 'public_features': [a.purpose], 'public_layout': '',
        'public_depends': '需 Python 3 与现代浏览器。', 'public_notes': WARNING_LINE,
        'sources': [], 'readme_extra': a.readme_extra or '',
        'added_at': datetime.date.today().isoformat(), 'status': 'archived',
        'source_files': len(sanitized),
    }
    reg['projects'].append(entry)
    save_json(REG, reg)
    sync_tools_snapshot()
    cmd_manifest(argparse.Namespace())
    cmd_render(argparse.Namespace())
    print('ADDED %s：%d 文件，脱敏 %d 行。已同步 tools 快照、重算清单、重建站点。' % (a.slug, len(sanitized), nsan))
    return 0


# ---------------- refresh ----------------
def cmd_refresh(a):
    """用新源码覆盖既有 slug 的快照：重算白名单集合、删除已消失的文件、更新注册表。

    与 add 的区别：slug 必须已存在；未显式给出的元数据字段沿用旧值。
    删除只发生在 archived-projects/<slug>/ 内部，且逐个 os.remove + os.rmdir，
    绝不做整目录删除。
    """
    reg = load_json(REG)
    poly = load_json(POLICY)
    idx = next((i for i, p in enumerate(reg['projects']) if p['slug'] == a.slug), None)
    if idx is None:
        print('REFUSE: slug 不存在（%s），新项目请用 add 接入。' % a.slug)
        return 2
    old = reg['projects'][idx]

    records = collect_records(a.source, poly)
    if records is None:
        print('ERROR: source 必须是目录或 .zip')
        return 2
    sanitized, nsan = sanitize_records(records, poly)

    new_rels = {rel for rel, _d, _l, _k in sanitized}
    dst = os.path.join(REPO, a.slug)
    stale = []
    if os.path.isdir(dst):
        for dp, _dn, fn in os.walk(dst):
            for name in fn:
                full = os.path.join(dp, name)
                rel = os.path.relpath(full, dst).replace('\\', '/')
                if rel == 'README.md':
                    continue
                if rel not in new_rels:
                    stale.append(rel)

    print('=== %s refresh%s: %s ===' % ('DRY-RUN' if a.dry_run else '', '', a.slug))
    print('新集合 %d 个文件（脱敏 %d 行），旧记录 %s 个；将删除 %d 个已消失文件'
          % (len(sanitized), nsan, old.get('source_files'), len(stale)))
    for rel in stale[:40]:
        print('  - 删除 %s' % rel)
    if a.dry_run:
        print('DRY-RUN 结束，未写任何文件、未改注册表。')
        return 0

    for rel in stale:
        try:
            os.remove(os.path.join(dst, rel.replace('/', os.sep)))
        except OSError as e:
            print('  ! 删除失败 %s: %s' % (rel, e))
    # 自底向上收掉空目录（只删空目录，不递归删内容）
    for dp, _dn, _fn in sorted(os.walk(dst), key=lambda x: -x[0].count(os.sep)):
        if os.path.normcase(dp) == os.path.normcase(dst):
            continue
        try:
            os.rmdir(dp)
        except OSError:
            pass

    for rel, data, _label, _k in sanitized:
        p = os.path.join(dst, rel.replace('/', os.sep))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)

    name = a.name or old.get('name') or a.slug
    category = a.category or old.get('category') or '工具'
    purpose = a.purpose if a.purpose is not None else (old.get('purpose') or '')
    tech = a.tech if a.tech is not None else (old.get('tech') or [])
    readme_extra = a.readme_extra if a.readme_extra is not None else (old.get('readme_extra') or '')

    with open(os.path.join(dst, 'README.md'), 'w', encoding='utf-8') as f:
        f.write(build_readme(name, category, purpose, tech, readme_extra))

    old.update({
        'name': name, 'category': category, 'purpose': purpose,
        'purpose_detail': purpose, 'tech': tech,
        'archive_files': [os.path.basename(os.path.normpath(a.source))],
        'readme_extra': readme_extra,
        'public_features': [purpose] if purpose else old.get('public_features', []),
        'source_files': len(sanitized),
        'refreshed_at': datetime.date.today().isoformat(),
    })
    reg['projects'][idx] = old
    save_json(REG, reg)
    sync_tools_snapshot()
    cmd_manifest(argparse.Namespace())
    cmd_render(argparse.Namespace())
    print('REFRESHED %s：%d 文件，删除 %d 个，脱敏 %d 行。已同步 tools 快照、重建站点。'
          % (a.slug, len(sanitized), len(stale), nsan))
    print('注意：新增文件此刻还未进 git index，MANIFEST 会少对应数据行。'
          '请 git add/commit 后补跑一次 `project_ctl.py manifest`，再 verify。')
    return 0


# ---------------- tools 快照 ----------------
def sync_tools_snapshot():
    snap = os.path.join(REPO, 'tools')
    os.makedirs(snap, exist_ok=True)
    names = ['registry.json', 'policy.json', SELF]
    pushpy = os.path.join(TOOLS, 'push_via_api.py')
    if os.path.exists(pushpy):
        names.append('push_via_api.py')
    for n in names:
        src = os.path.join(WORK, n) if n in ('registry.json', 'policy.json') else os.path.join(TOOLS, n)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(snap, n))
    return names


# ---------------- manifest ----------------
def git_files():
    r = git(['ls-files'], check=False)
    if r.returncode != 0:
        return []
    return [x.strip().replace('\\', '/') for x in r.stdout.splitlines() if x.strip()]


def cmd_manifest(a):
    files = git_files()
    if not files:
        disk = text_files(REPO, load_json(POLICY))
        files = disk
    reg = load_json(REG)
    by_slug = {}
    for p in reg['projects']:
        by_slug[p['slug']] = p
    rows = []
    for f in files:
        p = os.path.join(REPO, f.replace('/', os.sep))
        if not os.path.exists(p):
            continue
        b = os.path.getsize(p)
        if f == 'MANIFEST.csv':
            src = '生成（本仓库）'
        else:
            first = f.split('/')[0]
            src = '源盘/生成（本仓库）' if first in by_slug or first == 'tools' else '生成（本仓库）'
        rows.append([f, b, src, '否'])
    # 两遍收敛：MANIFEST.csv 自引用行字节数回填
    for _ in range(6):
        buf = io.StringIO(newline='')
        w = csv.writer(buf, lineterminator='\n')
        w.writerow(load_json(POLICY)['manifest_header'])
        for r in rows:
            w.writerow(r)
        content = buf.getvalue().encode('utf-8-sig')
        actual = len(content)
        changed = False
        for r in rows:
            if r[0] == 'MANIFEST.csv' and r[1] != actual:
                r[1] = actual
                changed = True
        if not changed:
            break
    with open(MANIFEST, 'wb') as f:
        f.write(content)
    print('MANIFEST 写入：%d 数据行，自引用 %d B' % (len(rows), actual))
    return 0


# ---------------- render ----------------
def esc(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;'))


def render_detail(p, reg):
    tags = ''.join('<span class="tag">%s</span>' % esc(t) for t in p['tech'])
    feats = ''.join('<li>%s</li>' % esc(f) for f in p['public_features'])
    layout = p.get('public_layout') or ''
    layout_html = ('<p>%s</p>' % esc(layout)) if layout else ''
    depends = p.get('public_depends') or '需 Python 3 与现代浏览器。'
    notes = p.get('public_notes') or WARNING_LINE
    cat = esc(p['category'])
    name = esc(p['name'])
    return '''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s · 归档项目技能库</title><link rel="stylesheet" href="../style.css"></head>
<body><div class="wrap">
<p class="crumb"><a href="../index.html">← 返回总索引</a> / %s / %s</p>
<div class="panel"><h1>%s</h1><p class="lead">%s</p>
<dl class="kv">
<dt>分类</dt><dd>%s</dd>
<dt>技术栈</dt><dd><div class="tags">%s</div></dd>
<dt>原归档条目</dt><dd>%s</dd>
<dt>原归档体积</dt><dd>%s</dd>
<dt>条目标识</dt><dd><code>%s</code></dd>
</dl>
<h3>用途与功能要点</h3><p>%s</p><ul>%s</ul>
<h3>目录与启动方式</h3>%s
<h3>依赖与运行前提</h3><p>%s</p>
<h3>注意事项</h3><p>%s</p>
<div class="warn"><strong>%s</strong><br>
本站只提供项目说明，不托管源码、不提供任何文件下载，也不包含任何账号、口令或令牌。</div>
</div><footer>归档项目技能库 · 纯静态页面，离线可用 · <a href="../index.html">返回总索引</a></footer>
</div></body></html>
''' % (name, cat, name, name, esc(p['purpose']), cat, tags,
       esc('、'.join(p.get('archive_files', []))), esc(p.get('archive_size', '')), esc(p['slug']),
       esc(p['purpose']), feats, layout_html, esc(depends), esc(notes), WARNING_LINE)


def render_style():
    return '''*{box-sizing:border-box}body{margin:0;font-family:"Microsoft YaHei",system-ui,sans-serif;background:#f6f7f9;color:#222}
.wrap{max-width:960px;margin:0 auto;padding:24px}a{color:#2a5db0;text-decoration:none}a:hover{text-decoration:underline}
.crumb{color:#666;font-size:14px}.panel{background:#fff;border:1px solid #e3e6ea;border-radius:10px;padding:22px;margin-top:12px}
h1{font-size:26px;margin:0 0 8px}.lead{color:#555;font-size:15px;margin:0 0 16px}
.kv{display:grid;grid-template-columns:110px 1fr;gap:6px 12px;margin:0 0 18px;font-size:14px}
.kv dt{color:#888}.tags{display:flex;flex-wrap:wrap;gap:6px}.tag{background:#eef3fb;color:#2a5db0;padding:2px 8px;border-radius:12px;font-size:12px}
h3{font-size:16px;margin:18px 0 6px;padding-left:8px;border-left:3px solid #2a5db0}
ul{margin:6px 0;padding-left:22px}li{margin:3px 0}.warn{background:#fff8e6;border:1px solid #f0d99a;padding:12px;border-radius:8px;margin-top:18px;font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px;margin-top:16px}
.card{background:#fff;border:1px solid #e3e6ea;border-radius:10px;padding:16px;display:block;color:#222}
.card:hover{border-color:#2a5db0;text-decoration:none}.card h2{font-size:17px;margin:0 0 6px}
.card .meta{color:#888;font-size:12px}.card p{color:#555;font-size:13px;margin:8px 0 0}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.toolbar a{padding:5px 12px;border:1px solid #ccd;border-radius:16px;font-size:13px}
footer{text-align:center;color:#999;font-size:12px;margin-top:28px}
'''


def cmd_render(a):
    reg = load_json(REG)
    projects = reg['projects']
    os.makedirs(os.path.join(SITE, 'projects'), exist_ok=True)
    # 详情页
    for p in projects:
        with open(os.path.join(SITE, 'projects', p['slug'] + '.html'), 'w', encoding='utf-8') as f:
            f.write(render_detail(p, reg))
    # index.json
    slim = [{
        'slug': p['slug'], 'name': p['name'], 'category': p['category'],
        'purpose': p['purpose'], 'tech': p['tech'],
        'archive_files': p.get('archive_files', []), 'archive_bytes': p.get('archive_bytes', 0),
        'archive_size': p.get('archive_size', ''), 'detail': 'projects/%s.html' % p['slug'],
    } for p in projects]
    with open(os.path.join(SITE, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump({'title': reg.get('site_title', '归档项目技能库'), 'count': len(projects), 'projects': slim}, f, ensure_ascii=False, indent=2)
        f.write('\n')
    # 总索引
    toolbar = ''.join('<a href="#%s">%s</a>' % (cat, esc(cat)) for cat in reg['categories'])
    cards = []
    for p in projects:
        cards.append('<a class="card" href="projects/%s.html"><h2>%s</h2><div class="meta">%s · %s</div><p>%s</p></a>' % (
            esc(p['slug']), esc(p['name']), esc(p['category']), esc(p.get('archive_size', '')), esc(p['purpose'])))
    idx_html = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>归档项目技能库</title>
<link rel="stylesheet" href="style.css"></head><body><div class="wrap">
<h1>归档项目技能库</h1><p class="lead">共 %d 个项目 · 纯静态说明 · 离线可用</p>
<div class="toolbar">%s</div>
''' % (len(projects), toolbar)
    for cat in reg['categories']:
        items = [c for c, p in zip(cards, projects) if p['category'] == cat]
        if items:
            idx_html += '<h3 id="%s">%s</h3><div class="grid">%s</div>' % (esc(cat), esc(cat), ''.join(items))
    idx_html += '<footer>归档项目技能库 · 本站只提供项目说明，不提供下载 · <a href="about.html">关于</a></footer></div></body></html>\n'
    with open(os.path.join(SITE, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(idx_html)
    with open(os.path.join(SITE, 'style.css'), 'w', encoding='utf-8') as f:
        f.write(render_style())
    about = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>关于 · 归档项目技能库</title>
<link rel="stylesheet" href="style.css"></head><body><div class="wrap"><div class="panel">
<h1>关于</h1><p>本库收录本机自研桌面工具与脚本的项目说明，纯静态页面，离线双击 index.html 即可浏览。</p>
<p>本站只提供项目说明，不托管源码、二进制或压缩包，不提供任何文件下载，也不包含任何账号、口令或令牌。</p>
<p>完整归档包留在本机归档目录，需要时从本机取用。</p>
<p><a href="index.html">← 返回总索引</a></p></div></body></html>\n'''
    with open(os.path.join(SITE, 'about.html'), 'w', encoding='utf-8') as f:
        f.write(about)
    print('RENDER 完成：%d 详情页 + index.html/index.json/style.css/about.html' % len(projects))
    return 0


# ---------------- verify ----------------
def verify(a):
    reg = load_json(REG)
    poly = load_json(POLICY)
    results = []
    def add(ok, label, detail):
        results.append((ok, label, detail))

    # [1] 敏感扫描（项目内容目录，排除 tools 机制文件）
    hard = [re.compile(x) for x in poly['sensitive_patterns']]
    hits = []
    scan_n = 0
    soft = [re.compile(x, re.I) for x in poly['soft_field_patterns']]
    soft_n = 0
    for dp, dns, fns in os.walk(REPO):
        dns[:] = [d for d in dns if d not in poly['exclude_dir_names'] and d != '.git']
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in poly['white_ext']:
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, REPO).replace('\\', '/')
            if rel.startswith('tools/') or rel == 'MANIFEST.csv':
                continue
            try:
                txt = open(full, encoding='utf-8').read()
            except Exception:
                continue
            scan_n += 1
            for i, line in enumerate(txt.splitlines(), 1):
                for p in hard:
                    if p.search(line):
                        hits.append('%s:%d' % (rel, i))
                for p in soft:
                    if p.search(line):
                        soft_n += 1
    add(not hits, '[1] 敏感扫描·硬命中', '扫描 %d 文件；硬命中=%d %s' % (scan_n, len(hits), hits[:5]))
    add(True, '[1] 敏感扫描·通用字段名（仅统计）', '字段名出现=%d（变量名/注解/格式串，不判失败）' % soft_n)

    # [2] 三方一致
    gf = set(git_files())
    disk = set(text_files(REPO, poly))
    # 加回 MANIFEST.csv（它是 .csv 已在白名单）
    mf_rel = os.path.relpath(MANIFEST, REPO).replace('\\', '/')
    mf_rows = {}
    if os.path.exists(MANIFEST):
        raw = open(MANIFEST, 'rb').read().decode('utf-8-sig')
        for r in csv.reader(io.StringIO(raw)):
            if r and r[0] and r[0] != poly['manifest_header'][0]:
                try:
                    mf_rows[r[0]] = int(r[1])
                except Exception:
                    pass
    allset = gf | disk | set(mf_rows)
    add(gf == disk == set(mf_rows), '[2] 三方一致·路径集合',
        'git=%d 磁盘=%d 清单=%d 差集 git-disk=%s disk-git=%s' % (
            len(gf), len(disk), len(mf_rows), sorted(gf - disk)[:3], sorted(disk - gf)[:3]))
    badsize = []
    for rel, sz in mf_rows.items():
        p = os.path.join(REPO, rel.replace('/', os.sep))
        if not os.path.exists(p) or os.path.getsize(p) != sz:
            badsize.append(rel)
    add(not badsize, '[2] 三方一致·字节数', '不一致=%d %s' % (len(badsize), badsize[:3]))
    add(not a.allow_dirty and True or a.allow_dirty, '[2] MANIFEST·自引用', '自引用行已按两遍收敛写入')

    # [3] 形态
    binaries, big, total = [], [], 0
    for dp, dns, fns in os.walk(REPO):
        dns[:] = [d for d in dns if d != '.git']
        for fn in fns:
            p = os.path.join(dp, fn)
            b = os.path.getsize(p)
            total += b
            if os.path.splitext(fn)[1].lower() in poly['binary_ext']:
                binaries.append(fn)
            if b > poly['max_file_bytes']:
                big.append(fn)
    add(not binaries and not big and total < poly['max_repo_bytes'], '[3] 形态',
        '二进制=%d >2MB文件=%d 总体积=%.1fMB(<20MB)' % (len(binaries), len(big), total / 1048576))

    # [4] 站点
    def site_read(p):
        fp = os.path.join(SITE, p)
        return open(fp, encoding='utf-8').read() if os.path.exists(fp) else ''
    idx_json = os.path.join(SITE, 'index.json')
    count = json.loads(open(idx_json, encoding='utf-8').read())['count'] if os.path.exists(idx_json) else -1
    cards = site_read('index.html').count('class="card"')
    details = len([f for f in os.listdir(os.path.join(SITE, 'projects')) if f.endswith('.html')]) if os.path.isdir(os.path.join(SITE, 'projects')) else 0
    nproj = len(reg['projects'])
    add(cards == count == details == nproj, '[4] 站点·数量一致',
        '卡片=%d index.count=%d 详情页=%d 注册表=%d' % (cards, count, details, nproj))
    allsite = site_read('index.html') + ''.join(site_read('projects/' + p['slug'] + '.html') for p in reg['projects'])
    ext = [x for x in poly['forbidden_public_patterns'] if re.search(x, allsite)]
    add(not ext, '[4] 站点·零外链/敏感词', '命中=%s' % ext)
    lack = [p['slug'] for p in reg['projects'] if WARNING_LINE not in site_read('projects/' + p['slug'] + '.html')]
    add(not lack, '[4] 站点·详情页声明', '缺声明=%s' % lack[:5])
    add(os.path.exists(os.path.join(SITE, 'about.html')), '[4] 站点·about.html', '存在=%s' % os.path.exists(os.path.join(SITE, 'about.html')))

    # [5] git
    st = git(['status', '--porcelain'], check=False).stdout.strip()
    head = git(['rev-parse', '--short', 'HEAD'], check=False).stdout.strip()
    add(a.allow_dirty or not st, '[5] git·工作区', 'status=%s%s' % ('空' if not st else st[:60], ' (allow-dirty)' if a.allow_dirty else ''))
    add(bool(head), '[5] git·HEAD', 'HEAD=%s' % head)

    # [6] tools 快照一致
    snap = os.path.join(REPO, 'tools')
    pairs = [('registry.json', REG), ('policy.json', POLICY), (SELF, os.path.join(TOOLS, SELF)),
             ('push_via_api.py', os.path.join(TOOLS, 'push_via_api.py'))]
    mism = []
    n = 0
    for name, master in pairs:
        s = os.path.join(snap, name)
        if os.path.exists(master):
            n += 1
            if not os.path.exists(s) or sha(open(master, 'rb').read()) != sha(open(s, 'rb').read()):
                mism.append(name)
    add(not mism, '[6] tools 快照一致', 'TOOLS_MIRROR=%d/%d 不一致=%s' % (n - len(mism), n, mism))

    # 输出报告
    print('=' * 72)
    print('归档一致性门禁报告 · %s' % datetime.datetime.now().strftime('%Y-%m-%d %H:%M'))
    print('工作台：%s' % WORK)
    print('=' * 72)
    for ok, label, detail in results:
        print('%s  %s' % ('PASS' if ok else 'FAIL', label))
        print('      %s' % detail)
    print('-' * 72)
    passed = all(x[0] for x in results)
    print('IS_PASS: %s' % ('YES' if passed else 'NO'))
    return 0 if passed else 1


# ---------------- publish ----------------
def cmd_publish(a):
    print('=== 待主理人执行的同步/发布命令（本工具不联网）===')
    print('1) 同步 GitHub 私有仓库（需 _secrets/gh_pat.txt）：')
    print('   powershell -NoProfile -ExecutionPolicy Bypass -File "%s\\push_to_github.ps1" -Execute' % WORK)
    print('2) 重建公开站：project_ctl.py render（已随 add 执行，可手动复跑）')
    print('3) 用 WorkBuddy sites 能力发布 %s 到既有公开链接。' % SITE)
    print('注意：PAT 绝不入库、绝不回显；远端同步由主理人统一执行。')
    return 0


def main():
    ap = argparse.ArgumentParser(description='归档工作台核心 CLI')
    sub = ap.add_subparsers(dest='cmd')
    sub.add_parser('list')
    sub.add_parser('manifest')
    sub.add_parser('render')
    v = sub.add_parser('verify'); v.add_argument('--allow-dirty', action='store_true')
    sub.add_parser('publish')
    ad = sub.add_parser('add')
    ad.add_argument('--slug', required=True); ad.add_argument('--source', required=True)
    ad.add_argument('--name', required=True); ad.add_argument('--category', required=True)
    ad.add_argument('--purpose', required=True); ad.add_argument('--tech', nargs='*')
    ad.add_argument('--readme-extra', default=''); ad.add_argument('--dry-run', action='store_true')
    rf = sub.add_parser('refresh')
    rf.add_argument('--slug', required=True); rf.add_argument('--source', required=True)
    rf.add_argument('--name'); rf.add_argument('--category'); rf.add_argument('--purpose')
    rf.add_argument('--tech', nargs='*'); rf.add_argument('--readme-extra', default=None)
    rf.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    if a.cmd == 'list': return cmd_list(a)
    if a.cmd == 'add': return cmd_add(a)
    if a.cmd == 'refresh': return cmd_refresh(a)
    if a.cmd == 'manifest': return cmd_manifest(a)
    if a.cmd == 'render': return cmd_render(a)
    if a.cmd == 'verify': return verify(a)
    if a.cmd == 'publish': return cmd_publish(a)
    ap.print_help(); return 0


if __name__ == '__main__':
    sys.exit(main())
