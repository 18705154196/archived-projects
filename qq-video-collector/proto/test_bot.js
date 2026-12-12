// 测试 extractVideos 的转发展开与嵌套递归（mock OneBot，无网络）
// 新版 bot.js 对接 NapCat/OneBot v11：转发展开走 bot.call("get_forward_msg")
const assert = require("assert");
const { extractVideos } = require("./bot.js");

function makeMockBot() {
  const store = {
    res1: [
      {
        sender: { nickname: "甲" },
        time: 100,
        content: [{ type: "video", file_id: "{B}.mp4" }],
      },
      {
        sender: { nickname: "乙" },
        time: 101,
        content: [{ type: "forward", data: { id: "res2" } }],
      },
    ],
    res2: [
      {
        sender: { nickname: "丙" },
        time: 102,
        content: [{ type: "video", file_id: "{C}.mp4" }],
      },
    ],
  };
  return {
    async call(action, params) {
      if (action !== "get_forward_msg") throw new Error("unexpected action " + action);
      const resid = params.message_id;
      if (!store[resid]) throw new Error("not found " + resid);
      return store[resid];
    },
  };
}

(async () => {
  const bot = makeMockBot();
  const top = [
    { type: "text", data: { text: "看这个" } },
    { type: "video", data: { file_id: "{A}.mp4" } },
    { type: "forward", data: { id: "res1" } },
  ];
  const out = [];
  await extractVideos(bot, top, out);
  const fids = out.map((v) => v.fid).sort();
  console.log("提取到的视频:", fids);
  assert.deepStrictEqual(fids, ["{A}.mp4", "{B}.mp4", "{C}.mp4"], "应包含 A/B/C 三个视频");
  console.log("✓ 转发展开 + 嵌套递归 OK（OneBot v11 格式）");
})().catch((e) => {
  console.error("✗ 测试失败:", e.message);
  process.exit(1);
});
