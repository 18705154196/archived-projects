#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub 仓库同步（Git Data API 兜底版）。

为什么不用 git push：本机 github.com 的 git 端点经中转常会在握手/传输阶段被打断，
而 api.github.com 走同一条中转可用。本脚本只用 HTTPS REST API 上传提交，不依赖 git 端点。

用法：
  python push_via_api.py            # DryRun：不联网、不读令牌，只打印计划
  python push_via_api.py --check    # 只测链路：匿名 GET /rate_limit，验证 api 可达
  python push_via_api.py --execute  # 真正上传（需 _secrets/gh_pat.txt）

目标仓库与可见性：
  --repo NAME   指定远端仓库名（默认 archived-projects-backup）
  --public      创建为公开仓库；若仓库已存在且当前私有，则转为公开
                公开仓从不含内部历史的空仓起步，只上传当前快照（单一初始提交）

中转（hosts + ghrelay）按需启停，不常驻：
  --relay auto（默认） 推送前若无监听则临时启动，推送结束（成功或失败）自动关闭并还原 hosts；
                       若推送前中转本来就开着（用户手动开的），结束时不关。
  --relay on           结束后保持开启
  --relay off          完全不碰中转（假定链路已通）

令牌只从 _secrets/gh_pat.txt 读取，绝不回显、绝不写进仓库文件或提交信息。
"""
import os, sys, json, base64, argparse, subprocess, shutil, socket, time
import urllib.request, urllib.error, ssl

WORK = os.environ.get('GH_WORKSPACE') or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.join(WORK, 'archived-projects')
PAT = os.path.join(WORK, '_secrets', 'gh_pat.txt')
REMOTE_REPO = 'archived-projects-backup'
BRANCH = 'main'
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
API = 'https://api.github.com'
UA = 'archive-maintainer-push/2'

RELAY_DIR = r'C:\软件安装包\GitHub稳定加速'
RELAY_PY = os.path.join(RELAY_DIR, 'ghrelay.py')
RELAY_CTL = os.path.join(RELAY_DIR, 'relay-control.ps1')
RELAY_PORT = 443

GIT_CANDIDATES = [
    r'C:\Program Files\WorkBuddy\resources\vendor\PortableGit\mingw64\bin\git.exe',
    r'C:\Program Files\WorkBuddy\resources\vendor\PortableGit\cmd\git.exe',
    r'C:\Program Files\Git\cmd\git.exe',
    r'C:\Program Files (x86)\Git\cmd\git.exe',
]


def find_git():
    """PATH 不可靠（PowerShell 会话里没有 git），按候选路径兜底。"""
    p = shutil.which('git')
    if p:
        return p
    for c in GIT_CANDIDATES:
        if os.path.exists(c):
            return c
    base = os.path.join(os.path.expanduser('~'), '.workbuddy', 'binaries', 'PortableGit')
    if os.path.isdir(base):
        for dp, _dns, fns in os.walk(base):
            if 'git.exe' in fns and dp.lower().replace('/', '\\').endswith('mingw64\\bin'):
                return os.path.join(dp, 'git.exe')
    return 'git'


GIT = find_git()


def git(args, text=True):
    r = subprocess.run([GIT] + args, cwd=REPO, capture_output=True)
    if text:
        return r.stdout.decode('utf-8', 'replace').strip() if r.returncode == 0 else ''
    return r.stdout if r.returncode == 0 else b''


# ---------------- 中转生命周期（按需启停，不常驻） ----------------
def port_open(port=RELAY_PORT, timeout=1.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def relay_control(action):
    """调用既有运维脚本接管/还原 hosts；它检测到端口已监听会复用，不重复起进程。"""
    if not os.path.exists(RELAY_CTL):
        return False
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                            '-File', RELAY_CTL, '-Action', action],
                           capture_output=True, timeout=180)
        return r.returncode == 0
    except Exception:
        return False


def relay_start():
    """启动中转；返回 Popen（由本进程负责关闭）。已在运行则返回 None。"""
    if port_open():
        return None
    py = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    if not os.path.exists(py):
        py = sys.executable
    flags = 0x00000008 | 0x00000200        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    p = subprocess.Popen([py, RELAY_PY], cwd=RELAY_DIR, creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        if port_open():
            break
        time.sleep(0.5)
    return p


def relay_stop(p):
    """只关本进程起的中转，并还原 hosts，避免"hosts 仍指向 127.0.0.1 但没人监听"。"""
    if p is not None:
        try:
            p.terminate()
            p.wait(timeout=10)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    relay_control('disable')


def req(path, method='GET', body=None, token=None, timeout=30):
    """极简 JSON 请求；显式禁用系统代理（本机走 hosts 指向的本地中转）。"""
    url = API + path if path.startswith('/') else path
    data = None
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': UA,
               'X-GitHub-Api-Version': '2022-11-28'}
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Authorization'] = 'Bearer ' + token
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    rq = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(rq, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {'raw': raw[:200].decode('utf-8', 'replace')}
        return e.code, payload
    except Exception as e:
        return 0, {'error': '%s: %s' % (type(e).__name__, e)}


def req_retry(path, method='POST', body=None, token=None, tries=4,
              codes=(403, 502, 503, 504)):
    """带退避重试：高频 blob 上传会间歇触发滥用保护(403)/网关偶发(502)，
    2026-12-23 实测补传 741 个 blob 中途撞 403，等 20~60 秒重试即可过。"""
    code, res = req(path, method, body, token=token)
    for i in range(tries - 1):
        if code not in codes:
            return code, res
        time.sleep(20 + 20 * i)
        code, res = req(path, method, body, token=token)
    return code, res


def snapshot():
    out = git(['ls-tree', '-r', '-z', 'HEAD'])
    items = []
    for rec in out.split('\0'):
        if not rec:
            continue
        meta, path = rec.split('\t', 1)
        mode, typ, sha = meta.split()
        if typ == 'blob':
            items.append({'path': path, 'mode': mode, 'sha': sha})
    return items


def do_execute(a):
    repo_name = a.repo or REMOTE_REPO
    want_public = bool(a.public)
    if not os.path.exists(PAT):
        print('ERROR: 缺少 %s，无法上传。' % PAT)
        print('       在 GitHub 生成 classic PAT（repo 权限）后写入该文件，再重跑 --execute。')
        return 2
    with open(PAT, encoding='utf-8') as f:
        token = f.read().strip()
    if not token:
        print('ERROR: %s 为空。' % PAT)
        return 2

    code, me = req('/user', token=token)
    if code != 200:
        print('ERROR: 令牌无效或权限不足（GET /user -> %s）%s'
              % (code, me.get('message', '') if isinstance(me, dict) else ''))
        return 2
    owner = me.get('login')
    repo_full = '%s/%s' % (owner, repo_name)
    print('认证通过：owner=%s' % owner)

    code, info = req('/repos/%s' % repo_full, token=token)
    if code == 404:
        desc = '个人自研 Windows 小工具源码归档（已脱敏）' if want_public else '归档项目源码快照（私有）'
        code, created = req('/user/repos', 'POST',
                            {'name': repo_name, 'private': not want_public,
                             'description': desc, 'auto_init': False}, token=token)
        if code not in (200, 201):
            print('ERROR: 创建仓库失败 HTTP=%s' % code)
            return 2
        print('已创建%s仓库 %s' % ('公开' if want_public else '私有', repo_full))
        if not want_public:
            # 私有仓保持原有初始化行为；公开仓从空仓起步，只留一个初始提交
            code, _ = req('/repos/%s/contents/README.md' % repo_full, 'PUT',
                          {'message': 'init',
                           'content': base64.b64encode(b'# archive\n').decode()}, token=token)
            if code not in (200, 201):
                print('ERROR: 初始化 README 失败 HTTP=%s' % code)
                return 2
        info = req('/repos/%s' % repo_full, token=token)[1]
    elif code != 200:
        print('ERROR: 读取仓库信息失败 HTTP=%s' % code)
        return 2
    else:
        if want_public and info.get('private'):
            code, res = req('/repos/%s' % repo_full, 'PATCH', {'private': False}, token=token)
            if code != 200:
                print('ERROR: 转公开失败 HTTP=%s %s'
                      % (code, res.get('message', '') if isinstance(res, dict) else ''))
                return 2
            print('已把既有仓库 %s 转为公开' % repo_full)

    code, ref = req('/repos/%s/git/ref/heads/%s' % (repo_full, BRANCH), token=token)
    parents = []
    if code == 200:
        if a.fresh:
            print('--fresh：忽略远端历史，本次为孤儿提交（完成后强制指向 %s）' % BRANCH)
        else:
            parents = [ref['object']['sha']]
            print('远端 %s 当前=%s' % (BRANCH, ref['object']['sha'][:12]))
    elif code in (404, 409):
        print('远端 %s 尚不存在，将新建' % BRANCH)
        # 空仓库不接受 Git Data API 写 blob（409 Git Repository is empty），
        # 先用 Contents API 落一个 README 作为锚点；若随后是 --fresh 孤儿提交，
        # 该锚点会变成不可达对象，最终历史只剩一个提交。
        readme = os.path.join(REPO, 'README.md')
        try:
            body = open(readme, 'rb').read()
        except OSError:
            body = b'# archive\n'
        code2, r2 = req('/repos/%s/contents/README.md' % repo_full, 'PUT',
                        {'message': 'init',
                         'content': base64.b64encode(body).decode()}, token=token)
        if code2 not in (200, 201, 422):
            print('ERROR: 空仓锚点初始化失败 HTTP=%s %s'
                  % (code2, r2.get('message', '') if isinstance(r2, dict) else ''))
            return 2
        print('空仓已落锚点 README（HTTP=%s）' % code2)
    else:
        print('ERROR: 读取分支失败 HTTP=%s' % code)
        return 2

    files = snapshot()
    # blob 缓存：本地 git blob sha → 远端 blob sha。全局共用（两仓内容相同），
    # 边传边落盘，中断不丢进度。
    cache, cache_path = load_blob_cache(repo_name)
    blob_map = {}
    up = 0
    for i, f in enumerate(files, 1):
        hit = cache.get(f['sha'])
        if hit:
            blob_map[f['path']] = hit
            continue
        data = git(['cat-file', 'blob', f['sha']], text=False)
        code, res = req_retry('/repos/%s/git/blobs' % repo_full, 'POST',
                              {'content': base64.b64encode(data).decode(), 'encoding': 'base64'},
                              token=token)
        if code not in (200, 201):
            print('ERROR: 上传 blob 失败 %s HTTP=%s' % (f['path'], code))
            return 2
        blob_map[f['path']] = res['sha']
        cache[f['sha']] = res['sha']
        up += 1
        if up % 20 == 0:
            save_blob_cache(cache, cache_path)   # 增量落盘：中断后已传的不白费
            print('  上传 blob %d/%d（缓存已落盘）' % (i, len(files)))
    save_blob_cache(cache, cache_path)
    print('  blob 就绪 %d/%d（本次新传 %d，缓存命中 %d）'
          % (len(blob_map), len(files), up, len(files) - up))

    tree_body = {'tree': [{'path': f['path'], 'mode': f['mode'], 'type': 'blob',
                           'sha': blob_map[f['path']]} for f in files]}
    code, tree = req_retry('/repos/%s/git/trees' % repo_full, 'POST', tree_body,
                           token=token, codes=(502, 503, 504))
    if code not in (200, 201) and 'not a valid blob' in json.dumps(tree, ensure_ascii=False):
        # blob 缓存跨仓共用（内容寻址，sha 通用），但对象按仓库隔离。
        # 若目标仓从未上传过这些 blob（例如私有仓先推、公开仓随后推），
        # 命中缓存会跳过上传 → 建树引用了目标仓里不存在的对象 → 422 invalid blob。
        # 兜底：忽略缓存，强制把所有 blob POST 到目标仓（幂等），刷新映射后重试一次。
        print('  ⚠ 目标仓缺失 blob（缓存跨仓共用），强制重传全部 %d 个…' % len(files))
        for i, f in enumerate(files, 1):
            data = git(['cat-file', 'blob', f['sha']], text=False)
            rc, rr = req_retry('/repos/%s/git/blobs' % repo_full, 'POST',
                               {'content': base64.b64encode(data).decode(), 'encoding': 'base64'},
                               token=token)
            if rc not in (200, 201):
                print('ERROR: 补传 blob 失败 %s HTTP=%s' % (f['path'], rc))
                return 2
            blob_map[f['path']] = rr['sha']
            cache[f['sha']] = rr['sha']
            if i % 100 == 0:
                save_blob_cache(cache, cache_path)
                print('  补传 %d/%d' % (i, len(files)))
        save_blob_cache(cache, cache_path)
        tree_body = {'tree': [{'path': f['path'], 'mode': f['mode'], 'type': 'blob',
                               'sha': blob_map[f['path']]} for f in files]}
        code, tree = req_retry('/repos/%s/git/trees' % repo_full, 'POST', tree_body,
                               token=token, codes=(502, 503, 504))
    if code not in (200, 201):
        print('ERROR: 建树失败 HTTP=%s %s' % (code, json.dumps(tree, ensure_ascii=False)[:600]))
        return 2

    msg = (a.message or git(['log', '-1', '--format=%B'])).strip() or 'sync'
    code, com = req('/repos/%s/git/commits' % repo_full, 'POST',
                    {'message': msg, 'tree': tree['sha'], 'parents': parents}, token=token)
    if code not in (200, 201):
        print('ERROR: 建提交失败 HTTP=%s' % code)
        return 2

    if parents:
        code, _ = req('/repos/%s/git/refs/heads/%s' % (repo_full, BRANCH), 'PATCH',
                      {'sha': com['sha'], 'force': True}, token=token)
    else:
        code, _ = req('/repos/%s/git/refs' % repo_full, 'POST',
                      {'ref': 'refs/heads/%s' % BRANCH, 'sha': com['sha']}, token=token)
        if code not in (200, 201):
            # 分支已存在时 GitHub 返回 409 或 422（--fresh / 锚点初始化后）
            # → 强制指到本次的孤儿提交
            code, _ = req('/repos/%s/git/refs/heads/%s' % (repo_full, BRANCH), 'PATCH',
                          {'sha': com['sha'], 'force': True}, token=token)
    if code not in (200, 201):
        print('ERROR: 更新分支失败 HTTP=%s' % code)
        return 2

    print('DONE: %s -> %s@%s（%d 文件）' % (repo_full, BRANCH, com['sha'][:12], len(files)))
    return 0


def cache_paths(repo_name):
    """全局 blob 缓存 + 兼容旧的分仓库缓存。

    blob SHA 是内容哈希：同一份内容的 sha 在私有仓/公开仓完全相同（实测 649/649），
    远端 blob 也跨仓共享。所以缓存必须全局共用，否则公开仓要把私有仓传过的
    651 个 blob 再传一遍——这正是"归档慢"的根因之一。
    """
    return (os.path.join(TOOLS_DIR, '_blobcache_blobs.json'),
            os.path.join(TOOLS_DIR, '_blobcache_%s.json' % repo_name))


def load_blob_cache(repo_name):
    """读全局缓存，并把【所有】历史分仓缓存并入（全局优先）。

    早期缓存按仓库名分开存（_blobcache_<repo>.json）。若只按当前 repo 名去找，
    就会漏掉别仓已传过的 blob：公开仓首推时全局缓存还没生成，而私有仓的 649 条
    缓存在 _blobcache_archived-projects-backup.json 里，按 repo 名拼出来的是
    _blobcache_archived-projects.json（不存在），于是 651 个全量重传。
    修复：扫目录把所有 _blobcache_*.json 都并进来，sha 内容寻址跨仓通用。
    """
    shared, _legacy = cache_paths(repo_name)
    cache = {}
    names = sorted(n for n in os.listdir(TOOLS_DIR)
                   if n.startswith('_blobcache_') and n.endswith('.json'))
    base = os.path.basename(shared)
    if base in names:                 # 全局缓存最后读，优先级最高
        names.remove(base)
        names.append(base)
    for n in names:
        p = os.path.join(TOOLS_DIR, n)
        try:
            with open(p, encoding='utf-8') as f:
                cache.update(json.load(f))
        except Exception:
            pass
    return cache, shared


def save_blob_cache(cache, path):
    """增量落盘：临时文件 + 原子替换，中断也不写坏缓存。

    旧版在整个循环跑完才 dump 一次，中途被停（如公开仓停在 163/651）
    已上传的 blob 全部白传。改成边传边存。
    """
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cache, f)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--execute', action='store_true')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--relay', choices=['auto', 'on', 'off'], default='auto')
    ap.add_argument('--repo', default='', help='远端仓库名（默认 %s）' % REMOTE_REPO)
    ap.add_argument('--public', action='store_true',
                    help='创建/转为公开仓库（默认私有）')
    ap.add_argument('--message', default='', help='覆盖本次提交信息（默认取本地 HEAD）')
    ap.add_argument('--fresh', action='store_true',
                    help='本次提交不带父提交（孤儿），用于公开仓清掉内部历史')
    a = ap.parse_args()
    target_repo = a.repo or REMOTE_REPO

    if a.check:
        started = None
        if a.relay != 'off' and not port_open():
            started = relay_start()
            if started is not None:
                relay_control('enable')
        code, body = req('/rate_limit')
        print('=== 链路自检（匿名） ===')
        print('git 解析=%s' % GIT)
        print('api.github.com HTTP=%s' % code)
        if code == 200:
            core = body.get('resources', {}).get('core', {})
            print('核心配额：limit=%s remaining=%s' % (core.get('limit'), core.get('remaining')))
            print('结论：api 链路可用。')
        else:
            print('结论：api 不可用。中转未运行时 github 无法出网，可加 --relay on 再试。')
        if started is not None:
            relay_stop(started)
            print('（本次临时启动的中转已关闭）')
        return 0 if code == 200 else 2

    files = snapshot()
    head = git(['rev-parse', '--short', 'HEAD'])
    branch = git(['rev-parse', '--abbrev-ref', 'HEAD']) or '(detached)'
    msg = (a.message or git(['log', '-1', '--format=%B'])).strip().splitlines()
    print('=== GitHub 同步 %s ===' % ('EXECUTE' if a.execute else 'DryRun'))
    print('本地 HEAD=%s 分支=%s（上传到远端 %s）' % (head, branch, BRANCH))
    print('目标仓库=%s 文件数=%d 可见性=%s'
          % (target_repo, len(files), 'public' if a.public else 'private'))
    print('git=%s' % GIT)
    if msg:
        print('提交信息首行=%s' % msg[0])
    if not a.execute:
        print('DryRun：未联网、未读令牌。加 --check 测链路，加 --execute 真正上传。')
        print('中转策略=%s（auto=用完即关）' % a.relay)
        return 0

    if not os.path.exists(PAT):
        print('ERROR: 缺少 %s，无法上传，未启动中转。' % PAT)
        print('       在 GitHub 生成 classic PAT（repo 权限）后写入该文件，再重跑 --execute。')
        return 2

    started = None
    if a.relay != 'off':
        started = relay_start()
        if started is None:
            print('中转已在运行，复用（结束后不关闭）')
        else:
            print('已临时启动中转 PID=%s，接管 hosts…' % started.pid)
            relay_control('enable')
    try:
        return do_execute(a)
    finally:
        if started is not None and a.relay == 'auto':
            relay_stop(started)
            print('已关闭临时中转并还原 hosts')


if __name__ == '__main__':
    sys.exit(main())
