#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""给别的程序调用本地模型的例子（把本文件拷到你项目里改改就能用）。

场景：让本地模型帮你做分类 / 抽取 / 改写成一句话。
特点：不联网、不外传数据、不需要额外依赖。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ollamac  # noqa: E402

MODEL = "qwen2.5-offline:1.5b"   # 想更聪明就换 "qwen2.5-offline:3b"（慢一倍）


def ask_local(text: str, system: str = "", model: str = MODEL,
              max_tokens: int = 300, temperature: float = 0.2) -> str:
    """把一段文字交给本地模型，返回字符串答案。失败返回空串，不会抛异常。"""
    try:
        ollamac.ensure_server(verbose=False)
        msgs = ([{"role": "system", "content": system}] if system else []) + \
            [{"role": "user", "content": text}]
        stats = {}
        out = []
        for kind, chunk in ollamac.chat_stream(
            msgs, model, temperature=temperature,
            num_predict=max_tokens, stats=stats,
        ):
            if kind == "answer":
                out.append(chunk)
        return "".join(out).strip()
    except Exception as e:
        print(f"[ask_local] 失败：{e}", file=sys.stderr)
        return ""


if __name__ == "__main__":
    # 例 1：分类
    label = ask_local(
        "判断下面这段群消息属于哪一类，只回答类别名（视频/图片/闲聊/广告）：\n"
        "今天下午三点在会议室开个短会，讨论下季度排期",
        system="你是一个只输出一个词的分类器，不要解释。",
        max_tokens=8, temperature=0,
    )
    print("分类结果：", label)

    # 例 2：抽取
    info = ask_local(
        "从这句话里抽出人名和电话，用「姓名,电话」格式，没有就写 none：\n"
        "麻烦联系张伟，手机 13800001111，明天来取件",
        max_tokens=40, temperature=0,
    )
    print("抽取结果：", info)

    # 例 3：压缩
    short = ask_local(
        "把下面这段压成不超过 20 字的一句话：\n"
        "由于机房空调故障，导致三台服务器在下午两点到三点之间温度过高自动关机，"
        "现已更换备件并恢复正常，后续会加装温度告警。",
        max_tokens=60,
    )
    print("压缩结果：", short)
