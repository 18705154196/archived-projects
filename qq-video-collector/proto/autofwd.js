// ---------------------------------------------------------------------------
// ⚠ 已废弃，默认不启用（需显式 QQVC_AUTO_FWD=1 才会被 bot.js 调用）
//
// 自动补链：把群里的合并转发「转发给自己」，借 QQ 重新下发直链。
//
// ★ 背景（实测得出，不是猜测）：
//   同一个视频 fid，QQ 服务端在不同容器里给出的 url 形态不同：
//     · 私聊「转发给自己」的新实例 → CDN 直链（appid=1413），可下载
//     · 群里的原始转发实例        → 只有本地预测路径 d:\...\Video\xxx.mp4
//                                  （文件不存在，因为该视频从未在群里被下载）
//   而**直链按 fid 生效**——实测拿私聊的直链下群里的同一 fid，
//   下载成功且字节数与 file_size 完全一致（5/5 匹配）。
//
// ★ 为什么要「转发给自己」而不是直接借：
//   直链池只能借到「别的消息里已经出现过」的 fid。
//   群里某条转发若从未被转发到私聊过，它的 fid 就完全不在池子里 → 无解。
//   此时唯一出路是让 QQ **重新创建一个转发实例**（用户手动转发时就会发生），
//   新实例自带直链。
//
// ★ 怎么自动创建新实例：
//   OneBot 的 node 段（伪造合并转发）会走「重新上传内容」的服务端流程，
//   从而生成新实例。但 node 段里的每个媒体都必须有**服务端能识别的 URL**：
//   实测传本地路径会报「文件处理失败: 识别URL失败, uri= d:\...」。
//   所以策略是：
//     1) 先用直链池里已知的直链填充 node 段的 video 段（换成 CDN 直链）；
//     2) 那些 fid 若池里没有 → 无法参与（跳过）；
//     3) 发送后 QQ 会新建实例，之后从私聊侧就能拿到新直链。
//   实测：传本地路径必然失败；换成 CDN 直链即可通过。
//
// 注：send_private_msg 对含 forward/node 的消息**回执会超时**（NapCat 侧
//   拿不到 onMsgInfoListUpdate），但**消息实际已发出**（私聊里能看到）。
//   所以这里用"发了就等一会儿再看私聊"的方式，不依赖 API 返回值。
// ---------------------------------------------------------------------------
const fs = require("fs");
const path = require("path");

// 记录已尝试过自动转发的 (groupId,resid)，避免每次扫描都重复发
// INBOX 由 bot.js 注入
let INBOX_DIR = ".";
function setInbox(dir) { INBOX_DIR = dir; }

const TRIED_FILE = () => path.join(INBOX_DIR, "autofwd.json");

function loadTried() {
  try {
    if (fs.existsSync(TRIED_FILE())) {
      return JSON.parse(fs.readFileSync(TRIED_FILE(), "utf-8")) || {};
    }
  } catch (_) { }
  return {};
}

function saveTried(tried) {
  try {
    fs.mkdirSync(INBOX_DIR, { recursive: true });
    fs.writeFileSync(TRIED_FILE(), JSON.stringify(tried, null, 2), "utf-8");
  } catch (_) { }
}

/**
 * 从一条群转发消息里，抽出「可以用直链池补成 CDN 直链」的 video 段。
 * 返回可用的 node 段数组。
 */
function buildNodesFromForward(seg, pool) {
  const inline = (seg && seg.data && seg.data.content) || null;
  if (!Array.isArray(inline) || !inline.length) return [];
  const nodes = [];
  for (const node of inline) {
    const segs = node.message || node.content || [];
    // 只保留 video 段，且必须能从池子里拿到 CDN 直链
    const vids = segs.filter(
      (s) => s && s.type === "video" && pool[String((s.data || {}).file || "")]
    );
    if (!vids.length) continue;
    const content = vids.map((s) => {
      const d = s.data || {};
      return {
        type: "video",
        data: {
          file: d.file,
          url: pool[String(d.file)],   // ★ 换成本地路径 → CDN 直链
          file_size: d.file_size,
        },
      };
    });
    nodes.push({
      type: "node",
      data: {
        user_id: Number(node.user_id || (node.sender && node.sender.user_id) || 0),
        nickname: node.nickname || (node.sender && node.sender.nickname) || "",
        content,
      },
    });
  }
  return nodes;
}

/**
 * 尝试把一条群转发自动转发给自己。
 * 成功与否不依赖 API 返回（NapCat 回执会超时），所以返回"已尝试"。
 */
async function tryAutoForward(bot, selfId, groupId, seg, pool) {
  const nodes = buildNodesFromForward(seg, pool);
  if (!nodes.length) return { sent: false, reason: "无可用直链的段" };
  try {
    // 不 await 结果：NapCat 对这类消息回执会超时，但消息确实发出去了
    bot.call("send_private_msg", { user_id: selfId, message: nodes }, 15000).catch(() => { });
    return { sent: true, nodes: nodes.length };
  } catch (e) {
    return { sent: false, reason: e.message };
  }
}

module.exports = { loadTried, saveTried, buildNodesFromForward, tryAutoForward, setInbox };
