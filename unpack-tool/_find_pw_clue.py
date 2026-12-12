"""在源目录里找密码线索：非压缩包/非媒体的文本类文件，以及 PDF 同期文件。

这批 PDF 文件名不带密码标记（对比历史那批「【密码8898】」），说明密码在群消息或
随附说明里。先把本地能找到的文本类文件全捞出来，再看它们的修改时间是否与 PDF 同批。
"""

import collections
import re
from pathlib import Path

SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
TEXT_EXT = {".txt", ".url", ".html", ".htm", ".ini", ".nfo", ".md", ".rtf",
            ".doc", ".docx", ".xls", ".xlsx", ".json", ".xml", ".csv"}
KW = re.compile(r"密码|解压|口令|password|passwd|pwd|提取码", re.I)


def main() -> int:
    files = [p for p in SRC.iterdir() if p.is_file()]
    print(f"源文件 {len(files)} 个")
    print("扩展名分布:", collections.Counter(p.suffix.lower() for p in files).most_common(12))

    pdfs = [p for p in files if p.suffix.lower() == ".pdf"]
    print(f"\nPDF {len(pdfs)} 个，最近 8 个按时间：")
    for p in sorted(pdfs, key=lambda x: x.stat().st_mtime)[-8:]:
        import datetime
        t = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
        print(f"  {t}  {p.stat().st_size / 2**20:>7.1f}MB  {p.name[:52]}")

    print("\n文本类文件：")
    got = 0
    for p in files:
        if p.suffix.lower() not in TEXT_EXT:
            continue
        got += 1
        try:
            raw = p.read_bytes()[:200000]
        except OSError:
            continue
        txt = raw.decode("utf-8", "ignore")
        hits = KW.findall(txt)
        print(f"  {p.name[:50]:<52} {p.stat().st_size:>8}B  关键词 {len(hits)}")
        if hits:
            for line in txt.splitlines():
                if KW.search(line):
                    print(f"      > {line.strip()[:110]}")
    print(f"文本类共 {got} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
