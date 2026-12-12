# -*- coding: utf-8 -*-
"""去重工具包。

版本号只保留一个来源：server.VERSION（界面、/api/state、HTTP Server 头都用它）。
这里用 PEP 562 的模块级 __getattr__ 延迟读取，避免两处各写一份、改版本时漏掉
一边（v2.0.17 及以前这里写的还是 1.7.0，一直没人注意）。
"""


def __getattr__(name):
    if name == "__version__":
        from .server import VERSION
        return VERSION
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
