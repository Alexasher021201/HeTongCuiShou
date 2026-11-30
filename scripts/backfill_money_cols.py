# -*- coding: utf-8 -*-
"""回填合同金额列：unpaid_by_invest / unpaid_by_contract / collect_rate / collect_rate_actual

背景（2026-11-16 验收发现）：这四列在导入后一直是 NULL —— 源表没有对应映射，
而 `_recalc_contract_money` 有「原值为空就跳过」的保护，于是永远补不上。
结果：页面/导出（现算）正确，但**直接查库是空的**。

口径与 `_recalc_contract_money` 完全一致：
  · paid = 非质保节点 paid_amount 之和
  · unpaid_by_invest   = amount  − paid（不小于 0）
  · unpaid_by_contract = 晨越额（amount_cy → amount_all → amount）− paid
  · collect_rate        = paid / amount（6 位小数）
  · collect_rate_actual = paid / amount
  · 基数为 0/空 → 该列留空（不编造）

用法：
    python scripts/backfill_money_cols.py            # 预览
    python scripts/backfill_money_cols.py --apply    # 写库
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import repo  # noqa: E402
import repo_db  # noqa: E402


def dec(v) -> Decimal:
    try:
        return Decimal(str(v)) if v not in (None, "") else Decimal("0")
    except Exception:
        return Decimal("0")


def main() -> int:
    apply = "--apply" in sys.argv
    if not repo.db_mode():
        print("当前是 CSV 模式，无需回填")
        return 0

    contracts = repo_db.db.rows(
        "SELECT id, contract_id, amount, amount_cy, amount_all, paid_amount, "
        "unpaid_by_invest, unpaid_by_contract, collect_rate, collect_rate_actual FROM contract")
    nodes = repo_db.db.rows(
        "SELECT contract_ref, desc_text, paid_amount FROM node")
    by_ref: dict[int, list[dict]] = {}
    for n in nodes:
        by_ref.setdefault(n["contract_ref"], []).append(n)

    plan = []
    for c in contracts:
        mine = by_ref.get(c["id"], [])
        paid = sum((dec(r["paid_amount"]) for r in mine
                    if "质保" not in str(r["desc_text"] or "")), Decimal("0"))
        row = {"paid_amount": f"{paid:.2f}"}
        base_inv = dec(c["amount"])
        if base_inv > 0:
            left = base_inv - paid
            row["unpaid_by_invest"] = f"{(left if left > 0 else Decimal('0')):.2f}"
            row["collect_rate"] = f"{paid / base_inv:.6f}"
            row["collect_rate_actual"] = f"{paid / base_inv:.6f}"
        base_cy = Decimal("0")
        for k in ("amount_cy", "amount_all", "amount"):
            base_cy = dec(c[k])
            if base_cy > 0:
                break
        if base_cy > 0:
            left2 = base_cy - paid
            row["unpaid_by_contract"] = f"{(left2 if left2 > 0 else Decimal('0')):.2f}"
        diff = {k: v for k, v in row.items() if str(c.get(k) or "") != v}
        if diff:
            plan.append((c["id"], c["contract_id"], diff))

    print(f"合同 {len(contracts)} 份，需回填 {len(plan)} 份")
    for cid, code, diff in plan[:5]:
        print(f"  {code}: " + "，".join(f"{k}={v}" for k, v in diff.items()))
    if not apply:
        print("\n（预览模式，加 --apply 写库）")
        return 0

    with repo_db.db.tx() as conn:
        cur = conn.cursor()
        for cid, _code, diff in plan:
            sets = "，".join(f"`{k}`=%s" for k in diff).replace("，", ",")
            cur.execute(f"UPDATE contract SET {sets} WHERE id=%s", (*diff.values(), cid))
    print(f"已写回 {len(plan)} 份合同")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
