# -*- coding: utf-8 -*-
"""极简 XLSX 生成器（2026-10-30，零第三方依赖）

为什么自己写：项目是「纯标准库」部署（镜像里只有 Python + PyMySQL），
引入 openpyxl 要多带一个依赖和几个 MB，而导出只需要「一个工作表、表头加粗、
数字右对齐、列宽自适应」这几件事 —— xlsx 本质是个 zip 包几份 XML，够用就行。

用法：
    from xlsx_writer import build_xlsx
    data = build_xlsx("明细", ["列A", "列B"], [["文本", 123.45], ["x", 0]])
    open("out.xlsx", "wb").write(data)

限制（有意为之）：
  · 只支持单工作表
  · 不做公式、合并单元格、图片
  · 数字（int/float/Decimal）写数字单元格，其余按文本（inlineStr，不做共享字符串表）
"""
from __future__ import annotations

import io
import re
import zipfile
from decimal import Decimal

_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# Excel 默认行高 15 磅 ≈ 20 px（96 DPI）。图片锚点按行算，必须用它换算，
# 否则「高度 525 px 的图占了几行」算少了，下一张图会压住上一张的坐标轴标签。
_ROW_PX = 20


def _esc(s) -> str:
    s = _ILLEGAL.sub("", str(s))
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def _col_letter(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA"""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _is_num(v) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float, Decimal)):
        return True
    if isinstance(v, str):
        t = v.strip().replace(",", "").replace("¥", "").replace("￥", "")
        if not t:
            return False
        # 2026-11-28：`001` / `0007` 这种**前导零整数**是编号，不是数。
        # 写成数字单元格 Excel 会显示成 `1`，前导零直接丢了 —— 用户看到的编号
        # 跟界面（001）对不上。判成文本，原样保留。（`0` 与 `0.00` 仍是数字。）
        if re.fullmatch(r"0\d+", t):
            return False
        try:
            float(t)
            return True
        except ValueError:
            return False
    return False


def _num(v) -> str:
    t = str(v).strip().replace(",", "").replace("¥", "").replace("￥", "")
    f = float(t)
    # 整数不带小数点，避免 1000 显示成 1000.0
    return str(int(f)) if f == int(f) and abs(f) < 1e15 else repr(f)


def build_xlsx(sheet_name: str, columns: list[str], rows: list[list], *,
               widths: list[int] | None = None,
               images: list[dict] | None = None,
               image_sheet_name: str = "看板",
               pct_cols: set[int] | frozenset[int] | None = None) -> bytes:
    """生成 xlsx。images 非空时，**第一个工作表是图片页**（看板图），明细页排它后面。

    images 每项：{"data": PNG字节, "w": 像素宽, "h": 像素高}
               可带 "row"/"col" 指定锚点，默认按顺序纵向排（每张之间留空隙）。

    pct_cols：0 起始的列下标集合，这些列的**数值**用「百分比」格式显示（0.45 → 45.00%）。
             单元格底子仍是数值（能求和），只是显示成百分数。
    """
    n_cols = max(1, len(columns))
    n_rows = len(rows) + 1
    pct_cols = pct_cols or frozenset()

    # 列宽：没给就按内容估（中文字符按 2 个宽度算）
    if widths is None:
        widths = []
        for i, c in enumerate(columns):
            w = sum(2 if ord(ch) > 127 else 1 for ch in str(c))
            for r in rows[:200]:                       # 只抽样前 200 行，别扫全表
                if i < len(r):
                    w = max(w, sum(2 if ord(ch) > 127 else 1 for ch in str(r[i] or "")))
            widths.append(min(max(w + 2, 8), 42))

    out = io.StringIO()
    out.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    out.write('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    out.write(f'<dimension ref="A1:{_col_letter(n_cols-1)}{n_rows}"/>')
    # 冻结首行：滚动时表头不跑
    out.write('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
              'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
    out.write('<cols>')
    for i, w in enumerate(widths):
        out.write(f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>')
    out.write('</cols><sheetData>')

    # 表头（样式 1 = 加粗 + 浅灰底）
    out.write('<row r="1">')
    for i, c in enumerate(columns):
        out.write(f'<c r="{_col_letter(i)}1" s="1" t="inlineStr"><is><t xml:space="preserve">'
                  f'{_esc(c)}</t></is></c>')
    out.write('</row>')

    for ri, row in enumerate(rows, start=2):
        out.write(f'<row r="{ri}">')
        for ci in range(n_cols):
            v = row[ci] if ci < len(row) else ""
            ref = f"{_col_letter(ci)}{ri}"
            if v is None or v == "":
                continue
            if _is_num(v):
                if ci in pct_cols:
                    out.write(f'<c r="{ref}" s="2"><v>{_num(v)}</v></c>')
                else:
                    out.write(f'<c r="{ref}"><v>{_num(v)}</v></c>')
            else:
                out.write(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                          f'{_esc(v)}</t></is></c>')
        out.write('</row>')
    out.write('</sheetData></worksheet>')

    sheet_xml = out.getvalue()
    safe_sheet = _esc(sheet_name)[:31] or "Sheet1"

    files = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '</Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{safe_sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/></Relationships>',
        "xl/styles.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="3">'
            '<font><sz val="11"/><name val="宋体"/></font>'
            '<font><b/><sz val="11"/><name val="宋体"/></font>'
            # 3 号字体：看板图下方那行「口径说明」用的小号灰字
            '<font><sz val="9"/><color rgb="FF6B7280"/><name val="宋体"/></font></fonts>'
            '<fills count="3">'
            '<fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFEFEFEF"/><bgColor indexed="64"/>'
            '</patternFill></fill>'
            '</fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="4">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
            '<xf numFmtId="10" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
            '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            '</cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": sheet_xml,
    }

    if images:
        files.update(_image_parts(images, sheet_name, image_sheet_name,
                                  files["xl/worksheets/sheet1.xml"]))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        # [Content_Types].xml 必须是第一个
        for name in ("[Content_Types].xml", "_rels/.rels"):
            z.writestr(name, files.pop(name))
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def _image_parts(images: list[dict], detail_sheet: str, cover_sheet: str,
                 detail_xml: str) -> dict:
    """把 PNG 嵌进 xlsx（2026-10-30）：图片页在前、明细页在后。

    xlsx 是 zip + XML，插图片要同时补 5 处：
      xl/media/imageN.png、xl/drawings/drawing1.xml、drawing1 的 rels、
      sheet1 的 rels（指向 drawing）、[Content_Types] 里登记 png + drawing。

    排版（2026-11-24 重写）：每张图**上方一行写标题**，再按图片实际高度算下一张
    的起始行。原来的固定行距 22 行是错的 —— 导出图是 900×525 px，而 Excel 默认
    行高 15 磅 ≈ 20 px，525 px 要占 27 行；22 行的行距让下一张图的白色底把上一张
    的 x 轴标签压掉约 85 px（实测：类目标签整排看不见）。
    """
    EMU = 9525                      # 1 px = 9525 EMU（96 DPI）
    anchors, rels, media = [], [], {}
    titles = []                     # [(sheet 行号 1 起, 文字, 样式, 行高磅)]
    cur = 0                         # 当前块标题所在的 0 起行号

    for i, im in enumerate(images, start=1):
        raw = im.get("data") or b""
        if not raw:
            continue
        name = "image%d.png" % i
        media["xl/media/" + name] = raw
        cx = int(im.get("w", 900)) * EMU
        cy = int(im.get("h", 400)) * EMU
        px_h = int(im.get("h", 400))
        if im.get("row") is not None:            # 调用方显式指定时按它来（兼容旧行为）
            row = int(im["row"])
            title_row = row - 1
        else:
            title_row = cur
            row = cur + (2 if str(im.get("sub") or "").strip() else 1)
        cur = row + max(1, -(-px_h // _ROW_PX)) + 1     # ceil + 1 行间距
        label = str(im.get("name") or ("图%d" % i)).strip()
        if label:
            titles.append((title_row + 1, label, 1, 22))
        sub = str(im.get("sub") or "").strip()
        if sub and im.get("row") is None:
            # 口径说明紧贴标题下面，小号灰字 —— 导出件离开页面后，
            # 「黄 ≤180 / 红 >365」「起算＝竣工验收报告时间」这类意思全靠它，不能丢。
            titles.append((title_row + 2, sub, 3, 15))
        col = int(im.get("col", 0))
        rid = "rId%d" % i
        rels.append('<Relationship Id="%s" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                    'Target="../media/%s"/>' % (rid, name))
        anchors.append(
            '<xdr:oneCellAnchor>'
            '<xdr:from><xdr:col>%d</xdr:col><xdr:colOff>0</xdr:colOff>'
            '<xdr:row>%d</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>'
            '<xdr:ext cx="%d" cy="%d"/>'
            '<xdr:pic><xdr:nvPicPr>'
            '<xdr:cNvPr id="%d" name="%s"/><xdr:cNvPicPr/></xdr:nvPicPr>'
            '<xdr:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
            '<xdr:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr>'
            '</xdr:pic><xdr:clientData/></xdr:oneCellAnchor>'
            % (col, row, cx, cy, i, _esc(label) or ("图表%d" % i), rid, cx, cy))

    if not media:
        return {}

    drawing = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
               'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
               'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
               + "".join(anchors) + '</xdr:wsDr>')

    out = {
        "xl/drawings/drawing1.xml": drawing,
        "xl/drawings/_rels/drawing1.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels) + '</Relationships>',
        "xl/worksheets/_rels/sheet1.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" '
            'Target="../drawings/drawing1.xml"/></Relationships>',
    }
    out.update(media)
    _patch_for_images(out, detail_sheet, cover_sheet, detail_xml, titles)
    return out


def _patch_for_images(parts: dict, detail_sheet: str, cover_sheet: str,
                      detail_xml: str, titles: list | None = None) -> None:
    """改写 Content_Types / workbook / sheet1，让它们指向图片与两个工作表。

    `titles` = [(sheet 行号 1 起, 文字)]：写进「看板」页的标题行（加粗 + 浅灰底，
    样式 1）。为什么标题要写成单元格而不是画进图里：单元格是矢量文字，缩放不糊，
    也不用为了加标题重排 ECharts 布局（那会把图挤变形）。
    """
    parts["[Content_Types].xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/drawings/drawing1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>')

    # 明细页挪到 sheet2；sheet1 改造成「看板」= 标题行 + 图片的空白表
    parts["xl/worksheets/sheet2.xml"] = detail_xml

    # 标题行：A 列写标题（样式 1 加粗浅灰）+ 可选的一行口径说明（样式 3 小号灰字）
    rows_xml = []
    for r, text, style, ht in sorted(titles or []):
        rows_xml.append(
            f'<row r="{r}" ht="{ht}" customHeight="1">'
            f'<c r="A{r}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_esc(text)}</t></is></c>'
            f'</row>')
    parts["xl/worksheets/sheet1.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
        '<sheetFormatPr defaultRowHeight="15"/>'
        + ("<sheetData>" + "".join(rows_xml) + "</sheetData>" if rows_xml else "<sheetData/>")
        + '<drawing r:id="rId1"/></worksheet>')

    # 🚨 2026-11-13 修（用户实测报障「报表导出只有图没有数据」）：
    # 原来图片页是 sheet1、且是**默认激活页** —— 用户打开 Excel 看到的就是 4 张图，
    # 明细数据其实在 sheet2 的「合同明细」标签页里，只是没人会去点。
    # xlsx 的 workbook 子元素顺序有硬性要求：bookViews 必须在 sheets 之前。
    parts["xl/workbook.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<bookViews><workbookView activeTab="1"/></bookViews>'
        '<sheets><sheet name="' + _esc(cover_sheet)[:31] + '" sheetId="1" r:id="rId1"/>'
        '<sheet name="' + _esc(detail_sheet)[:31] + '" sheetId="2" r:id="rId2"/></sheets></workbook>')

    parts["xl/_rels/workbook.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/></Relationships>')
