# -*- coding: utf-8 -*-
"""按 LinkSwift 里夸克分享页的实现，直接探测「不转存」取直链。"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

# 绿色包自带 cdp.py（纯标准库）；不在包里时回退到本机技能目录
_HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.exists(os.path.join(_HERE, "cdp.py")):
    sys.path.insert(0, _HERE)
else:
    sys.path.insert(0, r"C:\Users\Administrator\.workbuddy\skills\browser-automation-cdp\scripts")
from cdp import CDPClient

PORT = 9333
PWD_ID = "d6d6fd4a9a07"
STOKEN = "R0WRTCRMFWG2JgNVBOrIPuiXvsZneQWY8p4Zjq5uuAM="  # 兜底：登录前抓到的旧值
ROOT_FID = "REDACTED_HEX_VALUE"
_PAGE_CACHE = {}


def page_info():
    """登录/刷新后 stoken 会变，运行时从分享页 React props 现取，避免用过期值。"""
    if _PAGE_CACHE:
        return _PAGE_CACHE
    c = CDPClient(port=PORT, timeout=20)
    c.ensure_page(url_contains="pan.quark.cn")
    expr = """(function(){
      var d=document.getElementsByClassName('file-list')[0];
      if(!d) return JSON.stringify({err:'no-list'});
      var k=Object.keys(d).filter(function(x){return /^__reactFiber|^__reactInternalInstance/.test(x)})[0];
      var f=k?d[k]:null, g=0, p=null;
      while(f && g++<40){ if(f.memoizedProps && f.memoizedProps.list){p=f.memoizedProps;break;} f=f.return; }
      return JSON.stringify({stoken:p?(p.stoken||''):'',
        root_fid:(p&&p.list&&p.list[0])?p.list[0].fid:'',
        root_name:(p&&p.list&&p.list[0])?String(p.list[0].file_name||''):'',
        pwd_id:location.pathname.match(/\\/(?:s|share)\\/([a-zA-Z0-9]+)/)?.[1]||''});
    })()"""
    v = c.send("Runtime.evaluate", {"expression": expr, "returnByValue": True})["result"].get("value")
    c.close()
    _PAGE_CACHE.update(json.loads(v))
    return _PAGE_CACHE


def current_stoken():
    return page_info().get("stoken") or STOKEN


def current_root_fid():
    return page_info().get("root_fid") or ROOT_FID


def current_root_name():
    """分享页最外层那个总文件夹的名字（用于还原本地目录结构）。"""
    return page_info().get("root_name") or ""


def current_pwd_id():
    return page_info().get("pwd_id") or PWD_ID
UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) quark-cloud-drive/3.20.0 Chrome/112.0.5615.165 "
         "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch")


def cookies():
    c = CDPClient(port=PORT, timeout=20)
    c.ensure_page(url_contains="pan.quark.cn")
    res = c.send("Network.getCookies", {"urls": [
        "https://pan.quark.cn/", "https://drive-pc.quark.cn/", "https://drive-h.quark.cn/"]})
    c.close()
    jar = {}
    for k in res.get("cookies", []):
        jar[k["name"]] = k["value"]
    return jar


def req(url, payload=None, ck=None, ua=UA_PC, referer="https://pan.quark.cn/"):
    h = {"User-Agent": ua, "Referer": referer,
         "Accept": "application/json, text/plain, */*",
         "Origin": "https://pan.quark.cn"}
    if ck:
        h["Cookie"] = "; ".join("%s=%s" % (k, v) for k, v in ck.items())
    body = None
    if payload is not None:
        h["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    r = urllib.request.Request(url, data=body, headers=h, method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(r, timeout=30) as f:
            return f.status, json.loads(f.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw[:400]


def detail(ck, pdir_fid, stoken=None):
    q = urllib.parse.urlencode({
        "pr": "ucpro", "fr": "pc", "uc_param_str": "",
        "pwd_id": current_pwd_id(), "stoken": stoken or current_stoken(), "pdir_fid": pdir_fid,
        "force": "0", "_page": "1", "_size": "50",
        "_sort": "file_type:asc,updated_at:desc",
        "__dt": int(time.time() * 1000 % 100000), "__t": int(time.time()),
    })
    return req("https://drive-h.quark.cn/1/clouddrive/share/sharepage/detail?" + q, ck=ck)


def download_links(ck, items, pwd_id=None, stoken=None):
    url = "https://drive-pc.quark.cn/1/clouddrive/file/download?entry=ft&fr=pc&pr=ucpro"
    payload = {
        "fids": [i["fid"] for i in items],
        "fids_token": [i["share_fid_token"] for i in items],
        "pwd_id": pwd_id or current_pwd_id(), "stoken": stoken or current_stoken(),
    }
    return req(url, payload, ck)


if __name__ == "__main__":
    ck = cookies()
    print("cookie keys:", sorted(ck.keys()))
    code, d = detail(ck, ROOT_FID)
    print("detail status:", code)
    if isinstance(d, dict):
        print("detail code:", d.get("code"), "msg:", str(d.get("message"))[:120])
        data = d.get("data") or {}
        lst = data.get("list") if isinstance(data, dict) else None
        print("list count:", len(lst) if isinstance(lst, list) else "N/A")
        if isinstance(lst, list):
            for f in lst[:12]:
                print("  ", f.get("fid"), "|", str(f.get("file_name"))[:45],
                      "|", f.get("size"), "| file=", f.get("file"),
                      "| tok=", str(f.get("share_fid_token"))[:12])
            with open("quark_files.json", "w", encoding="utf-8") as fp:
                json.dump(lst, fp, ensure_ascii=False, indent=1)
    else:
        print(d)
