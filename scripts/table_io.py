# -*- coding: utf-8 -*-
"""table_io.py —— 表格文件读取层（Excel / CSV / TSV / 伪 xls，仅 Python 标准库）。

支持格式（v1.1.1 多格式导入）：
  - .xlsx / .xlsm ：OOXML（zip + XML）。自带 sharedStrings、inlineStr、公式缓存值、
                    Excel 日期序列号（依据 styles.xml 的 cellXfs/numFmt 判定日期样式）；
  - .csv/.txt/.tsv：UTF-8(BOM) / GBK(GB18030) 自动解码 + 分隔符嗅探（, ; \\t |）；
  - 伪 .xls       ：ERP/系统导出的「HTML 表格」文件（<table> 结构）自动识别；
  - .xls 真二进制（OLE2/BIFF）与 .xlsb：明确拒绝并提示另存为 .xlsx / CSV。

统一输出 rows = list[list[str]]，交由 server.py 复用既有导入校验逻辑
（表头别名映射 / 逐行校验 / 幂等去重），本模块不做业务判断。
所有解析均在本机完成，不产生任何外发请求。

对外接口：
  sniff_format(data: bytes, filename: str = "") -> str
  decode_text(data: bytes) -> tuple[str, str]
  text_rows(text: str) -> list[list[str]]
  xlsx_sheets(data: bytes) -> list[tuple[str, list[list[str]]]]
  html_table_rows(data: bytes) -> list[list[str]]
  serial_to_str(x: float) -> str          # Excel 日期序列号 → ISO 字符串
  TABLE_EXTS / REJECT_EXTS                # 前端与校验共用的扩展名清单
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import re
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

# 命名空间
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NSR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

TABLE_EXTS = {".xlsx", ".xlsm", ".csv", ".txt", ".tsv"}
# 明确不支持（可识别但需用户另存）
REJECT_EXTS = {".xls", ".xlsb", ".et", ".ods"}

# Excel 内置日期/时间数字格式 ID（含东亚日期格式）
_BUILTIN_DATE_IDS = set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47} | set(range(50, 59))

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"
_CELLREF = re.compile(r"^([A-Z]{1,3})(\d+)?$")


# ================================================================ 格式嗅探
def sniff_format(data: bytes, filename: str = "") -> str:
    """返回 ooxml / xls / xlsb / html / text / empty / unknown。

    判定顺序：魔数优先（内容可信）→ 文本解码后探测 HTML 表格 → 其余按文本处理。
    """
    if not data:
        return "empty"
    if data[:4] == _ZIP_MAGIC:
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except Exception:
            return "unknown"
        if "xl/workbook.xml" in names:
            return "ooxml"
        if any(n.startswith("xl/worksheets/") and n.endswith(".bin") for n in names):
            return "xlsb"                      # xlsb 同为 zip，但工作表是二进制
        return "unknown"
    if data[:8] == _OLE2_MAGIC:
        return "xls"
    if b"\x00" in data[:2048]:
        return "unknown"                       # 含 NUL 的二进制流非文本表格
    text, _enc = decode_text(data)
    low = text[:4096].lower()
    if "<table" in low or "<html" in low or "<tr" in low:
        return "html"
    return "text"


def decode_text(data: bytes) -> tuple[str, str]:
    """按 UTF-8(BOM) → GB18030 → UTF-8 容错 的顺序解码，返回 (文本, 编码名)。

    Excel 中文版另存的 CSV 默认 GBK，故这里必须容错，否则中文表头会变乱码。
    """
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace"), "UTF-8(BOM)"
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc), enc.upper().replace("GB18030", "GBK")
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "UTF-8(容错)"


# ================================================================ 文本表格（CSV/TSV/TXT）
def _count_delims(line: str, delim: str) -> int:
    """统计一行中「引号外」的分隔符个数（简易状态机，容忍 "" 转义）。"""
    n, in_q = 0, False
    for ch in line:
        if ch == '"':
            in_q = not in_q
        elif ch == delim and not in_q:
            n += 1
    return n


def detect_delimiter(text: str) -> str:
    """分隔符嗅探：取前 20 个非空行中「出现次数最多且最稳定」的候选。"""
    lines = [ln for ln in text.splitlines() if ln.strip()][:20]
    if not lines:
        return ","
    best, best_score = ",", -1.0
    for d in (",", "\t", ";", "|"):
        counts = [_count_delims(ln, d) for ln in lines]
        total = sum(counts)
        if total == 0:
            continue
        nonzero = [c for c in counts if c > 0]
        # 分数：平均数量 × 行间一致性（同列数越一致越可信）
        consistency = len(nonzero) / len(counts)
        mode_hits = max((counts.count(v) for v in set(counts) if v > 0), default=0) / len(counts)
        score = (total / len(counts)) * consistency * mode_hits
        if score > best_score:
            best, best_score = d, score
    return best


def text_rows(text: str) -> list[list[str]]:
    """文本 → rows。自动去 BOM、嗅探分隔符，单元格两端空白清理。"""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    delim = detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    return [[(c or "").strip() for c in row] for row in reader]


# ================================================================ Excel 序列号 / 数字
def serial_to_str(x: float) -> str:
    """Excel 日期序列号 → ISO 字符串（1900 闰年 bug 已按 <60 偏移处理）。"""
    days = int(x)
    frac = x - days
    base = _dt.date(1899, 12, 31) if days < 60 else _dt.date(1899, 12, 30)
    d = base + _dt.timedelta(days=days)
    if frac <= 1e-9:
        return d.isoformat()
    secs = int(round(frac * 86400))
    hh, rem = divmod(secs, 3600)
    mm, ss = divmod(rem, 60)
    if days == 0:                              # 纯时间单元格
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{d.isoformat()} {hh:02d}:{mm:02d}:{ss:02d}"


def _num_to_str(f: float) -> str:
    """数值 → 字符串：整数不带小数点，小数取 double 的最短往返表示。

    ⚠️ 2026-11-03 修「金额显示 2729361.1400000001」：原来用 `f"{f:.10f}"` 保留 10 位小数，
    而 xlsx 内部存的是 double 的十进制长写法（'2729361.1400000001'），转成 float 后
    再格式化 10 位，就把 double 表示不了的尾巴又请回来了（数值差 1e-10，看着像脏数据）。
    `repr(float)` 给的是「能唯一还原这个 double 的最短写法」—— 既能抹掉这类噪音，
    又不会抹掉真实精度（如回款率 0.899999998107929 该有的位数一位不少）。
    """
    if f == int(f) and abs(f) < 1e15:
        return str(int(f))
    s = repr(f)
    # xlsx 里公式算出来的值常带 double 垃圾尾巴（8121.04999999999 / -223.299999999999）——
    # 这类不是真实精度，按 6 位小数收一下（金额、比率都没到 7 位小数的业务含义）。
    if "." in s:
        frac = s.split(".")[1]
        if len(frac) > 6:
            r = round(f, 6)
            s = repr(r)
            if s.endswith(".0"):
                s = s[:-2]
    if "e" in s or "E" in s:                    # 科学计数法 → 展开成普通小数
        s = f"{f:.12f}".rstrip("0").rstrip(".")
    return s or "0"


# ================================================================ XLSX（OOXML）
def _text_of(el) -> str:
    """取元素内所有 <t> 文本（兼容富文本 multiple runs）。"""
    return "".join((t.text or "") for t in el.iter(_NS + "t"))


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        raw = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    return [_text_of(si) for si in root.findall(_NS + "si")]


def _numfmt_is_date(numfmt_id: int, custom: dict[int, str]) -> bool:
    if numfmt_id in _BUILTIN_DATE_IDS:
        return True
    if numfmt_id < 164:
        return False
    code = custom.get(numfmt_id, "")
    if not code:
        return False
    # 去掉 [$-409]/[Red] 段落与 "字面量" 后，看是否含日期时间占位符
    code = re.sub(r"\[[^\]]*\]", "", code)
    code = re.sub(r'"[^"]*"', "", code)
    return bool(re.search(r"[yYmMdDhHsS]", code))


def _date_style_indexes(zf: zipfile.ZipFile) -> set[str]:
    """返回需要按日期解释的 cellXfs 索引（字符串形式，与 cell 的 s 属性一致）。"""
    custom: dict[int, str] = {}
    xfs: list[int] = []
    try:
        root = ET.fromstring(zf.read("xl/styles.xml"))
    except Exception:
        return set()
    for nf in root.iter(_NS + "numFmt"):
        try:
            custom[int(nf.get("numFmtId") or -1)] = nf.get("formatCode") or ""
        except (TypeError, ValueError):
            continue
    cxs = root.find(_NS + "cellXfs")
    if cxs is not None:
        for xf in cxs.findall(_NS + "xf"):
            try:
                xfs.append(int(xf.get("numFmtId") or 0))
            except ValueError:
                xfs.append(0)
    return {str(i) for i, nid in enumerate(xfs) if _numfmt_is_date(nid, custom)}


def _col_index(ref: str) -> int:
    """'BC12' → 列号 54（0 起）。非法引用返回 -1。"""
    m = _CELLREF.match((ref or "").upper())
    if not m:
        return -1
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _cell_value(c, shared: list[str], date_styles: set[str]) -> str:
    t = c.get("t") or "n"
    if t == "inlineStr":
        el = c.find(_NS + "is")
        return _text_of(el) if el is not None else ""
    v = c.find(_NS + "v")
    if t == "s":                               # 共享字符串
        if v is None or v.text is None:
            return ""
        try:
            return shared[int(v.text)]
        except (ValueError, IndexError):
            return ""
    if t in ("str", "e"):                      # 公式结果 / 错误值
        return (v.text or "").strip() if v is not None else ""
    if t == "b":                               # 布尔
        return "TRUE" if (v is not None and (v.text or "").strip() not in ("", "0")) else "FALSE"
    if v is None or v.text is None:            # 空单元格
        return ""
    raw = v.text.strip()
    if not raw:
        return ""
    if _numfmt_is_date_s(c, date_styles):
        try:
            return serial_to_str(float(raw))
        except ValueError:
            return raw
    try:
        return _num_to_str(float(raw))
    except ValueError:
        return raw


def _numfmt_is_date_s(c, date_styles: set[str]) -> bool:
    return (c.get("s") or "") in date_styles


def _read_sheet(xml_bytes: bytes, shared: list[str], date_styles: set[str]) -> list[list[str]]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []
    rows_out: list[list[str]] = []
    for row in root.iter(_NS + "row"):
        cells: dict[int, str] = {}
        auto = 0
        maxc = -1
        for c in row.findall(_NS + "c"):
            ci = _col_index(c.get("r") or "")
            if ci < 0:
                ci = auto
            auto = ci + 1
            cells[ci] = _cell_value(c, shared, date_styles)
            if ci > maxc:
                maxc = ci
        if maxc < 0:
            rows_out.append([])
            continue
        line = [cells.get(i, "") for i in range(maxc + 1)]
        while line and line[-1] == "":         # 去行尾空列
            line.pop()
        rows_out.append(line)
    while rows_out and not any(x.strip() for x in rows_out[-1]):   # 去尾部空行
        rows_out.pop()
    return rows_out


def _sheet_targets(zf: zipfile.ZipFile) -> list[tuple[str, str, str]]:
    """读 workbook.xml + rels，返回 [(工作表名, zip 内路径, 状态)]，保持工作簿顺序。

    ⚠️ 2026-11-02：必须把 `state` 一起读出来。用户那份「晨越项目经营融合表」里
    4 个工作表有 3 个是 **hidden** —— Excel 底部只看得到「01 项目主档」一个标签，
    但解析时把 4 页全读了，于是 02/03 也被当合同导进去，1041 条重复、528 个编号被改。
    用户反复说"我只看到一页"，其实他没错，是程序看不见的那几页也被导了。
    """
    out: list[tuple[str, str, str]] = []
    rels: dict[str, str] = {}
    rels: dict[str, str] = {}
    try:
        rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rroot:
            if rel.get("Id"):
                rels[rel.get("Id")] = rel.get("Target") or ""
    except Exception:
        pass
    try:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        sheets = wb.find(_NS + "sheets")
        for i, sh in enumerate(sheets.findall(_NS + "sheet") if sheets is not None else []):
            name = sh.get("name") or f"Sheet{i + 1}"
            target = rels.get(sh.get(_NSR + "id") or sh.get("id") or "", "")
            if target:
                path = target.lstrip("/")
                if not path.startswith("xl/"):
                    path = "xl/" + path
            else:
                path = f"xl/worksheets/sheet{i + 1}.xml"
            # state: visible / hidden / veryHidden（veryHidden 只能在 VBA 里改回来）
            out.append((name, path, sh.get("state") or "visible"))
    except Exception:
        pass
    if not out:                                # 兜底：直接枚举工作表 XML
        for n in sorted(n for n in zf.namelist()
                        if re.match(r"xl/worksheets/sheet\d+\.xml$", n)):
            out.append((n.rsplit("/", 1)[-1], n, "visible"))
    return out


def xlsx_hidden_sheets(data: bytes) -> list[tuple[str, int]]:
    """返回被隐藏的工作表 [(名, 数据行数)]，用于导入后提示"这几页没导"。"""
    hidden = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared = _shared_strings(zf)
        date_styles = _date_style_indexes(zf)
        for name, path, state in _sheet_targets(zf):
            if state == "visible":
                continue
            try:
                rows = _read_sheet(zf.read(path), shared, date_styles)
            except Exception:
                rows = []
            hidden.append((name, max(0, len(rows) - 1)))
    return hidden


def xlsx_sheets(data: bytes, include_hidden: bool = False) -> list[tuple[str, list[list[str]]]]:
    """解析 xlsx/xlsm → [(工作表名, rows)]。

    2026-11-02：**默认只导可见工作表**。隐藏页是作者不打算给人看的（比如中间计算页、
    汇总页），把它们当数据导进去会造成重复统计；真需要时传 include_hidden=True。
    """
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared = _shared_strings(zf)
        date_styles = _date_style_indexes(zf)
        sheets = []
        for name, path, state in _sheet_targets(zf):
            if state != "visible" and not include_hidden:
                continue
            try:
                raw = zf.read(path)
            except KeyError:
                continue
            sheets.append((name, _read_sheet(raw, shared, date_styles)))
    if not sheets:
        raise ValueError("Excel 文件中未找到工作表（文件可能损坏或为不支持的格式）")
    return sheets


# ================================================================ 伪 xls（HTML 表格）
class _FirstTableParser(HTMLParser):
    """只抽取第一个 <table> 的 tr/td/th，作为表格行输出。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table: list[list[str]] | None = None
        self._depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self.table = []
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif self._cell is not None and tag == "br":
            self._cell.append("\n")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            assert self._row is not None
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._depth == 1 and self._row is not None:
            assert self.table is not None
            self.table.append(self._row)
            self._row = None
        elif tag == "table":
            self._depth = max(0, self._depth - 1)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def html_table_rows(data: bytes) -> list[list[str]]:
    """解析「HTML 表格」式 xls（用友/金蝶等 ERP 常见导出）→ rows。"""
    text, _enc = decode_text(data)
    p = _FirstTableParser()
    try:
        p.feed(text)
    except Exception as e:                     # 容错：截断的 HTML 也尽量给出行
        if p.table is None:
            raise ValueError(f"HTML 表格解析失败：{e}") from e
    if not p.table:
        raise ValueError("未在文件中找到表格（<table>）结构")
    return [[c for c in row] for row in p.table]
