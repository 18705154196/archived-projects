/**
 * QQ 视频归集机器人 —— OneBot v11 版（对接 NapCat 协议端）
 *
 * 背景：icqq@0.6.10（2024 旧协议）已被腾讯服务端拒绝（二维码下发 retcode=1），
 *       故改用 NapCat（真·官方 NTQQ 协议，无头运行）。本文件只负责：
 *       连 NapCat 的 OneBot WebSocket → 收群消息 → 展开合并转发 → 取视频 → 下载/拷贝
 *       → 调 `qqvc proto-record` 归并入 output_dir（D 盘）→ 清理临时文件。
 *
 * 磁盘原则：所有视频产物默认放 D 盘（inbox 与 output_dir 都在 D 盘），不占 C 盘。
 *
 * 准备工作（一次性）：
 *   1. 启动器会自动定位 napcat 目录下的 NapCatWinBootMain.exe 并拉起 QQ 内核
 *   2. 运行 napcat 目录里的启动 bat → 浏览器打开 http://127.0.0.1:6099 扫码登录
 *   3. 在 NapCat WebUI「网络配置」里新建一个 WebSocket 服务器，端口建议 3001
 *
 * 用法：
 *   node bot.js                        # 连默认 ws://127.0.0.1:3001
 *   ONEBOT_WS_URL=ws://127.0.0.1:3001 ONEBOT_TOKEN=xxx node bot.js
 *   GROUPS="怪物猎人养老联机群,怪猎幼稚园" node bot.js   # 只收这些群
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { spawnSync } = require("child_process");
const axios = require("axios");
const LinkPool = require("./links");
const AutoFwd = require("./autofwd");
const NeedsLink = require("./needslink");
let WebSocket;
try {
  WebSocket = require("ws");
} catch (e) {
  console.error("✗ 未找到 ws，请先 `npm install ws`。", e.message);
  process.exit(1);
}

const REPO_ROOT = path.resolve(__dirname, "..");

// 关键：清掉会话继承下来的 WorkBuddy 代理，否则 Node/axios 下载腾讯 CDN 会被代理劫持（502/超时），
// 而且 QQNT 拉媒体也走代理会失败。本地 OneBot(127.0.0.1) 不受影响。
for (const k of ["HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"]) {
  delete process.env[k];
}

// inbox：下载/拷贝的中转目录。
// 跨机自适应：优先 QQVC_INBOX 环境变量 → D 盘 → F 盘 → 程序目录/data。
// 绝不能写死盘符——换笔记本后 D 盘可能不存在，bot 会把文件下载到不存在的盘上。
function resolveInbox() {
  const env = process.env.QQVC_INBOX;
  if (env) return path.resolve(env);
  const cands = [
    path.join("D:\\", "qq-video-collector", "inbox"),
    path.join("F:\\", "qq-video-collector", "inbox"),
    path.join(REPO_ROOT, "data", "inbox"),
  ];
  for (const c of cands) {
    const drive = path.parse(c).root;
    try {
      if (drive && !fs.existsSync(drive)) continue;
      fs.mkdirSync(c, { recursive: true });
      return c;
    } catch (e) { /* 试下一个 */ }
  }
  const fallback = path.join(REPO_ROOT, "data", "inbox");
  fs.mkdirSync(fallback, { recursive: true });
  return fallback;
}
const INBOX = resolveInbox();
// 把 INBOX 注入子模块（避免各模块重复解析路径导致两套逻辑漂移）
try {
  NeedsLink.setInbox(INBOX);
  AutoFwd.setInbox(INBOX);
} catch (_) { /* 子模块未加载时忽略 */ }

// Python 解释器：用于调用归并脚本。
// 跨机自适应：QQVC_PYTHON → 便携版自带 runtime → 系统 PATH。
// （旧版本写死了本机 WorkBuddy venv 的绝对路径，换笔记本必然失效。）
function resolvePython() {
  if (process.env.QQVC_PYTHON) return process.env.QQVC_PYTHON;
  const cands = [
    path.join(REPO_ROOT, "runtime", "python", "python.exe"),
    path.join(REPO_ROOT, "..", "runtime", "python", "python.exe"),
  ];
  for (const c of cands) {
    try { if (fs.existsSync(c)) return path.resolve(c); } catch (e) { }
  }
  return "python"; // 交给系统 PATH
}
const PYTHON = resolvePython();

const WS_URL = process.env.ONEBOT_WS_URL || "ws://127.0.0.1:3001";
const TOKEN = process.env.ONEBOT_TOKEN || "";
// 目标 QQ 号：启动器选定并经用户授权的账号。
// bot 连上后必须校验实际登录的号 == 这个号，不符就拒绝抓取，
// 避免"随便什么账号都去提取"（内核可能因残留/多开登上别的号）。
const TARGET_QQ = String(process.env.QQVC_TARGET_QQ || "").trim();

// 群白名单：GROUPS 环境变量（逗号分隔，群名或群号）。为空 = 收所有群。
const GROUPS = (process.env.GROUPS || "")
  .split(",").map((s) => s.trim()).filter(Boolean);

// 每次群历史扫描最多回溯多少条消息。
// ★ 必须足够大：群里的合并转发常常在很早的位置，实测 count=50 会完全漏掉
//   （本群 seq=[QQ号已脱敏] 的转发含 17 个带直链视频，落在 50 条窗口外）。
const GROUP_HISTORY_MAX = Number(process.env.QQVC_GROUP_HISTORY_MAX) || 1000;

fs.mkdirSync(INBOX, { recursive: true });

function groupAllowed(name, id) {
  if (!GROUPS.length) return true;
  return GROUPS.some((g) => g === String(id) || (name && name.includes(g)));
}

// ---------------------------------------------------------------------------
// OneBot v11 WebSocket 客户端（带 echo 匹配与自动重连）
// ---------------------------------------------------------------------------
class OneBotClient {
  constructor(url, token) {
    this.url = url;
    this.token = token;
    this.echoSeq = 0;
    this.pending = new Map(); // echo -> {resolve, reject, timer}
    this.groupCache = new Map(); // group_id -> group_name
    this.handlers = [];
  }

  onMessage(fn) {
    this.handlers.push(fn);
  }

  connect() {
    this.ws = new WebSocket(this.url, {
      headers: this.token ? { Authorization: `Bearer ${this.token}` } : {},
    });
    this.ws.on("open", () => {
      console.log(`✓ 已连接 OneBot 服务端：${this.url}`);
    });
    this.ws.on("message", (raw) => {
      let data;
      try {
        data = JSON.parse(raw.toString());
      } catch (_) {
        return;
      }
      if (data.echo && this.pending.has(data.echo)) {
        const p = this.pending.get(data.echo);
        clearTimeout(p.timer);
        this.pending.delete(data.echo);
        if (data.status === "failed" || (data.retcode && data.retcode !== 0)) {
          p.reject(new Error(`API 失败 retcode=${data.retcode} ${(data.message || data.wording || "")}`));
        } else {
          p.resolve(data.data);
        }
        return;
      }
      if (data.post_type) {
        for (const fn of this.handlers) {
          try {
            fn(data);
          } catch (e) {
            console.warn("  ⚠ 事件处理出错:", e.message);
          }
        }
      }
    });
    this.ws.on("close", () => {
      console.log(`[断开] 与 ${this.url} 的连接关闭，5 秒后重连…`);
      setTimeout(() => this.connect(), 5000);
    });
    this.ws.on("error", (e) => {
      console.warn(`[连接错误] ${e.message}（NapCat 没开？请确认 WebUI 里已建 WebSocket 服务器，端口 3001）`);
    });
  }

  call(action, params = {}, timeoutMs = 120000) {
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        return reject(new Error("WebSocket 未连接"));
      }
      const echo = `e${++this.echoSeq}`;
      const timer = setTimeout(() => {
        this.pending.delete(echo);
        reject(new Error(`API 超时: ${action}`));
      }, timeoutMs);
      this.pending.set(echo, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ action, params, echo }));
    });
  }

  /** 等待 WebSocket 真正连上（connect() 是异步的，立即 call 会失败）。 */
  async waitReady(timeoutMs = 30000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) return true;
      await new Promise((r) => setTimeout(r, 300));
    }
    return false;
  }

  async groupName(groupId) {
    if (this.groupCache.has(groupId)) return this.groupCache.get(groupId);
    try {
      const info = await this.call("get_group_info", { group_id: groupId }, 15000);
      const name = (info && (info.group_name || info.remark)) || String(groupId);
      this.groupCache.set(groupId, name);
      return name;
    } catch (_) {
      return String(groupId);
    }
  }
}

// ---------------------------------------------------------------------------
// 递归收集一条消息（含嵌套合并转发）里的所有视频段
// OneBot 视频段: {type:'video', file_id|file, ...}
// OneBot 转发段: {type:'forward', data:{id}} 或 NapCat 的 {type:'forward', id}
// ---------------------------------------------------------------------------
async function extractVideos(bot, segments, out, depth = 0) {
  if (depth > 12) return; // 防御性：避免异常无限递归
  for (const seg of segments || []) {
    const type = seg && seg.type;
    if (type === "video") {
      const fid = seg.file_id || seg.file || (seg.data && (seg.data.file_id || seg.data.file));
      if (fid) {
        const url = seg.url || (seg.data && seg.data.url) || null;
        // 同一 fid 在不同嵌套层可能出现多次，url 形态不同
        // （一层给 CDN 直链，另一层只给本地预测路径）。这里按 fid 聚合，
        // 优先保留可直连的 http 直链。
        const key = String(fid);
        const exist = out.find((x) => x.fidKey === key);
        const isHttp = !!(url && /^https?:\/\//i.test(url));
        if (exist) {
          if (isHttp && !exist.isHttp) {
            exist.url = url;
            exist.isHttp = true;
          }
          exist.sender = exist.sender || seg._sender || seg.sender || null;
          exist.time = exist.time || seg._time || seg.time || null;
          continue;
        }
        out.push({
          fid,
          fidKey: key,
          url,
          isHttp,
          fromForward: depth > 0, // 来自合并转发内层：get_file 无效，别浪费 25s
          sender: seg._sender || seg.sender || null,
          time: seg._time || seg.time || null,
        });
      }
    } else if (type === "forward" || type === "node") {
      // NapCat 在「转发给自己」的私聊里，会把转发内容内联在 data.content 里
      // （每项是 {self_id,user_id,time,message_id,message:[...]}），
      // 这时无需再调 get_forward_msg（服务端对内层会返回 1200 已过期）。
      const resid =
        seg.id || seg.resid ||
        (seg.data && (seg.data.id || seg.data.resid));
      const inline = seg.data && Array.isArray(seg.data.content) ? seg.data.content : null;
      if (inline && inline.length) {
        const beforeInline = out.length;
        for (const node of inline) {
          if (!node) continue;
          const sender =
            (node.sender && (node.sender.nickname || node.sender.user_id)) ||
            (node.nickname || node.user_id) || null;
          const time = node.time || node.date || null;
          const child = (node.message || node.content || []).map((s) => ({
            ...s,
            _sender: s._sender || sender,
            _time: s._time || time,
          }));
          await extractVideos(bot, child, out, depth + 1);
        }
        // ★ 关键：inline 里的内层视频，url 往往只是**本地预测路径**
        //   （d:\...\nt_qq\客户端本地数据目录\Video\...），文件并不存在；
        //   而 get_forward_msg 返回的同一批视频可能带 **CDN 直链**。
        //   实测 forward#1 就是这样：inline 无直链，get_forward_msg 有直链。
        //   所以 inline 提取完、发现"没拿到任何直链"时，必须回退去调
        //   get_forward_msg 补直链，否则这批视频永远抓不到。
        const hasHttp = out.slice(beforeInline).some((x) => x.isHttp);
        if (!hasHttp && resid) {
          try {
            const nodes = await bot.call("get_forward_msg", { message_id: resid }, 60000);
            const list = Array.isArray(nodes) ? nodes : (nodes && nodes.messages) || [];
            for (const node of list) {
              const sender =
                (node.sender && (node.sender.nickname || node.sender.user_id)) ||
                (node.nickname || node.user_id) || null;
              const time = node.time || node.date || null;
              const child = (node.message || node.content || []).map((s) => ({
                ...s,
                _sender: s._sender || sender,
                _time: s._time || time,
              }));
              await extractVideos(bot, child, out, depth + 1);
            }
          } catch (e) {
            // 1200 已过期等失败都属正常，忽略
          }
        }
        continue;
      }
      if (!resid) continue;
      try {
        const nodes = await bot.call("get_forward_msg", { message_id: resid }, 60000);
        const list = Array.isArray(nodes) ? nodes : (nodes && nodes.messages) || [];
        for (const node of list) {
          const sender =
            (node.sender && (node.sender.nickname || node.sender.user_id)) || node.nickname || null;
          const time = node.time || node.date || null;
          const child = (node.content || node.message || []).map((s) => ({
            ...s,
            _sender: s._sender || sender,
            _time: s._time || time,
          }));
          await extractVideos(bot, child, out, depth + 1);
        }
      } catch (e) {
        console.warn(`  ⚠ 展开转发失败 (${resid}): ${e.message}`);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// 取回一个视频：按优先级尝试
//   1) item.url 若已是本地存在的文件 → 直接拷贝
//   2) get_file（NapCat 标准动作，会触发 NTQQ 下载并返回本地路径）→ 拷贝
//   3) item.url 若是 http(s) 直链 → axios 直连下载（已清代理）
//   4) 都不行 → 记为「无法抓取」（多为合并转发里的视频，QQ 服务端不提供下载源）
// 成功后写 meta、调 qqvc proto-record 归并，清理临时文件。
// ---------------------------------------------------------------------------
function isLocalPath(u) {
  return typeof u === "string" && /^([a-zA-Z]:[\\/]|\\\\|\/)/.test(u.trim());
}

// 用原生 http/https 直连下载（不走任何代理），跟随 302 重定向。
// 实测腾讯 multimedia.nt.qq.com.cn 直链必须带 UA + Referer 才能正常返回。
function downloadToFile(url, dest, redirects = 0) {
  return new Promise((resolve, reject) => {
    if (redirects > 5) return reject(new Error("重定向次数过多"));
    let u;
    try { u = new URL(url); } catch (e) { return reject(new Error("URL 非法: " + url)); }
    const mod = u.protocol === "http:" ? require("http") : require("https");
    const req = mod.get(
      u,
      {
        headers: {
          "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) QQ/9.9.33",
          Referer: "https://im.qq.com/",
        },
      },
      (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          res.resume();
          const next = new URL(res.headers.location, url).toString();
          return downloadToFile(next, dest, redirects + 1).then(resolve, reject);
        }
        if (res.statusCode !== 200) {
          res.resume();
          return reject(new Error("HTTP " + res.statusCode));
        }
        const ws = fs.createWriteStream(dest);
        res.pipe(ws);
        ws.on("finish", () => resolve());
        ws.on("error", reject);
        res.on("error", reject);
      }
    );
    req.on("error", reject);
    req.setTimeout(120000, () => req.destroy(new Error("下载超时")));
  });
}

async function tryGetFile(bot, fid) {
  // 转发视频常触发 downloadRichMedia 后挂起/超时，故给较短超时，失败就快速放弃
  for (const params of [{ file: fid }, { file_id: fid }]) {
    try {
      const r = await bot.call("get_file", params, 25000);
      if (r && r.file && fs.existsSync(r.file)) return r.file;
      if (r && r.url && isLocalPath(r.url) && fs.existsSync(r.url)) return r.url;
    } catch (_) { /* 试下一种 */ }
  }
  return null;
}

async function downloadAndRecord(bot, item, ctx) {
  const { groupName, groupId } = ctx;
  const fid = String(item.fid);
  // fid 本身通常已带 .mp4，先剥掉扩展名再拼，避免出现 xxx.mp4.mp4
  const safeFid = (fid.replace(/[{}\\/:*?"<>|\s]/g, "").replace(/\.[A-Za-z0-9]{1,5}$/, "") || "vid").slice(0, 40);
  const ts = new Date().toISOString().replace(/[-:TZ.]/g, "").slice(0, 14);
  const ext = ".mp4"; // NTQQ 群视频基本都是 mp4
  const base = path.join(INBOX, `${ts}_${safeFid}${ext}`);

  // 已完成标记（按 fid 去重），避免重启后重复下载大文件
  const donePath = path.join(INBOX, "done.json");
  let done = {};
  try { if (fs.existsSync(donePath)) done = JSON.parse(fs.readFileSync(donePath, "utf-8")); } catch (_) {}
  if (done[fid]) {
    console.log(`  ↺ 已处理过，跳过 ${safeFid}`);
    return "skip";
  }
  if (fs.existsSync(base)) {
    console.log(`  ↺ 已在 inbox，跳过 ${safeFid}`);
    return "skip";
  }

  let localFile = null;
  const url = item.url || null;
  const isHttp = !!(url && /^https?:\/\//i.test(url));

  // 1) url 已指向本地真实文件（QQNT 已缓存好的）
  if (url && isLocalPath(url) && fs.existsSync(url)) localFile = url;

  // 2) url 是 CDN 直链 → 直接下载（转发给自己的消息里，NapCat 会给出可用直链）
  //    注意：get_file 对转发视频会挂起，故直链优先，get_file 降级为最后手段。

  const tmp = base + ".part";
  let ok = false;
  try {
    if (localFile) {
      fs.copyFileSync(localFile, tmp);
      ok = true;
    } else if (isHttp) {
      await downloadToFile(url, tmp);
      ok = true;
    } else {
      // 3) 兜底：get_file 触发 QQNT 下载并返回本地路径。
      //    仅对「顶层普通视频」有意义——它会挂起 25s 且大概率失败。
      //    合并转发内层的视频 get_file 一律 1200 file not found，直接跳过，
      //    否则 N 个无直链视频 =25s × N 的空转。
      if (!item.fromForward) {
        try { localFile = await tryGetFile(bot, fid); } catch (_) {}
      }
      if (localFile) {
        fs.copyFileSync(localFile, tmp);
        ok = true;
      }
    }
  } catch (e) {
    try { fs.unlinkSync(tmp); } catch (_) {}
    console.warn(`  ✗ 视频落盘失败 (${safeFid}): ${e.message}`);
  }

  if (!ok) {
    // 转发视频常见：服务器不提供下载源。记录到 unfetchable.jsonl 便于排查/人工补救。
    const rec = {
      ts: new Date().toISOString(),
      group: groupName, group_id: groupId,
      fid, url: url || null,
      sender: item.sender || null, time: item.time || null,
      reason: localFile ? "copy_failed" : (isHttp ? "download_failed" : "no_downloadable_source"),
    };
    const logPath = path.join(INBOX, "unfetchable.jsonl");
    fs.mkdirSync(INBOX, { recursive: true });
    // 按 fid 去重重写，避免每次重跑都追加同一批记录把文件撑爆。
    // 注意：这只是「本轮仍拿不到」的记录，不等于永久判决——下次重跑若拿到
    // 直链会自动解禁重试（见 mergeByFid / backfillPrivate 的解禁逻辑）。
    const existing = loadUnfetchable();
    existing.set(String(fid), rec);
    const lines = [];
    for (const r of existing.values()) lines.push(JSON.stringify(r));
    fs.writeFileSync(logPath, lines.join("\n") + "\n", "utf-8");
    console.warn(`  ⚠ 无法抓取视频 (${safeFid})：${isHttp ? "直链下载失败" : "QQ 服务端不提供下载源"}，已记入 ${logPath}`);
    return "unfetchable";
  }

  // 下载完成：.part → 正式文件名
  try { fs.renameSync(tmp, base); } catch (e) { console.warn("  ⚠ 重命名失败:", e.message); }
  const size = fs.statSync(base).size;
  console.log(`  ↓ 已取得视频 ${safeFid}  ${Math.round(size / 1024)} KB  → ${path.basename(base)}`);

  // 3) 写 meta
  const meta = {
    group_name: groupName,
    group_id: groupId,
    sender: item.sender || null,
    time: item.time || null,
    fid,
    source: "napcat",
  };
  fs.writeFileSync(base + ".meta.json", JSON.stringify(meta, null, 2), "utf-8");

  // 4) 调用 qqvc 归并（best-effort：失败保留 inbox 原文件待手动补）
  const date = new Date().toISOString().slice(0, 10);
  const r = spawnSync(
    PYTHON,
    [
      "-m", "qqvc", "proto-record", base,
      "--group", groupName || "协议端",
      "--date", date,
      "--orig", fid,
    ],
    { cwd: REPO_ROOT, encoding: "utf-8", windowsHide: true, env: { ...process.env, PYTHONPATH: path.join(REPO_ROOT, "src") } }
  );
  if (r.status !== 0) {
    console.warn(`  ⚠ 归并失败（已保留 inbox 原文件），稍后可跑 \`qqvc proto\` 重试：${r.stderr || r.stdout || ""}`);
  } else {
    // 归并成功（已落到 D 盘归档），清理 inbox 临时文件
    try { fs.unlinkSync(base); } catch (_) {}
    try { fs.unlinkSync(base + ".meta.json"); } catch (_) {}
    done[fid] = { at: new Date().toISOString(), group: groupName, size };
    try { fs.writeFileSync(donePath, JSON.stringify(done, null, 2), "utf-8"); } catch (_) {}
  }
  return "ok";
}

// ---------------------------------------------------------------------------
// 拉取某个群的历史消息（尽量全量）。
//
// ★ 为什么不能用 count=50：
//   实测 NapCat 的 get_group_msg_history 支持 count 到 1000+（本群 506 条
//   全能取到），而 count=50 只能拿到最近 50 条。
//   问题在于**群里的合并转发（forward 段）常常在很早的位置**——
//   实测本群 seq=[QQ号已脱敏]（09:24）的转发里有 17 个带直链的视频，
//   它落在 50 条窗口之外 → 群扫描完全看不到 → 一个都抓不到。
//   这正是"群里明明有视频，输出目录却只有'转发给自己'"的根因。
//
// 做法：一次性用大 count 拉全量（分批 count 递减直到取不满，说明到底了）。
//   注意 message_seq 不能用来翻页——实测它非单调（同一批里 seq 从
//   30544858 到 2100312445 乱跳），拿它当游标会直接报 retcode=1200。
// ---------------------------------------------------------------------------
async function fetchGroupHistory(bot, gid, maxCount) {
  const out = [];
  const seen = new Set();
  const CHUNK = maxCount; // 实测 NapCat 一次给足最省事：count=200 只回 187 条，
                           // count=1000 才回全量 505 条。分小批反而拉不全。
  let remaining = maxCount;
  while (remaining > 0) {
    const want = Math.min(CHUNK, remaining);
    let hist;
    try {
      hist = await bot.call("get_group_msg_history", { group_id: gid, count: want }, 60000);
    } catch (e) {
      break;
    }
    const msgs = (hist && (hist.messages || hist)) || [];
    if (!msgs.length) break;
    let added = 0;
    for (const m of msgs) {
      const k = m.message_seq || m.message_id;
      if (k != null && seen.has(k)) continue;
      if (k != null) seen.add(k);
      out.push(m);
      added++;
    }
    // 取不满 → 已经是全部了
    if (msgs.length < want) break;
    remaining -= CHUNK;
  }
  return out;
}

// ---------------------------------------------------------------------------
// 启动后补抓：拉取群最近消息，捕获 bot 未连接期间到达的视频/嵌套转发
// （NapCat 收消息时不经 OneBot 推送，故 bot 启动后需主动补一次历史）
// ---------------------------------------------------------------------------
async function backfillHistory(bot, rounds) {
  let groups;
  try {
    groups = await bot.call("get_group_list", {}, 15000);
  } catch (e) {
    console.warn("  ⚠ 获取群列表失败:", e.message);
    return;
  }
  const list = Array.isArray(groups) ? groups : (groups && groups.group_list) || [];
  if (!list.length) return;
  const badMap = loadUnfetchable();
  if (badMap.size) console.log(`[补抓] 历史黑名单 ${badMap.size} 个（带直链时自动解禁重试）`);

  // 与私聊同理：直链是间歇性下发的，多轮重试 + 跨轮累积
  rounds = rounds || Number(process.env.QQVC_ROUNDS) || 4;
  const gapMs = Number(process.env.QQVC_GAP_MS) || 8000;
  const cumulative = new Map();
  const ginfo = new Map();
  let stale = 0;

  // ★ 直链池：先读入已知的直链（多半来自私聊「转发给自己」），用于补全群里
  //   只有本地预测路径的视频。借来的直链同样收进本轮 pool 再落盘，供后续复用。
  const pool = LinkPool.loadPool();
  const poolAtStart = Object.keys(pool).length;

// ★ 自动补链（**默认关闭**，需显式 QQVC_AUTO_FWD=1 才启用）
  //   实测结论：程序化转发（send_private_msg带 forward / send_private_forward_msg）
  //   都无法让 QQ 新建转发实例——消息虽然发出去、meta.detail.resid 仍是群里的旧 resid，
  //   直链照样不下发。而这个功能有副作用（会往自己私聊里塞垃圾消息），
  //   所以默认关掉，只保留代码作为参考。真要补链请手工在手机/电脑QQ 上转发一次。
  const AUTO_FWD_ON = process.env.QQVC_AUTO_FWD === "1";
  let selfId = "";
  if (AUTO_FWD_ON) {
    try {
      const info = await bot.call("get_login_info", {}, 15000);
      selfId = String(info.user_id);
    } catch (e) { /* 拿不到就跳过自动补链 */ }
  }
  const tried = AutoFwd.loadTried();
  const autoFwdTriedAt = Date.now();
  const AUTO_FWD_COOLDOWN = 10 * 60 * 1000; // 同一条转发 10 分钟内不重复尝试
  // 本轮扫描出的「有视频但缺直链」的转发段，供面板展示给用户手动转发
  const needsLink = [];

  for (let round = 1; round <= rounds; round++) {
    let newLinks = 0;
    let scannedMsgs = 0;
    for (const g of list) {
      const gid = g.group_id;
      const gname = g.group_name || String(gid);
      if (!groupAllowed(gname, gid)) continue;
      const msgs = await fetchGroupHistory(bot, gid, GROUP_HISTORY_MAX);
      scannedMsgs += msgs.length;
      const collected = [];
      for (const m of msgs) {
        const segs = (m.message || []).map((s) => ({
          ...s,
          _sender: s._sender || (m.sender && (m.sender.nickname || m.sender.user_id)),
          _time: s._time || m.time,
        }));
        const items = [];
        try {
          await extractVideos(bot, segs, items);
        } catch (err) {
          continue;
        }
        for (const it of items) {
          it.sender = it.sender || it._sender;
          it.time = it.time || it._time || m.time;
          collected.push(it);
        }
        // 先把本条消息里新出现的直链收进池子，再用池子补全缺直链的同 fid 项
        LinkPool.harvestLinks(pool, items);

        // ★ 自动补链 + 待补链清单：这条消息里的转发段若「有视频但缺直链」，
        //   说明这些 fid 从没被转发到私聊过 → 借也借不到。
        //   程序化转发已实测不可用（见 needslink.js 注释），所以：
        //     1) 记进「待补链清单」，面板上列给用户，请用户手动转发给自己；
        //     2) 仍尝试一次自动转发（万一 QQ 以后开放了这条路径）。
        for (const s of segs) {
          if (s.type !== "forward" && s.type !== "node") continue;
          const resid = String((s.data && (s.data.id || s.data.resid)) || "");
          if (!resid) continue;
          const inline = (s.data && s.data.content) || [];
          let missing = 0, total = 0, withLink = 0;
          const fids = [];
          let msgCount = 0; // ★ 这条转发里的消息总条数
          for (const node of inline) {
            const segs = node.message || node.content || [];
            msgCount += Array.isArray(segs) ? segs.length : 0;
            for (const cs of (node.message || node.content || [])) {
              if (cs.type !== "video") continue;
              total++;
              const cd = cs.data || {};
              if (cd.file) fids.push(cd.file);
              const u = cd.url || "";
              if (/^https?:\/\//i.test(u) || pool[String(cd.file || "")]) withLink++;
              else missing++;
            }
          }
          if (!total) continue;
          if (missing) {
            needsLink.push({
              resid, groupName: gname, groupId: gid, time: m.time,
              total, withLink, missing, fids, msgCount,
              // ★ PC 端 QQ 转发聊天记录有条数上限（实测超 100 条会转不出去），
              //   手机端不受限。所以要告诉用户"这条该用哪个端转发"。
              pcForwardable: msgCount <= 100,
            });
            const tkey = `${gid}:${resid}`;
            const last = tried[tkey] || 0;
            if (selfId && autoFwdTriedAt - last >= AUTO_FWD_COOLDOWN) {
              const r = await AutoFwd.tryAutoForward(bot, selfId, gid, s, pool);
              tried[tkey] = Date.now();
              if (r.sent) {
                console.log(`    [自动补链] ${gname} resid=${resid}：转发给自己 ${r.nodes} 段（待补 ${missing}/${total}）`);
              }
            }
          }
        }
      }
      const borrowed = LinkPool.applyPool(pool, collected);
      if (borrowed) console.log(`    [直链池] ${gname}: 借直链补全 ${borrowed} 个`);
      for (const it of mergeByFid(collected)) {
        const key = String(it.fidKey || it.fid);
        const prev = cumulative.get(key);
        if (it.isHttp && (!prev || !prev.isHttp)) newLinks++;
        ginfo.set(key, { name: gname, id: gid });
        cumulative.set(key, mergeByFid([...(prev ? [prev] : []), it])[0]);
      }
    }
    const httpNow = [...cumulative.values()].filter((v) => v.isHttp).length;
    LinkPool.savePool(pool); // 每轮落盘，中途退出也不丢已收集的直链
    AutoFwd.saveTried(tried);
    // 待补链清单：只保留"还缺直链"的，且同 resid 去重
    const needMap = new Map();
    for (const it of needsLink) needMap.set(it.resid, it);
    NeedsLink.save([...needMap.values()]);
    console.log(`[补抓] 第${round}轮: 群${list.length}个 → 累计 ${cumulative.size} 个视频（带直链 ${httpNow}，本轮新增 ${newLinks}）｜本轮扫 ${scannedMsgs} 条历史消息｜直链池 ${Object.keys(pool).length} 条（起始 ${poolAtStart}）｜待补链 ${needMap.size} 条`);
    stale = newLinks > 0 ? 0 : stale + 1;
    if (stale >= 3) { console.log(`[补抓] 连续 ${stale} 轮无新增直链，结束`); break; }
    if (round < rounds) await new Promise((r) => setTimeout(r, gapMs));
  }

  // 下载前再补一次池子：私聊侧这轮可能新拿到了直链，
  // 而群里同一 fid 的项早在前面几轮就收集过了（那时还没直链）。
  const finalBorrowed = LinkPool.applyPool(pool, [...cumulative.values()]);
  if (finalBorrowed) {
    console.log(`  [直链池] 下载前补全 ${finalBorrowed} 个`);
    LinkPool.savePool(pool);
  }

  for (const [key, it] of cumulative) {
    if (badMap.has(key) && !it.isHttp) continue;
    const g = ginfo.get(key) || { name: "协议端", id: null };
    try {
      await downloadAndRecord(bot, it, { groupName: g.name, groupId: g.id });
    } catch (err) {
      console.warn("  ⚠ 处理视频出错:", err.message);
    }
  }
  console.log("[补抓] 历史扫描完成");
}

// ---------------------------------------------------------------------------
// 把多批extractVideos 的结果按 fid 全局聚合，http 直链覆盖本地预测路径。
//
// 为什么必须有这一步：同一个视频 fid 会同时出现在多条转发消息里，且不同消息
// （甚至同一条消息的不同嵌套层）给出的 url 形态不同——有的只给本地预测路径、
// 有的给带 rkey 的 CDN 直链。若只在单条消息内聚合，先被处理的那条（只有本地
// 路径）会被判定「无下载源」并写进 unfetchable 黑名单，后面那条真正带直链的
// 消息反而被黑名单跳过，导致本可下载的视频永久丢失。
//
// 实测：58 个唯一 fid 中有 19 个带直链，其中 8 个在深度 4 层——只有全局聚合才能抓到。
// ---------------------------------------------------------------------------
function mergeByFid(items) {
  const map = new Map();
  for (const it of items) {
    const key = String(it.fidKey || it.fid);
    const prev = map.get(key);
    if (!prev) { map.set(key, it); continue; }
    if (it.isHttp && !prev.isHttp) {
      // 直链优先：用这条的 url，但保留先到那条的上下文信息
      map.set(key, { ...prev, url: it.url, isHttp: true });
    } else {
      prev.sender = prev.sender || it.sender;
      prev.time = prev.time || it.time;
      // 只要任一出现层级是转发内层，就按内层处理（get_file 对内层无效）
      prev.fromForward = prev.fromForward || it.fromForward;
    }
  }
  return Array.from(map.values());
}

// ---------------------------------------------------------------------------
// 读取 unfetchable 黑名单。返回 { bad:Set, byFid:Map }。
// 黑名单是「上次的结论」，不是永久判决——QQ 服务端会随时间给内层转发补发
// rkey 直链（实测深度 4 的 8 个视频首跑无直链、数小时后已带直链），
// 所以只要本次消息里出现了 http 直链，就应当解禁并重试。
// ---------------------------------------------------------------------------
function loadUnfetchable() {
  const byFid = new Map();
  try {
    const log = path.join(INBOX, "unfetchable.jsonl");
    if (fs.existsSync(log)) {
      for (const line of fs.readFileSync(log, "utf-8").split("\n")) {
        if (!line.trim()) continue;
        try {
          const r = JSON.parse(line);
          if (r && r.fid) byFid.set(String(r.fid), r);
        } catch (_) {}
      }
    }
  } catch (_) {}
  return byFid;
}

// ---------------------------------------------------------------------------
// 补抓私聊历史（自己转发给自己的合并转发）——这类消息走 message_sent 事件，
// ---------------------------------------------------------------------------
async function backfillPrivate(bot, rounds) {
  let selfId;
  try {
    const info = await bot.call("get_login_info", {}, 15000);
    selfId = String(info.user_id);
  } catch (e) {
    console.warn("  ⚠ 取登录信息失败:", e.message);
    return;
  }

  // 关键：QQ 服务端对合并转发内层的 rkey 直链是【间歇性下发】的。
  // 实测连续 6 次调用 get_friend_msg_history，带直链的视频数依次为
  // 13 / 0 / 0 / 14 / 0 / 0 —— 单次调用只能看到一部分。
  // 因此必须多轮重试 + 跨轮累积，才能把散落的直链收集齐全。
  rounds = rounds || Number(process.env.QQVC_ROUNDS) || 6;
  const gapMs = Number(process.env.QQVC_GAP_MS) || 8000;
  const badMap = loadUnfetchable();
  const cumulative = new Map(); // fidKey -> item（http 直链覆盖）
  let totalMsgs = 0;
  let stale = 0; // 连续无新增的轮数
  const pool = LinkPool.loadPool(); // 私聊是直链的主要来源，收进池子给群侧复用

  for (let round = 1; round <= rounds; round++) {
    let history;
    try {
      history = await bot.call("get_friend_msg_history", { user_id: selfId, count: 20 }, 30000);
    } catch (e) {
      console.warn(`  ⚠ 拉私聊历史失败(第${round}轮): ${e.message}`);
      continue;
    }
    const msgs = (history && (history.messages || history)) || [];
    if (round === 1) console.log(`[补抓私聊] 历史 ${msgs.length} 条，计划重试 ${rounds} 轮`);
    totalMsgs = Math.max(totalMsgs, msgs.length);

    const collected = [];
    for (const m of msgs) {
      const segs = (m.message || []).map((s) => ({
        ...s,
        _sender: s._sender || (m.sender && (m.sender.nickname || m.sender.user_id)),
        _time: s._time || m.time,
      }));
      const items = [];
      try { await extractVideos(bot, segs, items); } catch (_) { continue; }
      for (const it of items) {
        it.sender = it.sender || it._sender;
        it.time = it.time || it._time || m.time;
        collected.push(it);
      }
    }

    const roundHttp = collected.filter((v) => v.isHttp).length;
    LinkPool.harvestLinks(pool, collected);
    LinkPool.applyPool(pool, collected); // 群侧先前存进池子的直链，这里也能反向复用
    LinkPool.savePool(pool);
    let newLinks = 0;
    for (const it of mergeByFid(collected)) {
      const key = String(it.fidKey || it.fid);
      const prev = cumulative.get(key);
      if (it.isHttp && (!prev || !prev.isHttp)) newLinks++;
      cumulative.set(key, mergeByFid([...(prev ? [prev] : []), it])[0]);
    }
    console.log(
      `[补抓私聊] 第${round}轮: 视频段 ${collected.length} → 累计唯一 ${cumulative.size} 个` +
      `（本轮带直链 ${roundHttp}，累计带直链 ${[...cumulative.values()].filter((v) => v.isHttp).length}，新增直链 ${newLinks}）`
    );
    stale = newLinks > 0 ? 0 : stale + 1;
    // 直链下发窗口稀疏（实测常连续 2~3 轮为空后才补发），至少空 3 轮才收手
    if (stale >= 3) {
      console.log(`[补抓私聊] 连续 ${stale} 轮无新增直链，结束重试`);
      break;
    }
    if (round < rounds) await new Promise((r) => setTimeout(r, gapMs));
  }

  const merged = Array.from(cumulative.values());
  const httpN = merged.filter((v) => v.isHttp).length;
  console.log(`[补抓私聊] 汇总: ${totalMsgs} 条消息 / ${merged.length} 个唯一视频（带直链 ${httpN}）`);

  // 统一下载。带直链的即使在历史黑名单里也重试（服务端已补发 rkey）。
  const released = [];
  let total = 0;
  for (const it of merged) {
    const key = String(it.fidKey || it.fid);
    if (badMap.has(key) && !it.isHttp) continue;
    if (badMap.has(key) && it.isHttp) released.push(key);
    total++;
    try {
      await downloadAndRecord(bot, it, { groupName: "转发给自己", groupId: selfId });
    } catch (err) {
      console.warn("  ⚠ 处理视频出错:", err.message);
    }
  }
  if (released.length)
    console.log(`[补抓私聊] ⭐ 黑名单解禁 ${released.length} 个（服务端已补发直链）: ${released.map((k) => k.slice(0, 12)).join(", ")}`);
  console.log(`[补抓私聊] 本次尝试 ${total} 个`);
}

// ---------------------------------------------------------------------------
// 主流程
// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// 守护循环：定时回扫群历史 + 私聊转发，靠「多轮重试」等QQ 间歇性下发的直链。
//
// 为什么要常驻 + 反复回扫：
//   1) 合并转发的rkey 直链是服务端**间歇性下发**的（实测连续多次调用拿到
//      0 / 13 / 0 / 0 / 14 / 0个），单次扫描必然漏。
//   2) 合并转发一旦过期，服务端侧就彻底不再给直链了；而QQ 客户端重新打开
//      一次聊天记录会促使服务端重新补发。所以只要常驻，机会就一直存在。
//
// 不做「转发给自己」自动化：NapCat 未开放转发发送动作（send_private_forward_msg
// 超时、forward_msg 1404 不支持），协议端无法自己执行转发。
// ---------------------------------------------------------------------------
let stats = { started: new Date().toISOString(), events: 0, downloaded: 0, unfetchable: 0, scans: 0, lastScan: null };

function writeStatus() {
  try {
    fs.mkdirSync(INBOX, { recursive: true });
    const bad = loadUnfetchable();
    const donePath = path.join(INBOX, "done.json");
    let doneCount = 0;
    try { if (fs.existsSync(donePath)) doneCount = Object.keys(JSON.parse(fs.readFileSync(donePath, "utf-8"))).length; } catch (_) {}
    fs.writeFileSync(
      path.join(INBOX, "status.json"),
      JSON.stringify({
        ...stats,
        pid: process.pid,
        connected: true,
        heartbeat: Date.now(),
        rounds: Number(process.env.QQVC_ROUNDS) || 6,
        intervalMin: Number(process.env.QQVC_SCAN_MIN) || 10,
        doneCount,
        pendingCount: bad.size,
        inbox: INBOX,
      }, null, 2),
      "utf-8"
    );
  } catch (_) {}
}

// 扫描互斥，避免上一轮没跑完就被下一轮打断
let scanning = false;
async function fullScan(bot) {
  if (scanning) return;
  scanning = true;
  const t0 = Date.now();
  try {
    // ★ 顺序很关键：先私聊后群。
    //   私聊「转发给自己」是直链的主要来源（实测命中率 22/0 交替，远高于群侧的 0~1），
    //   先跑它把直链收进池子，紧接着的群扫描就能借直链补全那批只有本地路径的视频。
    await backfillPrivate(bot);
    await backfillHistory(bot);
    stats.scans++;
    stats.lastScan = new Date().toISOString();
    writeStatus();
  } catch (e) {
    console.warn("定时扫描失败:", e.message);
  } finally {
    scanning = false;
    console.log(`[守护] 本轮扫描结束，用时 ${Math.round((Date.now() - t0) / 1000)}s，累计扫描 ${stats.scans} 次`);
  }
}

async function main() {
  const bot = new OneBotClient(WS_URL, TOKEN);

  bot.onMessage(async (e) => {
    // message_sent = 自己发出去的消息（转发给自己就属于这类）
    if (e.post_type !== "message" && e.post_type !== "message_sent") return;
    stats.events++;
    let groupId, groupName, sender;
    if (e.message_type === "group") {
      groupId = e.group_id;
      groupName = e.group_name || (await bot.groupName(groupId));
      if (!groupAllowed(groupName, groupId)) return;
      sender = (e.sender && (e.sender.nickname || e.sender.card || e.sender.user_id)) || null;
    } else if (e.message_type === "private") {
      // 私聊 / 转发给自己：归入「转发给自己」，仍会展开合并转发并尝试抓取
      groupId = e.user_id || "self";
      groupName = "转发给自己";
      sender = (e.sender && (e.sender.nickname || e.sender.user_id)) || null;
    } else {
      return;
    }

    const ctxSegs = (e.message || []).map((s) => ({
      ...s,
      _sender: s._sender || sender,
      _time: s._time || e.time,
    }));

    const items = [];
    try {
      await extractVideos(bot, ctxSegs, items);
    } catch (err) {
      console.warn("  ⚠ 解析消息出错:", err.message);
      return;
    }
    if (!items.length) return;

    console.log(`\n[群 ${groupName}] 发现 ${items.length} 个视频`);
    for (const it of items) {
      it.sender = it.sender || it._sender || sender;
      it.time = it.time || it._time || e.time;
      try {
        const r = await downloadAndRecord(bot, it, { groupName: groupName || "协议端", groupId });
        if (r === "unfetchable") stats.unfetchable++;
        else if (r && r !== "skip") stats.downloaded++;
        writeStatus();
      } catch (err) {
        console.warn("  ⚠ 处理视频出错:", err.message);
      }
    }
  });

  bot.connect();
  writeStatus();

  // ---- 账号绑定校验：登录的号必须 == 用户选定的号 ----
  // 不一致就整条退出。宁可什么都不抓，也不能抓到别的账号的群消息。
  if (TARGET_QQ) {
    try {
      if (!(await bot.waitReady(30000))) {
        throw new Error("连不上 OneBot 服务端（30 秒超时）");
      }
      const info = await bot.call("get_login_info", {}, 20000);
      const actual = String(info.user_id || "");
      const nick = info.nickname || "";
      if (actual !== TARGET_QQ) {
        console.error("");
        console.error("✗✗ 账号不匹配，已停止抓取 ✗✗");
        console.error(`   目标账号：${TARGET_QQ}`);
        console.error(`   实际登录：${actual}${nick ? " · " + nick : ""}`);
        console.error("   请退出后重新运行启动.cmd，在第一步选择正确的账号。");
        console.error("");
        try {
          fs.unlinkSync(path.join(INBOX, "status.json"));
        } catch (_) {}
        process.exit(2);
      }
      console.log(`✓ 账号校验通过：QQ ${actual}${nick ? " · " + nick : ""}`);
    } catch (e) {
      console.error("✗ 账号校验失败（拿不到登录信息），已停止抓取:", e.message);
      try {
        fs.unlinkSync(path.join(INBOX, "status.json"));
      } catch (_) {}
      process.exit(2);
    }
  }

  // 启动后先补抓一次（捕获 bot 未连接期间到达的视频/嵌套转发）。
  // ★ 必须**串行**：先私聊（直链来源，收进 links.json）再群（借直链），
  //   两个 setTimeout 并发会各自持有 links.json 的旧副本，后写的把先写的覆盖掉。
  setTimeout(async () => {
    try {
      await backfillPrivate(bot);
    } catch (e) {
      console.warn("补抓私聊失败:", e.message);
    }
    try {
      await backfillHistory(bot);
    } catch (e) {
      console.warn("补抓历史失败:", e.message);
    }
  }, 4000);

  // 定时回扫（默认每 10 分钟一轮，每轮内部还会再重试 QQVC_ROUNDS 次）
  const scanMin = Number(process.env.QQVC_SCAN_MIN) || 10;
  const timer = setInterval(() => fullScan(bot), Math.max(1, scanMin) * 60 * 1000);
  console.log(`已启用常驻守护：每 ${scanMin} 分钟自动回扫一次（内部再重试 ${Number(process.env.QQVC_ROUNDS) || 6} 轮）`);

  // 心跳：每 15 秒刷新一次status.json。
  // 面板和启动器靠这个判断「bot 是否还活着」——比去系统里枚举进程可靠得多
  // （枚举进程要么依赖 wmic/powershell（会被弃用或被拦），要么要走 PEB 读取，
  //   在受限环境下都不可靠）。心跳 60 秒不更新 = 进程已死。
  const heartbeat = setInterval(writeStatus, 15000);

  const shutdown = () => {
    console.log("\n正在退出…");
    clearInterval(timer);
    clearInterval(heartbeat);
    try {
      fs.unlinkSync(path.join(INBOX, "status.json"));
    } catch (_) {}
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  console.log(`连接目标: ${WS_URL}（NapCat WebUI 里配置的 WebSocket 服务器）`);
  console.log(`inbox: ${INBOX}`);
  console.log(`白名单: ${GROUPS.length ? GROUPS.join(", ") : "所有群"}`);
  console.log("等待消息…（Ctrl+C 退出）");
}

if (require.main === module) {
  main().catch((e) => {
    console.error("启动失败：", e);
    process.exit(1);
  });
  process.on("SIGINT", () => {
    console.log("\n已停止。");
    process.exit(0);
  });
}

module.exports = { OneBotClient, extractVideos, groupAllowed };
