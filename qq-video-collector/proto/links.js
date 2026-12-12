// ---------------------------------------------------------------------------
// 直链池（link pool）：按 fid 记住已知的 CDN 直链，跨来源复用。
//
// ★ 为什么需要它（实测得出，不是猜测）：
//   同一个视频 fid，在 QQ 服务端的两处会给出**不同的 url 形态**：
//     · 私聊「转发给自己」→ CDN 直链（appid=1413），能直接下载
//     · 群里的原始转发  → 只有本地预测路径 d:\...\客户端本地数据目录\Video\...\xxx.mp4
//                        （文件根本不存在，因为该视频从未在群里被下载过）
//   而**直链是按 fid 生效的**——实测拿私聊的直链去下群里的同一 fid，
//   下载成功且字节数与 file_size 完全一致（5/5 全部匹配）。
//
//   所以：只要任何一个来源拿到过直链，就记下来；另一个来源遇到同一 fid
//   时直接复用。这让「转发给自己」这条已知可行路径成为群视频的直链来源。
//
// 存哪：inbox/links.json（与 done.json 同级，随数据盘走，不占 C 盘）
// ---------------------------------------------------------------------------
const fs = require("fs");
const path = require("path");

// ★ links.js 是独立模块，拿不到 bot.js 的局部变量 INBOX，所以自己按同一套规则解析。
//   规则必须与 bot.js 的 resolveInbox() 保持一致：环境变量优先 → D 盘 → F 盘 → 程序目录。
function resolveInbox() {
  if (process.env.QQVC_INBOX) return path.resolve(process.env.QQVC_INBOX);
  const repoRoot = path.resolve(__dirname, "..");
  const cands = [
    path.join("D:\\", "qq-video-collector", "inbox"),
    path.join("F:\\", "qq-video-collector", "inbox"),
    path.join(repoRoot, "data", "inbox"),
  ];
  for (const c of cands) {
    const drive = path.parse(c).root;
    try {
      if (drive && !fs.existsSync(drive)) continue;
      fs.mkdirSync(c, { recursive: true });
      return c;
    } catch (e) { /* 盘不存在或不可写，试下一个 */ }
  }
  const fallback = path.join(repoRoot, "data", "inbox");
  fs.mkdirSync(fallback, { recursive: true });
  return fallback;
}

const INBOX = resolveInbox();
let INBOX_DIR = INBOX;
function setInbox(dir) { INBOX_DIR = dir; }
const POOL_FILE = () => path.join(INBOX_DIR, "links.json");

function loadPool() {
  try {
    if (fs.existsSync(POOL_FILE())) {
      const raw = JSON.parse(fs.readFileSync(POOL_FILE(), "utf-8"));
      return raw && typeof raw === "object" ? raw : {};
    }
  } catch (_) { /* 坏文件就当空的 */ }
  return {};
}

function savePool(pool) {
  try {
    fs.mkdirSync(INBOX_DIR, { recursive: true });
    fs.writeFileSync(POOL_FILE(), JSON.stringify(pool, null, 2), "utf-8");
  } catch (e) {
    console.warn("  ⚠ 直链池写入失败:", e.message);
  }
}

/** 记住一条直链。返回是否新增。 */
function rememberLink(pool, fid, url) {
  if (!fid || !url) return false;
  if (!/^https?:\/\//i.test(url)) return false;
  const key = String(fid);
  if (pool[key] === url) return false;
  pool[key] = url;
  return true;
}

/**
 * 用池子补全 items 里缺失的直链。
 * 返回被补全的数量。
 */
function applyPool(pool, items) {
  let n = 0;
  for (const it of items) {
    if (it.isHttp) continue;
    const key = String(it.fidKey || it.fid || "");
    if (!key) continue;
    const url = pool[key];
    if (url) {
      it.url = url;
      it.isHttp = true;
      it.borrowedLink = true; // 标记一下，日志里好区分
      n++;
    }
  }
  return n;
}

/** 把 items 里的直链收进池子。返回新增条数。 */
function harvestLinks(pool, items) {
  let n = 0;
  for (const it of items) {
    if (!it.isHttp || !it.url) continue;
    if (rememberLink(pool, it.fidKey || it.fid, it.url)) n++;
  }
  return n;
}

module.exports = { loadPool, savePool, rememberLink, applyPool, harvestLinks, setInbox, POOL_FILE };
