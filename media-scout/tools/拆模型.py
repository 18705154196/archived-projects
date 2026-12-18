# -*- coding: utf-8 -*-
"""
把联合 ONNX 拆成 视觉 / 文本 两个子图

为什么要拆：
    联合图（chinese-clip 的 model_quantized.onnx）四个输出共用一套输入，
    onnxruntime 每次推理都必须把 input_ids / attention_mask 一起喂进去，
    等于每批图片都把文本编码器重算一遍。识别项 90 多条时，这占到总耗时的 80%。
    拆开之后文本只在"建立类别"时算一次，实测 10 张图 1.96s -> 0.36s，
    973 张真实图片 25 个/秒。

用法（在 MediaScout 目录下，需先装 onnx 包）：
    runtime\\py312\\python.exe tools\\拆模型.py [模型目录]
    runtime\\py312\\python.exe tools\\拆模型.py --fp32

产物（写在模型目录的 onnx\\ 下，与 model_quantized.onnx 同级）：
    vision_int8.onnx / text_int8.onnx      （--fp32 时为 vision_fp32 / text_fp32）
程序启动时若发现这两个文件就自动使用，没有则回退联合图，不影响可用性。

安装 onnx（只拆图需要，运行程序不需要）：
    pip install onnx -t "D:\\临时软件安装区\\pylibs-onnx"
    然后设置 PYTHONPATH 或把该目录临时加进 sys.path
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MODELS = r"C:\本地模型区\models"
# onnx 只在拆图时需要，按长期目录规范放在临时软件区；这里兜底加进搜索路径，
# 免得用户还要自己去设 PYTHONPATH
_LIBS = r"D:\临时软件安装区\pylibs-onnx"
if os.path.isdir(_LIBS) and _LIBS not in sys.path:
    sys.path.insert(0, _LIBS)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    fp32 = "--fp32" in sys.argv
    md = args[0] if args else os.path.join(MODELS, "chinese-clip-vit-base-patch16")
    onnx_dir = os.path.join(md, "onnx")
    src = os.path.join(onnx_dir, "model_fp32.onnx" if fp32 else "model_quantized.onnx")
    tag = "fp32" if fp32 else "int8"
    vis = os.path.join(onnx_dir, f"vision_{tag}.onnx")
    txt = os.path.join(onnx_dir, f"text_{tag}.onnx")

    if not os.path.exists(src):
        print("找不到模型：", src)
        return 1

    try:
        import onnx  # noqa: F401
        from onnx.utils import extract_model
    except ImportError:
        print("缺少 onnx 包。先执行：\n"
              '  runtime\\py312\\python.exe -m pip install onnx -t "D:\\临时软件安装区\\pylibs-onnx"')
        print("再把该目录加进 PYTHONPATH 后重试。")
        return 2

    t0 = time.time()
    for out, ins, outs in ((vis, ["pixel_values"], ["image_embeds"]),
                           (txt, ["input_ids", "attention_mask"], ["text_embeds"])):
        if os.path.exists(out):
            print("已存在，跳过：", os.path.basename(out))
            continue
        extract_model(src, out, ins, outs)
        print(f"生成 {os.path.basename(out)}  {os.path.getsize(out)/1048576:.1f}MB")
    print(f"完成，耗时 {time.time()-t0:.1f}s")
    print("下次启动 MediaScout 会自动使用拆分后的模型。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
