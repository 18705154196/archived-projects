#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub 私有仓库同步（Git Data API 兜底版）。

为什么不用 git push：本机 github.com 的 git 端点经中转常会在握手/传输阶段被打断，
而 api.github.com 走同一条中转可用。本脚本只用 HTTPS REST API 上传提交，不依赖 git 端点。

用法：
  python push_via_api.py            # DryRun：不联网、不读令牌，只打印计划
  python push_via_api.py --check    # 只测链路：匿名 GET /rate_limit，验证 api 可达
  python push_via_api.py --execute  # 真正上传（需 _secrets/gh_pat.txt）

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


def do_execute():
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
    repo_full = '%s/%s' % (owner, REMOTE_REPO)
    print('认证通过：owner=%s' % owner)

    code, info = req('/repos/%s' % repo_full, token=token)
    if code == 404:
        code, created = req('/user/repos', 'POST', {'name': REMOTE_REPO, 'private': True,
                                                    'description': '归档项目源码快照（私有）'}, token=token)
        if code not in (200, 201):
            print('ERROR: 创建仓库失败 HTTP=%s' % code)
            return 2
        print('已创建私有仓库 %s' % repo_full)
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

    code, ref = req('/repos/%s/git/ref/heads/%s' % (repo_full, BRANCH), token=token)
    parents = []
    if code == 200:
        parents = [ref['object']['sha']]
        print('远端 %s 当前=%s' % (BRANCH, ref['object']['sha'][:12]))
    elif code in (404, 409):
        print('远端 %s 尚不存在，将新建' % BRANCH)
    else:
        print('ERROR: 读取分支失败 HTTP=%s' % code)
        return 2

    files = snapshot()
    blob_map = {}
    for i, f in enumerate(files, 1):
        data = git(['cat-file', 'blob', f['sha']], text=False)
        code, res = req('/repos/%s/git/blobs' % repo_full, 'POST',
                        {'content': base64.b64encode(data).decode(), 'encoding': 'base64'},
                        token=token)
        if code not in (200, 201):
            print('ERROR: 上传 blob 失败 %s HTTP=%s' % (f['path'], code))
            return 2
        blob_map[f['path']] = res['sha']
        if i % 20 == 0 or i == len(files):
            print('  blob %d/%d' % (i, len(files)))

    tree_body = {'tree': [{'path': f['path'], 'mode': f['mode'], 'type': 'blob',
                           'sha': blob_map[f['path']]} for f in files]}
    code, tree = req('/repos/%s/git/trees' % repo_full, 'POST', tree_body, token=token)
    if code not in (200, 201):
        print('ERROR: 建树失败 HTTP=%s' % code)
        return 2

    msg = git(['log', '-1', '--format=%B']).strip() or 'sync'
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
        print('ERROR: 更新分支失败 HTTP=%s' % code)
        return 2

    print('DONE: %s -> %s@%s（%d 文件）' % (repo_full, BRANCH, com['sha'][:12], len(files)))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--execute', action='store_true')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--relay', choices=['auto', 'on', 'off'], default='auto')
    a = ap.parse_args()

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
    msg = git(['log', '-1', '--format=%B']).strip().splitlines()
    print('=== GitHub 同步 %s ===' % ('EXECUTE' if a.execute else 'DryRun'))
    print('本地 HEAD=%s 分支=%s（上传到远端 %s）' % (head, branch, BRANCH))
    print('目标仓库=%s 文件数=%d' % (REMOTE_REPO, len(files)))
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
        return do_execute()
    finally:
        if started is not None and a.relay == 'auto':
            relay_stop(started)
            print('已关闭临时中转并还原 hosts')


if __name__ == '__main__':
    sys.exit(main())
