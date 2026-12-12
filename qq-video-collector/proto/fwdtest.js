// ---------------------------------------------------------------------------
// 转发测试台：回答两个用眼睛看不出来的问题
//   1. 电脑端 QQ 转发一条聊天记录，能不能真的产生新实例 + 直链？
//   2. 超过 100 条消息的聊天记录，电脑端到底能不能转发？
//
// ★ 为什么需要它（实测背景）：
//   群里的原始转发实例，服务端**不下发 CDN 直链**（只给本地预测路径，
//   而那个文件并不存在）。唯一能拿到直链的途径是「新建转发实例」——
//   而**手动转发（手机/电脑）会创建新实例**。所以必须验证：
//     · 手机端已验证可行（你转发过 09:34 那条181 消息的记录，能拿到直链）
//     · 电脑端待验证（你也提到超100 条转不动）
//
// ★ 怎么测（不靠肉眼判断）：
//   本工具做「前后对比」快照——
//     ① 记录当前私聊里的 forward 实例 resid 集合
//     ② 你在电脑上把某条记录转发给自己（手动操作，本工具不代劳）
//     ③ 再点「检测」，对比差集：新增了哪些 resid、里面有几个视频、带几条直链
//   结果直接打印成表格，一目了然。
//
// 用法：
//   node fwdtest.js snapshot      ← 第1步：拍快照（转发前）
//   （你在电脑上完成转发）
//   node fwdtest.js check         ← 第2步：对比，找出新增实例与直链
//   node fwdtest.js list          ← 列出当前所有私聊转发实例及直链情况
// ---------------------------------------------------------------------------
const fs = require("fs");
const path = require("path");

const WS = process.env.QQVC_WS || "ws://127.0.0.1:3001";
const INBOX = process.env.QQVC_INBOX ||"D:\\qq-video-collector\\inbox";
const SNAP_FILE = path.join(INBOX, "fwdtest_snapshot.json");

let WSImpl;
try { WSImpl = require("ws"); } catch (e) {
  console.error("✗ 未找到 ws 模块，请先在 proto/ 下执行 npm install ws");
  process.exit(1);
}

class C {
  constructor(url) {
    this.ws = new WSImpl(url); this.id = 0; this.pending = new Map(); this.ready = false;
    this.ws.on("open", () => { this.ready = true; });
    this.ws.on("message", (d) => {
      let m; try { m = JSON.parse(d.toString()); } catch (e) { return; }
      if (m.echo != null && this.pending.has(m.echo)) {
        const { res, rej } = this.pending.get(m.echo); this.pending.delete(m.echo);
        if (m.status === "failed") rej(new Error(m.message || "failed")); else res(m.data);
      }
    });
  }
  async call(api, params, timeout = 60000) {
    while (!this.ready) await new Promise((r) => setTimeout(r, 200));
    const id = ++this.id;
    return new Promise((res, rej) => {
      const t = setTimeout(() => { this.pending.delete(id); rej(new Error(`超时 ${api}`)); }, timeout);
      this.pending.set(id, { res: (v) => { clearTimeout(t); res(v); }, rej: (e) => { clearTimeout(t); rej(e); } });
      this.ws.send(JSON.stringify({ action: api, params: params || {}, echo: id }));
    });
  }
}

const fmt = (t) => new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });

/** 统计一棵 forward 树：消息条数、视频数、带直链数 */
function stat(content) {
  let msgs = 0, vids = 0, vidsHttp = 0;
  for (const nd of content || []) {
    const arr = (nd && (nd.message || nd.messages)) || [];
    if (!Array.isArray(arr)) continue;
    for (const s of arr) {
      msgs++;
      if (s.type === "video") {
        vids++;
        if (/^https?:\/\//i.test((s.data || {}).url || "")) vidsHttp++;
      } else if (s.type === "forward") {
        const r = stat((s.data || {}).content);
        msgs += r.msgs; vids += r.vids; vidsHttp += r.vidsHttp;
      }
    }
  }
  return { msgs, vids, vidsHttp };
}

/** 扫私聊里所有forward 实例，返回 {resid -> {time, msgs, vids, vidsHttp}} */
async function scanPrivate(bot, selfId) {
  const out = {};
  try {
    const h = await bot.call("get_friend_msg_history", { user_id: selfId, count: 30 }, 30000);
    const msgs = (h && (h.messages || h)) || [];
    for (const m of msgs) {
      for (const s of m.message || []) {
        if (s.type !== "forward") continue;
        const resid = String((s.data || {}).id || (s.data || {}).resid || "");
        if (!resid) continue;
        const st = stat((s.data || {}).content);
        out[resid] = { time: m.time, ...st };
      }
    }
  } catch (e) {
    console.error("✗ 扫私聊失败:", e.message);
  }
  return out;
}

/** 扫群里的转发，列出每条的规模（判断 PC 端能否转发） */
async function scanGroups(bot) {
  const rows = [];
  let gl;
  try { gl = await bot.call("get_group_list", {}, 20000); } catch (e) { return rows; }
  const groups = Array.isArray(gl) ? gl : gl.group_list || [];
  for (const g of groups) {
    let h;
    try { h = await bot.call("get_group_msg_history", { group_id: g.group_id, count: 1000 }, 60000); }
    catch (e) { continue; }
    for (const m of (h.messages || h) || []) {
      for (const s of m.message || []) {
        if (s.type !== "forward") continue;
        const resid = String((s.data || {}).id || "");
        if (!resid) continue;
        const st = stat((s.data || {}).content);
        rows.push({ group: g.group_name, gid: g.group_id, time: m.time, resid, ...st });
      }
    }
  }
  rows.sort((a, b) => a.time - b.time);
  return rows;
}

function printTable(title, rows) {
  console.log(`\n===== ${title} =====`);
  if (!rows.length) { console.log("（没有）"); return; }
  console.log("时间                 resid                消息数  视频  直链  视频占比");
  for (const r of rows) {
    const over = r.msgs > 100 ? " ⚠超100条(电脑端转不动)" : "";
    console.log(
      `${fmt(r.time)}  ${r.resid.padEnd(20)} ${String(r.msgs).padStart(5)} ${String(r.vids).padStart(5)} ${String(r.vidsHttp).padStart(5)}${over}`
    );
  }
}

async function main() {
  const mode = (process.argv[2] || "list").toLowerCase();
  const bot = new C(WS);
  await new Promise((r) => setTimeout(r, 1200));

  try { await bot.call("get_login_info", {}, 10000); }
  catch (e) { console.error("✗ 连不上QQ 内核：", e.message, "\n  请先确认 QQ 已登录、NapCat 已启动。"); process.exit(1); }

  const li = await bot.call("get_login_info", {}, 10000);
  const selfId = String(li.user_id);
  console.log(`当前账号：QQ ${selfId}${li.nickname ? " · " + li.nickname : ""}`);

  if (mode === "snapshot") {
    const priv = await scanPrivate(bot, selfId);
    fs.writeFileSync(SNAP_FILE, JSON.stringify({ at: Date.now(), selfId, priv }, null, 2), "utf-8");
    printTable("已拍快照（转发前）", Object.entries(priv).map(([resid, v]) => ({ resid, ...v })));
    console.log(`\n✅ 快照已存：${SNAP_FILE}`);
    console.log(`\n👉 现在到电脑上，把群里那条聊天记录【转发给自己】。`);
    console.log(`   （建议先挑一条「消息数 ≤ 100」的，验证电脑端到底行不行）`);
    console.log(`   转完回到这里执行：node fwdtest.js check`);

  } else if (mode === "check") {
    if (!fs.existsSync(SNAP_FILE)) {
      console.error(`✗ 找不到快照：${SNAP_FILE}\n  请先执行：node fwdtest.js snapshot`);
      process.exit(1);
    }
    const snap = JSON.parse(fs.readFileSync(SNAP_FILE, "utf-8"));
    const priv = await scanPrivate(bot, selfId);
    const added = Object.keys(priv).filter((r) => !snap.priv[r]);
    const gone = Object.keys(snap.priv).filter((r) => !priv[r]);

    console.log(`\n快照时间：${new Date(snap.at).toLocaleString("zh-CN")}`);
    console.log(`转发前私聊转发实例：${Object.keys(snap.priv).length} 个`);
    console.log(`现在私聊转发实例：  ${Object.keys(priv).length} 个`);

    if (!added.length) {
      console.log(`\n❌ **没有新增任何转发实例** —— 说明这次转发没成功到QQ 侧。`);
      console.log(`   可能原因：`);
      console.log(`     · 聊天记录超过 100 条，电脑端转不动 → 换手机QQ 试`);
      console.log(`     · 没转发成功（提示条数超限/网络问题）`);
      console.log(`     · 转发给了别的账号（要给本程序用的 QQ ${selfId}）`);
    } else {
      console.log(`\n✅ 新增 ${added.length} 个转发实例：`);
      printTable("新增实例", added.map((resid) => ({ resid, ...priv[resid] })));
      const totalV = added.reduce((a, r) => a + priv[r].vids, 0);
      const totalH = added.reduce((a, r) => a + priv[r].vidsHttp, 0);
      console.log(`\n合计：视频 ${totalV} 个，其中带直链 ${totalH} 个`);
      if (totalH > 0) {
        console.log(`\n🎉 **电脑端转发可以拿到直链！** 直链已进池子，群侧同fid 可直接复用。`);
        console.log(`   现在回面板点「立即抓取一轮」，那批视频就会归到群目录下。`);
      } else {
        console.log(`\n⚠ 实例建出来了，但直链还是 0 —— 直链是**间歇性下发**的。`);
        console.log(`   过几十秒再跑一次本命令（直链常在下一轮才补发），或点面板「立即抓取一轮」。`);
      }
    }
    if (gone.length) console.log(`\n（另外有 ${gone.length} 个旧实例已不在私聊里，可能被删了或过期了）`);

  } else if (mode === "list") {
    const priv = await scanPrivate(bot, selfId);
    printTable("私聊（转发给自己）的转发实例", Object.entries(priv).map(([resid, v]) => ({ resid, ...v })));
    const rows = await scanGroups(bot);
    printTable("群里的转发记录", rows);
    console.log(`\n说明：`);
    console.log(`  · 「消息数 ≤ 100」的 → 电脑端可以转发`);
    console.log(`  · 「消息数 > 100」的 → ⚠电脑端转不动，请用手机QQ 转发`);
    console.log(`  · 「直链」列 > 0 的 → 这条已经能下载了`);
  } else {
    console.log(`用法：
  node fwdtest.js snapshot   第1步：拍快照（转发前做）
  node fwdtest.js check      第2步：对比，找出新增实例与直链
  node fwdtest.js list       列出所有转发实例及其规模/直链情况`);
  }
  process.exit(0);
}

main().catch((e) => { console.error("ERR", e.message); process.exit(1); });