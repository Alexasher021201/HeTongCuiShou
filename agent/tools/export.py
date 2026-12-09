# -*- coding: utf-8 -*-
"""导出工具（2026-12-09）

用户要的是「把这个片区的合同给我一份 xlsx」。工具产出一个**能点的下载链接**，
而不是把几万行塞回模型上下文 —— 模型念不完，用户也没法用。

链路：
    工具 export_contracts → 生成文件 → 落盘 runtime/agent_files/<token>.<ext>
    → 返回 {url: /api/agent/file?t=<token>}
    → 浏览器点一下下载（GET，走登录态）

为什么复用 `_ledger_list` 而不是自己筛：台账的筛选规则（片区精确、状态归类、
编号/名称/业主模糊、分页）只有一份实现，另写一遍必然出现「页面 116 条、导出 149 条」。

⚠️ PDF 没有做：生成 PDF 要引入渲染库（reportlab / weasyprint），与本项目
「纯标准库」的约束冲突。给的是 `html` 格式 —— 打开就能打印，浏览器「另存为 PDF」
与真 PDF 效果一致。
"""
from __future__ import annotations

import csv
import io
import secrets
import time
from pathlib import Path

from ..contract import RISK_READ
from ..registry import tool

_SCOPE_READ = "login"          # 导出是读操作，和查询同一档

# 导出列：key → 表头。表头一律用台账上的叫法，用户拿到文件对得上。
COLS: list[tuple[str, str]] = [
    ("contract_id", "合同编号"),
    ("name", "项目名称"),
    ("counterparty", "业主单位（甲方单位）"),
    ("amount", "实际合同额"),
    ("paid_amount", "已收"),
    ("unpaid", "未收"),
    ("collect_rate", "回款率"),
    ("zone", "片区"),
    ("progress", "项目进度"),
    ("overdue_status", "逾期状态"),
    ("acceptance_date", "竣工验收报告时间"),
]

_FORMATS = {
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    "csv": ("text/csv; charset=utf-8", "csv"),
    "md": ("text/markdown; charset=utf-8", "md"),
    "html": ("text/html; charset=utf-8", "html"),
}
_TTL_SEC = 2 * 3600      # 生成的导出件留 2 小时


def _files_dir() -> Path:
    from api_base import ROOT
    d = ROOT / "runtime" / "agent_files"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        import tempfile
        d = Path(tempfile.gettempdir()) / "htcs_agent_files"
        d.mkdir(parents=True, exist_ok=True)
    return d


def _gc(d: Path) -> None:
    now = time.time()
    try:
        for f in d.iterdir():
            if f.is_file() and now - f.stat().st_mtime > _TTL_SEC:
                f.unlink(missing_ok=True)
    except Exception:
        pass


def _collect(args: dict) -> tuple[list[dict], str]:
    """按台账规则把符合条件的合同全取出来（自动翻页，上限 5000 行）。"""
    from .read import _ledger_list
    base = {k: v for k, v in args.items()
            if k in ("pool", "zone", "q", "progress") and v not in (None, "")}
    out: list[dict] = []
    page = 1
    while len(out) < 5000:
        r = _ledger_list({**base, "page": page, "limit": 500})
        if not isinstance(r, dict) or not r.get("ok", True):
            break
        rows = r.get("contracts") or []
        out.extend([x for x in rows if isinstance(x, dict)])
        total = r.get("total")
        if not rows or len(rows) < 500:
            break
        if isinstance(total, int) and len(out) >= total:
            break
        page += 1
    return out, str(base.get("pool") or "ledger")


def _cell(row: dict, key: str) -> str:
    v = row.get(key)
    if v is None:
        return ""
    if key == "collect_rate":
        try:
            return f"{float(v) * 100:.2f}%"
        except Exception:
            return str(v)
    return str(v)


def _build(fmt: str, rows: list[dict], title: str) -> tuple[bytes, str]:
    """生成文件字节。返回 (bytes, 建议文件名)。"""
    head = [c[1] for c in COLS]
    body = [[_cell(r, c[0]) for c in COLS] for r in rows]

    if fmt == "xlsx":
        from xlsx_writer import build_xlsx
        data = build_xlsx(title, head, body)
        return data, f"{title}.xlsx"

    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        w.writerows(body)
        # BOM：不加的话 Excel 打开中文是乱码
        return ("\ufeff" + buf.getvalue()).encode("utf-8"), f"{title}.csv"

    if fmt == "md":
        def esc(s: str) -> str:
            return str(s).replace("|", "\\|").replace("\n", " ")
        lines = ["# " + title, "",
                 "| " + " | ".join(head) + " |",
                 "|" + "|".join(["---"] * len(head)) + "|"]
        for r in body:
            lines.append("| " + " | ".join(esc(x) for x in r) + " |")
        lines.append("")
        lines.append(f"共 {len(rows)} 行。数据源：合同催收管理系统台账。")
        return "\n".join(lines).encode("utf-8"), f"{title}.md"

    # html：可打印（浏览器另存为 PDF 与真 PDF 等价），不引渲染库
    def esc(s: str) -> str:
        return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
    th = "".join(f"<th>{esc(h)}</th>" for h in head)
    tb = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in body)
    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{esc(title)}</title>
<style>
 body{{font:13px/1.6 "Microsoft YaHei UI","PingFang SC",system-ui,sans-serif;color:#18202f;margin:24px}}
 h1{{font-size:17px;margin:0 0 4px}}
 .meta{{color:#6b7688;font-size:12px;margin-bottom:14px}}
 table{{border-collapse:collapse;width:100%;font-size:12px}}
 th,td{{border:1px solid #d9dee8;padding:6px 8px;text-align:left}}
 th{{background:#eef2f8;font-weight:600}}
 tr:nth-child(even) td{{background:#fafbfe}}
 @media print{{ body{{margin:10mm}} h1{{font-size:15px}} th{{background:#eef2f8 !important}}
   tr{{page-break-inside:avoid}} }}
</style></head><body>
<h1>{esc(title)}</h1>
<div class="meta">共 {len(rows)} 行 · 数据源：合同催收管理系统台账 · 生成于 {time.strftime('%Y-%m-%d %H:%M')}</div>
<table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table>
</body></html>"""
    return html.encode("utf-8"), f"{title}.html"


@tool(
    name="export_contracts",
    title="导出合同清单",
    desc=("把符合条件的合同导成文件并**给一个下载链接**（用户说「给我一份 xlsx / Excel / 表格」时就调它）。"
          "筛选与台账完全同一套（pool / zone / q / progress 可选），导出多少条就是台账筛出来多少条。"
          "格式：xlsx（默认，Excel 直接打开）/ csv / md / html（可打印，浏览器另存为 PDF）。"
          "⚠️ **没有 PDF**：生成 PDF 需要额外的渲染库，本项目坚持纯标准库；"
          "用户要 PDF 就用 html，告诉他打开后按 Ctrl+P 另存为 PDF。"
          "⚠️ 返回的是 url，**不要把它当数据源**；要念数字请另外查，不要念文件里的行。"
          "⚠️ 提醒用户链接 2 小时内有效，并且只有登录状态下能下载。"),
    schema={"type": "object",
            "properties": {
                "pool": {"type": "string", "description": "池 key；不传=润达池"},
                "zone": {"type": "string", "maxLength": 30,
                         "description": "片区（照抄台账写法，如 龙岗区）"},
                "q": {"type": "string", "maxLength": 60, "description": "关键字：编号/项目/业主"},
                "progress": {"type": "string", "maxLength": 20, "description": "项目进度"},
                "format": {"type": "string", "enum": ["xlsx", "csv", "md", "html"],
                           "default": "xlsx"},
                "all": {"type": "boolean", "default": False,
                        "description": "用户**明确说要整个池/全部**时才传 true"},
            },
            "required": []},
    scope=_SCOPE_READ, risk=RISK_READ, route=("GET", "/api/agent/file"),
    tags=("export",),
    # 注意：pool **不算条件** —— 它几乎总会被填（默认润达池），拿它当条件等于没拦。
    precheck=lambda a: ("" if (a.get("zone") or a.get("q") or a.get("progress")
                              or a.get("all")) else
                        "没有任何筛选条件，等于导整个池（250 份左右）。"
                        "先问用户要看哪个池/片区，或让用户明确说\"全部导出\"，"
                        "确认后把 all 传 true 再调。"),
)
def _export_contracts(args: dict) -> dict:
    fmt = str(args.get("format") or "xlsx").lower()
    if fmt not in _FORMATS:
        return {"ok": False, "error": f"不支持的格式：{fmt}（可选 xlsx / csv / md / html）"}
    rows, pool = _collect(args)
    if not rows:
        return {"ok": False,
                "error": ("这个范围里没有合同可导。检查一下片区名是否和台账一致"
                          "（台账写作「龙岗区」，不是「龙岗片区」），或换一个池。")}
    from api_base import _pool_label
    try:
        pname = _pool_label(pool)
    except Exception:
        pname = pool          # 拿不到名字就用 key，不许编一个名字
    bits = [pname]
    if args.get("zone"):
        bits.append(str(args["zone"]))
    if args.get("progress"):
        bits.append(str(args["progress"]))
    if args.get("q"):
        bits.append(str(args["q"]))
    title = "合同清单_" + "_".join(bits)

    data, filename = _build(fmt, rows, title)
    d = _files_dir()
    _gc(d)
    token = secrets.token_hex(12)
    ext = _FORMATS[fmt][1]
    (d / f"{token}.{ext}").write_bytes(data)
    (d / f"{token}.name").write_text(filename, encoding="utf-8")
    return {"ok": True, "format": fmt, "rows": len(rows), "filename": filename,
            "bytes": len(data), "url": f"/api/agent/file?t={token}",
            "note": f"共 {len(rows)} 条；链接 2 小时内有效，需登录后下载。"
                    + ("打开后按 Ctrl+P 可另存为 PDF。" if fmt == "html" else "")}


def api_agent_file(q: dict) -> dict:
    """GET /api/agent/file?t=<token> —— 把生成好的导出件发回去。

    只认 12 字节十六进制 token，不拼任何用户输入到路径（防目录穿越）。
    """
    tok = str((q or {}).get("t") or "").strip().lower()
    if not tok or any(c not in "0123456789abcdef" for c in tok) or len(tok) > 32:
        return {"ok": False, "error": "链接无效"}
    d = _files_dir()
    hits = sorted(d.glob(tok + ".*"))
    if not hits:
        return {"ok": False, "error": "文件不存在或已过期（导出件只保留 2 小时）"}
    path = next((h for h in hits if h.suffix != ".name"), None)
    if path is None or not path.is_file():
        return {"ok": False, "error": "文件不存在或已过期"}
    name = "导出文件" + path.suffix
    nm = path.with_suffix(".name")
    if nm.is_file():
        try:
            name = nm.read_text(encoding="utf-8").strip() or name
        except Exception:
            pass
    ctype = next((v[0] for k, v in _FORMATS.items() if v[1] == path.suffix.lstrip(".")),
                 "application/octet-stream")
    return {"__file": path.read_bytes(), "filename": name, "ctype": ctype}
