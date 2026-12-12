// ---------------------------------------------------------------------------
// 「待补直链」清单：把群里有视频、但当前一个直链都拿不到的合并转发列出来。
//
// ★ 为什么需要这个功能（实测结论）：
//   同一个视频 fid，QQ 服务端在不同容器里给的 url 形态不同：
//     · 私聊「转发给自己」的实例 → CDN 直链（appid=1413），可下载
//     · 群里的原始转发实例        → 只有本地预测路径 d:\...\Video\xxx.mp4
//                                  （文件不存在，因为该视频从未在群里被下载）
//   而直链是**间歇性下发**的：群侧 8 轮里最多命中 1 个，私聊侧奇偶轮交替
//   命中 22 / 0 / 22 / 0。
//
//   所以对「从未被转发到私聊过」的群转发，程序借不到直链、服务端也暂不下发，
//   唯一可靠出路是**用户手动把那条转发转发给自己**——用户手动转发会创建
//   **新的转发实例**，新实例自带直链，程序随即就能抓到并归到群名下。
//
//   程序化转发已实测全部不可用：
//     · send_private_forward_msg / send_group_forward_msg → 全部超时
//     · send_private_msg 带 forward 段 → 消息发出去了但引用的是**旧 resid**，
//       服务端不重新下发直链
//     · send_private_msg 带 node 段   → 服务端要求媒体有可识别 URL，
//       传本地路径报「识别URL失败」
//
// 所以本模块的职责是：把「需要你手动转发一下」这件事，清晰地、可操作地
// 呈现给用户（面板上列出群名 + 时间 + 视频数），而不是让用户去群里翻。
// ---------------------------------------------------------------------------
const fs = require("fs");
const path = require("path");

// INBOX 由 bot.js 注入（各模块自己不重复解析路径，避免两套逻辑漂移）
let INBOX_DIR = ".";
function setInbox(dir) { INBOX_DIR = dir; }

const NEEDS_LINK_FILE = () => path.join(INBOX_DIR, "needs_link.json");

function load() {
  try {
    if (fs.existsSync(NEEDS_LINK_FILE())) {
      const raw = JSON.parse(fs.readFileSync(NEEDS_LINK_FILE(), "utf-8"));
      return Array.isArray(raw) ? raw : [];
    }
  } catch (_) { }
  return [];
}

function save(list) {
  try {
    fs.mkdirSync(INBOX_DIR, { recursive: true });
    fs.writeFileSync(NEEDS_LINK_FILE(), JSON.stringify(list, null, 2), "utf-8");
  } catch (e) {
    console.warn("  ⚠ 待补链清单写入失败:", e.message);
  }
}

/**
 * 用本轮扫描结果刷新清单。
 * items: [{resid, groupName, groupId, time, total, withLink, missing, fids[]}]
 */
function update(items) {
  const cur = load();
  const byResid = new Map();
  for (const it of items) {
    byResid.set(String(it.resid), {
      resid: String(it.resid),
      groupName: it.groupName || "",
      groupId: it.groupId || null,
      time: it.time || null,
      total: it.total || 0,
      withLink: it.withLink || 0,
      missing: it.missing || 0,
      fids: it.fids || [],
    });
  }
  // 保留历史里已解决（missing=0）的条目吗？不保留——只留还缺的，列表更干净
  save([...byResid.values()]);
  return byResid.size;
}

module.exports = { load, save, update, setInbox, NEEDS_LINK_FILE };
