# 出处: <运行时目录>\tools\xlsxwriter_lite.py @ 2026-12-06
# 归集：原样复制进 vendor/ 作为本项目依赖；不跨目录 import（便携包要能整体拷走）。
# 同步核对 2026-12-06 18:28：源文件当日 17:45 仅在 __main__ 演示块新增一行
#   sys.stdout.reconfigure(...)（且源未 import sys，直接跑会 NameError）。
# 本工具以库方式 import，永不进该分支，故不带入，避免复制上游缺陷。
# -*- coding: utf-8 -*-
"""极简 xlsx 写出器（纯标准库，无 openpyxl 依赖）。

本机离线装不了 openpyxl，但归档表必须保持 organizer 的版式：
表头深蓝底白字、正文细边框 + 自动换行、列宽、冻结窗格、自动筛选、橙色高亮行。

用法::

    from xlsxwriter_lite import Workbook
    wb = Workbook()
    ws = wb.sheet('说明')
    ws.widths([22, 100])
    ws.append(['标题', ''], S.TITLE)
    ws.append(['生成时间', '2026-11-05'], S.BOLD)
    ws2 = wb.sheet('链接总表')
    ws2.append(['序号', '链接'], S.HEAD)
    ws2.append([1, 'https://x'], S.BODY)
    ws2.widths([6, 60])
    ws2.freeze('C2')
    ws2.autofilter()
    wb.save(os.path.join(tempfile.gettempdir(), 'out.xlsx'))

样式用 `S` 里的整数索引（对应 styles.xml 的 cellXfs 顺序）。
"""
import os
import re
import zipfile

# ------------------------------------------------------------------ 样式索引
class S:
    BASE = 0      # 默认（无边框）
    HEAD = 1      # 表头：深蓝底、白字粗体、居中、细边框
    BODY = 2      # 正文：细边框、顶端对齐、自动换行
    BODY_HL = 3   # 正文高亮：橙底（已删除行）
    TITLE = 4     # 大标题：粗体 14、深蓝字
    SUB = 5       # 副标题：粗体 11、蓝字
    BOLD = 6      # 粗体（说明表左列）
    CENTER = 7    # 居中 + 边框（数字列）
    NUM = 8       # 数字正文（边框、右对齐）


_ILLEGAL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _esc(s):
    s = _ILLEGAL.sub('', s)
    return (s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
             .replace('"', '&quot;'))


def _colname(n):
    """1 → A, 27 → AA"""
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class Sheet:
    def __init__(self, name):
        self.name = name
        self.rows = []          # [(values, style)]
        self._widths = {}
        self._freeze = None
        self._filter = None
        self._merge = []

    # ---------------- 写入 ----------------
    def append(self, values, style=S.BASE):
        self.rows.append((list(values), style))
        return self

    def widths(self, ws):
        for i, w in enumerate(ws, 1):
            self._widths[i] = w
        return self

    def freeze(self, cell):
        """'C2' → 冻结前 1 行、前 2 列"""
        self._freeze = cell
        return self

    def autofilter(self, ref=None):
        self._filter = ref or 'A1'
        return self

    def merge(self, ref):
        self._merge.append(ref)
        return self

    # ---------------- XML ----------------
    def _sheet_xml(self):
        maxc = max((len(r[0]) for r in self.rows), default=1)
        cols = ''
        if self._widths:
            parts = []
            for i in range(1, maxc + 1):
                w = self._widths.get(i, 10)
                parts.append('<col min="%d" max="%d" width="%.1f" customWidth="1"/>'
                             % (i, i, w))
            cols = '<cols>%s</cols>' % ''.join(parts)

        freeze_xml = ''
        if self._freeze:
            m = re.match(r'([A-Z]+)(\d+)', self._freeze)
            cidx = 0
            for ch in m.group(1):
                cidx = cidx * 26 + (ord(ch) - 64)
            top = int(m.group(2)) - 1
            attrs = 'topLeftCell="%s" activePane="bottomRight" state="frozen"' % self._freeze
            if top and cidx - 1:
                freeze_xml = ('<pane xSplit="%d" ySplit="%d" %s/>'
                              '<selection pane="bottomRight"/>' % (cidx - 1, top, attrs))
            elif top:
                freeze_xml = ('<pane ySplit="%d" topLeftCell="%s" activePane="bottomLeft" state="frozen"/>'
                              % (top, self._freeze))
            else:
                freeze_xml = ('<pane xSplit="%d" topLeftCell="%s" activePane="topRight" state="frozen"/>'
                              % (cidx - 1, self._freeze))

        af = ''
        if self._filter:
            if ':' in self._filter:
                ref = self._filter
            else:
                nrow = max(len(self.rows), 1)
                ref = 'A1:%s%d' % (_colname(maxc), nrow)
            af = '<autoFilter ref="%s"/>' % ref

        body = []
        for ri, (vals, style) in enumerate(self.rows, 1):
            cells = []
            for ci, v in enumerate(vals, 1):
                ref = '%s%d' % (_colname(ci), ri)
                if v is None or v == '':
                    cells.append('<c r="%s" s="%d"/>' % (ref, style))
                    continue
                if isinstance(v, bool):
                    cells.append('<c r="%s" s="%d" t="b"><v>%d</v></c>'
                                 % (ref, style, 1 if v else 0))
                elif isinstance(v, (int, float)):
                    cells.append('<c r="%s" s="%d"><v>%s</v></c>'
                                 % (ref, style, repr(v) if isinstance(v, float) else v))
                else:
                    cells.append('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                                 % (ref, style, _esc(str(v))))
            body.append('<row r="%d">%s</row>' % (ri, ''.join(cells)))

        merges = ''
        if self._merge:
            merges = ('<mergeCells count="%d">%s</mergeCells>'
                      % (len(self._merge),
                         ''.join('<mergeCell ref="%s"/>' % m for m in self._merge)))

        # ★ 子元素顺序必须严格按 OOXML schema：
        #   sheetViews → sheetFormatPr → cols → sheetData → autoFilter → mergeCells
        #   顺序错了 Excel/WPS 会提示「内容需要修复」，并把表当空表打开。
        nrow = max(len(self.rows), 1)
        dim = '<dimension ref="A1:%s%d"/>' % (_colname(maxc), nrow)

        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '%s'
            '<sheetViews><sheetView workbookViewId="0">%s</sheetView></sheetViews>'
            '<sheetFormatPr defaultRowHeight="15"/>'
            '%s'
            '<sheetData>%s</sheetData>'
            '%s%s'
            '</worksheet>' % (dim, freeze_xml, cols, ''.join(body), af, merges)
        )


class Workbook:
    def __init__(self):
        self.sheets = []

    def sheet(self, name):
        ws = Sheet(name)
        self.sheets.append(ws)
        return ws

    # ---------------- 保存 ----------------
    def save(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        n = len(self.sheets)
        tmp = path + '.tmp'
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('[Content_Types].xml', self._ct(n))
            z.writestr('_rels/.rels', self._rels())
            z.writestr('xl/workbook.xml', self._wb_xml())
            z.writestr('xl/_rels/workbook.xml.rels', self._wb_rels(n))
            z.writestr('xl/styles.xml', _STYLES)
            for i in range(n):
                z.writestr('xl/worksheets/sheet%d.xml' % (i + 1),
                           self.sheets[i]._sheet_xml())
        os.replace(tmp, path)
        return path

    def _ct(self, n):
        over = ''.join(
            '<Override PartName="/xl/worksheets/sheet%d.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/>' % (i + 1) for i in range(n))
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.'
                'openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                '<Override PartName="/xl/styles.xml" ContentType="application/vnd.'
                'openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                '%s</Types>' % over)

    def _rels(self):
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                '</Relationships>')

    def _wb_xml(self):
        items = ''.join(
            '<sheet name="%s" sheetId="%d" r:id="rId%d"/>'
            % (_esc(ws.name[:31]), i + 1, i + 1)
            for i, ws in enumerate(self.sheets))
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets>%s</sheets></workbook>' % items)

    def _wb_rels(self, n):
        items = ''.join(
            '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>'
            % (i + 1, i + 1) for i in range(n))
        items += ('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/'
                  'officeDocument/2006/relationships/styles" Target="styles.xml"/>' % (n + 1))
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '%s</Relationships>' % items)


# ------------------------------------------------------------------ styles.xml
# cellXfs 顺序必须与 S 里的索引严格对应
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="6">'
      '<font><sz val="11"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'                        # 0 默认
      '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'  # 1 表头白粗
      '<font><b/><sz val="14"/><color rgb="FF1F3864"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'  # 2 大标题
      '<font><b/><sz val="11"/><color rgb="FF305496"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'  # 3 副标题
      '<font><b/><sz val="11"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'                    # 4 粗体
      '<font><sz val="10"/><color rgb="FF808080"/><name val="\u5fae\u8f6f\u96c5\u9ed1"/></font>'      # 5 灰小
    '</fonts>'
    '<fills count="5">'
      '<fill><patternFill patternType="none"/></fill>'
      '<fill><patternFill patternType="gray125"/></fill>'
      '<fill><patternFill patternType="solid"><fgColor rgb="FF305496"/><bgColor indexed="64"/></patternFill></fill>'
      '<fill><patternFill patternType="solid"><fgColor rgb="FFFCE4D6"/><bgColor indexed="64"/></patternFill></fill>'
      '<fill><patternFill patternType="solid"><fgColor rgb="FFE2EFDA"/><bgColor indexed="64"/></patternFill></fill>'
    '</fills>'
    '<borders count="2">'
      '<border><left/><right/><top/><bottom/><diagonal/></border>'
      '<border>'
        '<left style="thin"><color rgb="FFBFBFBF"/></left>'
        '<right style="thin"><color rgb="FFBFBFBF"/></right>'
        '<top style="thin"><color rgb="FFBFBFBF"/></top>'
        '<bottom style="thin"><color rgb="FFBFBFBF"/></bottom>'
        '<diagonal/>'
      '</border>'
    '</borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="9">'
      # 0 BASE
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
      # 1 HEAD
      '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" '
        'applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
      # 2 BODY
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" '
        'applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'
      # 3 BODY_HL（橙底）
      '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" '
        'applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'
      # 4 TITLE
      '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
      # 5 SUB
      '<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
      # 6 BOLD
      '<xf numFmtId="0" fontId="4" fillId="0" borderId="0" xfId="0" applyFont="1" '
        'applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'
      # 7 CENTER
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" '
        'applyAlignment="1"><alignment horizontal="center" vertical="top"/></xf>'
      # 8 NUM
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" '
        'applyAlignment="1"><alignment horizontal="right" vertical="top"/></xf>'
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


if __name__ == '__main__':
    import tempfile
    wb = Workbook()
    a = wb.sheet('说明')
    a.widths([22, 100])
    a.append(['链接去重与密码库整合报告', ''], S.TITLE)
    a.append(['生成时间', '2026-11-05 19:30'], S.BOLD)
    b = wb.sheet('链接总表(去重)')
    b.append(['序号', '链接', '类型', '注释/标题'], S.HEAD)
    for i in range(3):
        b.append([i + 1, 'https://example.com/%d' % i, '网盘', '测试标题 <&>'], S.BODY)
    b.widths([6, 60, 14, 50])
    b.freeze('C2')
    b.autofilter()
    p = os.path.join(tempfile.gettempdir(), 'xl_test.xlsx')
    wb.save(p)
    print('写出', p, os.path.getsize(p), '字节')
    with zipfile.ZipFile(p) as z:
        print('内部文件:', z.namelist())
