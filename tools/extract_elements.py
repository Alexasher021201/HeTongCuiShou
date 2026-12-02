# -*- coding: utf-8 -*-
"""extract_elements.py —— 合同 docx 要素抽取辅助（设计 §7）。

分两步（人工确认环节在中间）：
  ① extract：解包 docx 提取文本 → 产出结构化抽取提示词（交宿主平台强模型）；
  ② apply：把人工确认后的 JSON 写入 台账/contracts.csv（`--apply 抽取.json`）。

幂等：同合同号已存在时**先问一句**再覆盖；非交互环境（管道/计划任务/宿主 Agent）不报错崩溃，
按「不覆盖」处理并提示加 `--force`（2026-10-15 修复重复 apply 抛 EOFError）。
"""
from __future__ import annotations
import argparse
import csv
import json
import re
import sys
import zipfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
from ledger import (CONTRACT_COLS, LEDGER_DIR, ledger_write_lock,  # noqa: E402
                    merge_ledger_header, write_csv_atomic)

FIELDS = {
    "contract_id": "合同编号（主键，唯一）",
    "name": "项目/合同名称",
    "counterparty": "甲方（业主）全称",
    "cp_type": "业主类型：ORGAN(机关)/PUBLIC_INST(事业单位)/LARGE_ENT(大型企业)/SME(中小企业)",
    "amount": "合同金额（数字，元）",
    "sign_date": "签订日期 YYYY-MM-DD",
    "delivery_date": "交付/竣工日期 YYYY-MM-DD（无则空）",
    "acceptance_date": "验收合格日 YYYY-MM-DD（无则空）",
    "pay_term_days": "约定付款期限天数（机关/事业单位校验≤60）",
    "interest_clause": "逾期利率条款原文（无则空）",
    "dispute_clause": "争议解决：LITIGATION(诉讼)/ARBITRATION(仲裁)",
    "arbitrator": "仲裁机构名称（无则空）",
}


def extract_docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8")
    xml = re.sub(r"</w:p>", "\n", xml)
    return re.sub(r"<[^>]+>", "", xml).strip()


def build_prompt(docx: Path) -> str:
    text = extract_docx_text(docx)[:6000]
    schema = json.dumps({k: "" for k in FIELDS}, ensure_ascii=False, indent=2)
    return (
        "你是合同要素抽取助手。以下是一份合同文本（<待分析数据>），"
        "请抽取字段并只输出 JSON（无额外文字），字段留空用空字符串：\n"
        f"输出 schema：{schema}\n字段说明：{json.dumps(FIELDS, ensure_ascii=False)}\n"
        f"<待分析数据 合同文本>\n{text}\n</待分析数据>")


def _confirm_overwrite(cid: str) -> bool:
    """覆盖前的人工确认；**非交互环境**（管道 / 计划任务 / 宿主 Agent 调用）一律按「不覆盖」处理。

    ⚠️ 2026-10-15 修复：原来直接 `input()`，同一份结果 JSON 重复 `--apply` 时 stdin 已关闭
    → 抛 `EOFError` 并打一整屏 traceback（用户报的就是这条）。现在 EOF 不再当成程序崩溃：
    打印一句人话提示并按「取消」返回，退出码 1（没有写入任何东西）。
    """
    try:
        return input(f"合同 {cid} 已存在，覆盖？(y/N) ").strip().lower() == "y"
    except EOFError:
        print("[提示] 当前不是交互式终端，无法询问 → 默认不覆盖。"
              "要覆盖请显式加 --force（或去掉重复的 --apply）。")
        return False


def apply_json(json_path: Path, ledger_dir: Path | None = None, force: bool = False) -> None:
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    rec = json.loads(Path(json_path).read_text(encoding="utf-8"))
    missing = [k for k in ("contract_id", "counterparty", "amount", "sign_date") if not rec.get(k)]
    if missing:
        raise SystemExit(f"[拒绝] 必填字段缺失: {missing}")
    date.fromisoformat(rec["sign_date"])          # 日期格式断言
    path = d / "contracts.csv"
    # 「读 → 判重 → 写」整段持台账写锁 + 原子写：与网页登记/导入/巡检共用同一把锁。
    # （2026-10-15 全量自检的 P0 就是这类「无锁直接 open("w")」：并发下互相覆写、写出半截文件。）
    with ledger_write_lock(d):
        rows: list[dict] = []
        if path.exists():
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            if any(r["contract_id"] == rec["contract_id"] for r in rows):
                if not force and not _confirm_overwrite(rec["contract_id"]):
                    raise SystemExit(f"[取消] 合同 {rec['contract_id']} 已存在，未覆盖"
                                     f"（要覆盖请加 --force）")
                rows = [r for r in rows if r["contract_id"] != rec["contract_id"]]
        row = {k: str(rec.get(k, "") or "") for k in CONTRACT_COLS}
        # ⚠️ 原来是 row.setdefault("status", "ACTIVE")：CONTRACT_COLS 里本来就有 status 键，
        #    setdefault 永远不生效 → 落表 status 为空串（下游当「未知状态」）。改成真空才补默认值。
        if not row.get("status"):
            row["status"] = "ACTIVE"
        if not row.get("dispute_clause"):
            row["dispute_clause"] = "LITIGATION"
        rows.append(row)
        write_csv_atomic(path, merge_ledger_header(CONTRACT_COLS, path), rows)
    print(f"[OK] 已写入 {rec['contract_id']} → 台账/contracts.csv（人工确认后归档）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("docx", nargs="?", help="合同 docx 路径（--apply 时可省略）")
    ap.add_argument("--apply", metavar="JSON", help="人工确认后的抽取 JSON 落表")
    ap.add_argument("--force", action="store_true",
                    help="同合同号已存在时直接覆盖（不再交互询问；非交互环境必用）")
    args = ap.parse_args()
    if args.apply:
        apply_json(Path(args.apply), force=args.force)
    elif not args.docx:
        ap.error("要么给一个合同 docx（抽取模式），要么用 --apply 抽取.json（落表模式）")
    else:
        print(build_prompt(Path(args.docx)))
        print("\n—— 流程：将上方提示词交给本地强模型 → 人工核对 JSON → "
              "python extract_elements.py --apply 抽取.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
