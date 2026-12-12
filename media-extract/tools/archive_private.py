r"""私聊缓存全量归档（只读源，不动缓存）。

图片: nt_qq\Image\C2C  ->  output\私聊\图片\<YYYY-MM>\
视频: nt_qq\Video\*.mp4 ->  output\私聊\视频\<YYYY-MM>\  （已在归集索引里的不再重复拷）

用法:
  python tools/archive_private.py            预演
  python tools/archive_private.py --go       实际执行

路径与账号号来自 tools/localcfg.py（环境变量 > tools\\_local_config.json > 默认值），
源码里不写死任何真实账号号。
"""
import os, sys, time, json, hashlib, shutil, sqlite3, collections

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import localcfg

QQ_ROOT = localcfg.path('qq_root')
UIN = localcfg.get('qq_uin')
BASE = os.path.join(QQ_ROOT, UIN) if UIN else QQ_ROOT
SRC_IMG = os.path.join(BASE, 'Image', 'C2C')
SRC_VID = os.path.join(BASE, 'Video')
OUT = localcfg.path('qq_collector_out')
IDX = localcfg.path('qq_collector_index')
MANIFEST = os.path.join(OUT, '归档清单.json')

GO = '--go' in sys.argv


def sniff(path, head):
    if head[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if head[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if head[:2] == b'BM':
        return 'bmp'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'webp'
    if head[4:8] == b'ftyp':
        return 'mp4'
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'webm'
    return None


def md5(path, limit=None):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def collect_images():
    items, skipped = [], collections.Counter()
    for root, dirs, files in os.walk(SRC_IMG):
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
            except Exception:
                skipped['stat失败'] += 1
                continue
            if st.st_size < 1024:
                skipped['过小<1KB'] += 1
                continue
            try:
                with open(p, 'rb') as fh:
                    kind = sniff(p, fh.read(16))
            except Exception:
                skipped['读失败'] += 1
                continue
            if not kind:
                skipped['非图片'] += 1
                continue
            items.append({'src': p, 'size': st.st_size, 'mtime': int(st.st_mtime), 'kind': kind})
    return items, skipped


def collect_videos(known):
    """返回 items；已归集的给出 dst 作为「硬链接源」，避免再拷 7GB。"""
    items, skipped = [], collections.Counter()
    for f in os.listdir(SRC_VID):
        p = os.path.join(SRC_VID, f)
        if not os.path.isfile(p) or not f.lower().endswith('.mp4'):
            continue
        st = os.stat(p)
        link = known.get(os.path.abspath(p))
        if link and os.path.isfile(link) and os.path.getsize(link) == st.st_size:
            skipped['已归集(硬链)'] += 1
            items.append({'src': link, 'size': st.st_size, 'mtime': int(st.st_mtime),
                          'kind': 'mp4', 'link': True})
        else:
            items.append({'src': p, 'size': st.st_size, 'mtime': int(st.st_mtime),
                          'kind': 'mp4', 'link': False})
    return items, skipped


def load_known():
    known = {}
    try:
        c = sqlite3.connect('file:%s?mode=ro' % IDX.replace('\\', '/'), uri=True)
        for sp, dp in c.execute("select src_path, dst_path from collected where status in ('done','skipped')"):
            if sp and dp and os.path.isfile(dp):
                known[os.path.abspath(sp)] = dp
        c.close()
    except Exception as e:
        print('  索引读取失败(忽略):', e)
    return known


def plan(items, sub, seen_hash, hash_it=True):
    """按 年月 分桶 + 内容去重。返回 (计划, 统计)"""
    out = []
    stat = collections.Counter()
    pending = set()
    for it in items:
        key = (it['size'], md5(it['src'])) if hash_it else (it['size'], os.path.basename(it['src']))
        if key in seen_hash:
            stat['重复内容'] += 1
            continue
        seen_hash[key] = it['src']
        ym = time.strftime('%Y-%m', time.localtime(it['mtime']))
        stem = os.path.splitext(os.path.basename(it['src']))[0][:80]
        if not hash_it:
            # 视频用缓存里的原名（本身是 MD5），便于对账
            stem = os.path.splitext(os.path.basename(it['src']))[0]
        name = '%s.%s' % (stem, it['kind'])
        dst = os.path.join(OUT, sub, ym, name)
        n = 2
        while os.path.exists(dst) or dst in pending:
            dst = os.path.join(OUT, sub, ym, '%s (%d).%s' % (stem, n, it['kind']))
            n += 1
        pending.add(dst)
        out.append({'src': it['src'], 'dst': dst, 'size': it['size'],
                    'mtime': it['mtime'], 'link': it.get('link', False)})
        stat[ym] += 1
    return out, stat


def do_copy(rows):
    ok = fail = linked = 0
    errs = []
    for i, r in enumerate(rows, 1):
        try:
            os.makedirs(os.path.dirname(r['dst']), exist_ok=True)
            if os.path.exists(r['dst']) and os.path.getsize(r['dst']) == r['size']:
                ok += 1
                continue
            if r.get('link'):
                try:
                    os.link(r['src'], r['dst'])
                    os.utime(r['dst'], (r['mtime'], r['mtime']))
                    linked += 1
                    ok += 1
                    continue
                except Exception:
                    pass
            shutil.copy2(r['src'], r['dst'])
            os.utime(r['dst'], (r['mtime'], r['mtime']))
            ok += 1
        except Exception as e:
            fail += 1
            if len(errs) < 10:
                errs.append('%s -> %s' % (r['src'], e))
        if i % 200 == 0:
            print('   已处理 %d/%d' % (i, len(rows)), flush=True)
    print('   其中硬链接 %d 个' % linked)
    return ok, fail, errs


def main():
    print('模式:', '执行' if GO else '预演')
    print('源图:', SRC_IMG)
    print('源视频:', SRC_VID)

    known = load_known()
    print('归集索引已知视频: %d' % len(known))

    imgs, sk1 = collect_images()
    print('\n[图片] 可用 %d 个，跳过 %s' % (len(imgs), dict(sk1)))

    seen = {}
    plan_img, stat_img = plan(imgs, '图片', seen)
    months = sorted(k for k in stat_img if len(k) == 7)
    print('[图片] 去重后 %d 个，重复 %d 个' % (len(plan_img), stat_img['重复内容']))
    print('       月份分布:', [(m, stat_img[m]) for m in months])
    total_img = sum(r['size'] for r in plan_img)
    print('       合计 %.2f GB' % (total_img / 2 ** 30))

    vids, sk2 = collect_videos(known)
    print('\n[视频] 待归档 %d 个，跳过 %s' % (len(vids), dict(sk2)))
    plan_vid, stat_vid = plan(vids, '视频', seen, hash_it=False)
    months = sorted(k for k in stat_vid if len(k) == 7)
    print('[视频] 去重后 %d 个' % len(plan_vid))
    print('       月份分布:', [(m, stat_vid[m]) for m in months])
    total_vid = sum(r['size'] for r in plan_vid)
    link_vid = sum(r['size'] for r in plan_vid if r.get('link'))
    print('[视频] 去重后 %d 个' % len(plan_vid))
    print('       月份分布:', [(m, stat_vid[m]) for m in months])
    print('       合计 %.2f GB（其中 %.2f GB 硬链接，实际不占空间）'
          % (total_vid / 2 ** 30, link_vid / 2 ** 30))

    print('\n目标目录:', OUT)
    print('实际新增占用约 %.2f GB' % ((total_img + total_vid - link_vid) / 2 ** 30))

    if not GO:
        for r in plan_img[:3] + plan_vid[:3]:
            print('  样例:', os.path.relpath(r['dst'], OUT))
        print('\n预演结束，加 --go 执行')
        return

    t0 = time.time()
    ok1, f1, e1 = do_copy(plan_img)
    print('\n[图片] 完成 成功 %d 失败 %d' % (ok1, f1))
    for e in e1:
        print('   !', e)
    ok2, f2, e2 = do_copy(plan_vid)
    print('[视频] 完成 成功 %d 失败 %d' % (ok2, f2))
    for e in e2:
        print('   !', e)

    os.makedirs(OUT, exist_ok=True)
    with open(MANIFEST, 'w', encoding='utf-8') as f:
        json.dump({
            'at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'src_img': SRC_IMG, 'src_vid': SRC_VID,
            'img': [{'src': r['src'], 'dst': os.path.relpath(r['dst'], OUT)} for r in plan_img],
            'vid': [{'src': r['src'], 'dst': os.path.relpath(r['dst'], OUT)} for r in plan_vid],
        }, f, ensure_ascii=False, indent=1)
    print('清单:', MANIFEST)
    print('耗时 %.0f 秒' % (time.time() - t0))


USAGE = """archive_private.py —— 私聊缓存全量归档（只读源，不动缓存）

用法:
    python tools/archive_private.py            预演（只统计，不复制）
    python tools/archive_private.py --go       实际执行（会复制 + 写归档清单.json）

源目录:
    源图  : <qq_root>\\<uin>\\Image\\C2C
    源视频: <qq_root>\\<uin>\\Video
输出目录:
    %s

路径与账号号来自 tools/localcfg.py（环境变量 > tools\\_local_config.json > 默认值）。
""" % OUT


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略直接进 main() 全盘扫描
    # （预演模式不写盘，但会把 QQ 缓存目录整个走一遍，很慢且没意义）。
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    main()
