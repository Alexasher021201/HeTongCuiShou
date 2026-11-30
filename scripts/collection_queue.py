# -*- coding: utf-8 -*-
"""collection_queue.py —— 「催收队列」快照构建（只读投影，不碰 contracts/receivables）。

背景（2026-10-15 用户改造需求）
--------------------------------
催收作战台原「合同作业」卡（应收节点 + 动作流水两表）改为一张 15 列的
「催收队列」表。这 15 列里有一半**台账算不出来**：

  · 项目类型、全部合同金额、晨越合同金额、所属片区 —— contracts.csv 无此列；
  · 回款率（实际）、开票笔数 —— receivables.csv 的 invoice_no 全空，无法反算。

所以它只能是财务报告 `项目收款分析（主表）.xlsx` 的**快照**，不能现算。
本脚本把该表的 15 列抽成一个独立 CSV（`台账/催收队列.csv`），
契约与台账三表一致：无 BOM、CRLF、UTF-8；中文表头即列顺序即展示顺序。

⚠️ 取值保真（2026-10-15 修正）
------------------------------
源表里「无 / 暂无 / - / ? / ？」这些**是真实取值**，不是空值：竣工验收报告时间的「无」(178 行)、
所属片区的「/」(73 行)、项目现实进度的「？」(10 行)、合同签订时间的「无」(3 行)。
早期版本把它们统一折成空白，导致页面显示「—」、筛选下拉缺少这些项 —— 与源表 Excel 的
自动筛选对不上（用户报的重大错误）。现在**只有单元格本来就空**才算空，其余逐字保留；
金额/回款率/开票笔数只做数字格式化（2 位小数 / 6 位小数 / 取整），非数字一律原样。

源表最后一行是「合计」行（序号列写「合计」、项目名称为空），按设计跳过 —— 它不是项目。

用法
----
    python scripts/collection_queue.py                     # 用默认源表路径
    python scripts/collection_queue.py <源表.xlsx> <输出.csv>

源表路径默认取项目外层目录的 `项目收款分析（主表）.xlsx`；找不到则报错退出，
绝不生成空表覆盖已有快照（避免「静默清空」这类假信号）。
"""
from __future__ import annotations
import csv
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from table_io import xlsx_sheets, text_rows, sniff_format, decode_text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LEDGER_DIR = ROOT / "台账"
OUT_PATH = LEDGER_DIR / "催收队列.csv"
SRC_NAME = "项目收款分析（主表）.xlsx"
# 源表位置：**只有一个固定位置**（项目外层目录，即现行布局）。
# 2026-10-15 用户口径：「文件名字不是一成不变的，找不到就提示，不要去写查找路径」——
# 所以取消了多候选探测（原先会在项目外层/同级/项目内/当前目录四处找：既受启动方式影响，
# 也等于替用户猜文件在哪）。找不到就报错并把**期望的完整路径**写清楚。
# 需要放到别处时，用环境变量 HTCS_SOURCE_XLSX 显式指定绝对路径（显式配置，不是搜索）。
DEFAULT_SRC = ROOT.parent.parent / SRC_NAME


def resolve_source() -> Path:
    """源表路径：环境变量 HTCS_SOURCE_XLSX 优先，否则就是项目外层目录那一个固定位置。"""
    env = os.environ.get("HTCS_SOURCE_XLSX", "").strip()
    return Path(env) if env else DEFAULT_SRC


def source_hint() -> str:
    """源表找不到时的提示：给出期望的完整路径（不做任何目录搜索）。"""
    return str(DEFAULT_SRC)

# 用户确认的 15 列，顺序即展示顺序（原文逐字）
QUEUE_COLS = [
    "项目名称", "项目类型", "业主单位（甲方单位）", "合同签订时间", "竣工验收报告时间",
    "全部合同金额", "晨越合同金额", "实际合同额（依据实际投资额）", "已回款金额",
    "未收款金额（依据实际投资额）", "回款率", "回款率（实际）", "开票笔数",
    "项目现实进度", "所属片区",
]

# 金额类列（补 2 位小数）；比率类列（存小数，前端按百分比渲染）
_AMOUNT_COLS = ("全部合同金额", "晨越合同金额", "实际合同额（依据实际投资额）",
                "已回款金额", "未收款金额（依据实际投资额）")
_RATE_COLS = ("回款率", "回款率（实际）")
_INT_COLS = ("开票笔数",)

# ⚠️ 2026-10-15 修正（用户报的重大错误）：这里原来有一张「空值写法」白名单
#    {"", "无", "none", "null", "n/a", "空", "暂无", "未填", "待补", "-", "—", "/", "\\", "?", "？", …}
#    凡是命中的都折成空白 —— 但源表里这些**就是真实取值**，不是空值：
#      · 竣工验收报告时间「无」×178 行（= 没有竣工报告）  · 所属片区「/」×73 行
#      · 项目现实进度「？」×10 行（待确认）              · 合同签订时间「无」×3 行
#    被折掉之后，页面上这些格子显示成「—」，筛选下拉里也没有「？」「无」「/」这几项，
#    与源表 Excel 的筛选下拉对不上（Excel 里「？」(10)、「无」(178)、「/」(73) 都是可筛项）。
#    现在只把「单元格本来就是空」当空值，其余**逐字保留**（一个字都不改、不编造）。
_NULLS = {"",}


def _hkey(s: str) -> str:
    """表头归一化：去空白、统一括号（全角→半角）、小写。用于容错匹配。"""
    s = str(s or "").strip().replace("\n", "").replace("\r", "")
    s = s.replace("（", "(").replace("）", ")").replace("　", "")
    return "".join(s.split()).lower()


def _clean(v) -> str:
    """只做去空白。**不再**把「无 / 暂无 / - / ? / ？」这类真实取值折成空串。"""
    return str(v if v is not None else "").strip()


def _fmt_amount(s: str) -> str:
    """金额 → 保留 2 位小数的干净串；非数字原样返回（不编造）。"""
    if not s:
        return ""
    try:
        return f"{float(s):.2f}"
    except (TypeError, ValueError):
        return s


def _fmt_rate(s: str) -> str:
    """回款率源表存的是小数（0.4537＝45.37%）；保留 6 位小数，前端乘 100 渲染。

    非数字**原样返回**（与 _fmt_amount 同口径）—— 原来这里 return ""，会把源表里
    像「无」这样的真实取值悄悄吞成空白（2026-10-15 一并修正）。"""
    if not s:
        return ""
    try:
        return f"{float(s):.6f}"
    except (TypeError, ValueError):
        return s


def _fmt_int(s: str) -> str:
    if not s:
        return ""
    try:
        return str(int(float(s)))
    except (TypeError, ValueError):
        return s


def _is_zero_amount(s: str) -> bool:
    """实际合同额是否「就是 0」：只认能解析成数字且 == 0 的；空串 / 「无」/ 解析不了都不算。"""
    s = str(s or "").strip()
    if not s:
        return False
    try:
        return float(s) == 0.0
    except (TypeError, ValueError):
        return False


def _read_source(src: Path) -> list[list[str]]:
    raw = src.read_bytes()
    fmt = sniff_format(raw, src.name)
    if fmt in ("xlsx", "ooxml"):                 # ⚠️ sniff_format 对 .xlsx 返回 "ooxml"
        sheets = xlsx_sheets(raw)
        if not sheets:
            raise SystemExit(f"[ERR] 源表无可读工作表：{src}")
        return sheets[0][1]
    text, _enc = decode_text(raw)
    return text_rows(text)


def build(src: Path, out: Path) -> dict:
    """从源表抽取 15 列 → 写快照 CSV。返回统计信息（供 CLI/接口报告）。"""
    rows = _read_source(src)
    # 定位表头行：含「项目名称」且同时含「开票笔数」的一行（避开标题/口径说明行）
    hidx, header, alias = -1, None, {}
    for i, r in enumerate(rows):
        keys = [_hkey(c) for c in r]
        if "项目名称" in keys and "开票笔数" in keys:
            hidx, header = i, r
            break
    if hidx < 0:
        raise SystemExit(f"[ERR] 源表未找到含「项目名称/开票笔数」的表头行：{src}")
    # 建列名 → 源列位置（精确→归一化两级匹配）
    for want in QUEUE_COLS:
        pos = -1
        for j, c in enumerate(header):                      # 精确优先
            if str(c or "").strip() == want:
                pos = j
                break
        if pos < 0:
            wk = _hkey(want)
            for j, c in enumerate(header):
                if _hkey(c) == wk:
                    pos = j
                    break
        alias[want] = pos

    recs: list[dict] = []
    for r in rows[hidx + 1:]:
        if not r or not str(r[0] if r else "").strip() and not str(_cell(r, alias, "项目名称")).strip():
            continue
        name = _clean(_cell(r, alias, "项目名称"))
        if not name:
            continue
        rec: dict[str, str] = {}
        for col in QUEUE_COLS:
            v = _clean(_cell(r, alias, col))
            if col in _AMOUNT_COLS:
                v = _fmt_amount(v)
            elif col in _RATE_COLS:
                v = _fmt_rate(v)
            elif col in _INT_COLS:
                v = _fmt_int(v)
            rec[col] = v
        # 2026-10-16 用户口径：「实际金额为 0 的表格，正常导入，但金额类列都为 0 再导入」——
        #   实际合同额 = 0 的行（当前 3 行），8 个金额/比率/笔数列一律按 0 落快照：
        #   源表这些格是拿 0 当分母的公式产物（#DIV/0!、负的未收款），不是可核对的真实数字。
        if _is_zero_amount(rec["实际合同额（依据实际投资额）"]):
            for col in _AMOUNT_COLS:
                rec[col] = "0.00"
            for col in _RATE_COLS:
                rec[col] = "0.000000"
            for col in _INT_COLS:
                rec[col] = "0"
        recs.append(rec)

    out.parent.mkdir(parents=True, exist_ok=True)
    # ⚠️ 2026-10-15 全量自检修复：只保护了「源表不存在」，没保护「源表在但没数据」——
    # 源表只剩表头时会解析出 0 行并**静默覆盖**已有快照（240 行 → 0 行）。现在拒绝写 0 行。
    if not recs:
        raise SystemExit(
            f"[ERR] 源表未解析出任何数据行（只有表头？）：{src} —— "
            f"已保留原快照不覆盖（绝不静默清空 {out}）")
    # 原子写 + 台账写锁：与网页端「刷新/按源表重建」并发时，读者不会拿到半截快照
    # （2026-10-15 全量自检：台账侧同类缺陷已导致丢行，快照一并按同一原语落盘）
    from ledger import ledger_write_lock, write_csv_atomic
    with ledger_write_lock(out.parent):
        write_csv_atomic(out, QUEUE_COLS, recs)
    missing = [c for c in QUEUE_COLS if alias.get(c, -1) < 0]
    return {"ok": True, "out": str(out), "rows": len(recs),
            "source": str(src), "missing_cols": missing}


def _cell(row: list, alias: dict, col: str):
    i = alias.get(col, -1)
    return row[i] if 0 <= i < len(row) else ""


def load_queue(path: Path | None = None) -> dict:
    """读快照 → {columns, rows, updated_at}；文件缺失时返回空表（前端渲染空态）。"""
    p = Path(path) if path else OUT_PATH
    if not p.exists():
        return {"columns": QUEUE_COLS, "rows": [], "updated_at": "", "exists": False}
    import datetime as _dt
    with p.open("r", encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        cols = rd.fieldnames or QUEUE_COLS
        data = [[(r.get(c) or "") for c in cols] for r in rd]
    ts = _dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
    return {"columns": cols, "rows": data, "updated_at": ts, "exists": True}


if __name__ == "__main__":
    args = sys.argv[1:]
    src = Path(args[0]) if args else resolve_source()
    out = Path(args[1]) if len(args) > 1 else OUT_PATH
    if not src.exists():
        raise SystemExit(f"[ERR] 源表不存在：{src}\n"
                         f"      请把「{SRC_NAME}」放到项目外层目录（期望路径：{source_hint()}）；"
                         f"若要放别处，用环境变量 HTCS_SOURCE_XLSX 指定完整路径。")
    info = build(src, out)
    print(f"[OK] 已生成催收队列快照：{info['out']}（{info['rows']} 行）")
    if info["missing_cols"]:
        print(f"[WARN] 源表缺少列（已留空）：{'、'.join(info['missing_cols'])}")
