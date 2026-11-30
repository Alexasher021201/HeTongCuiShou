# -*- coding: utf-8 -*-
"""export_context_slice.py —— 确定性序列化台账切片（设计 §4.3/§8.2）。
固定字段序 / ISO 日期 / 两位小数金额 / 记录按日期序——保前缀缓存命中。
输出直接嵌入 Agent 上下文尾部。
"""
from __future__ import annotations
import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ledger import (Ledger, load_ledger, node_is_overdue, node_overdue_days, node_status,
                    overdue_days_text, resolve_due_date)


def _d2(x) -> str:
    from decimal import Decimal
    return f"{Decimal(x).quantize(Decimal('0.01'))}"


def export_context_slice(contract_id: str, led: Ledger, today: date | None = None,
                         summary: dict | None = None, ref: int = 0) -> str:
    """一份合同的台账切片（喂给 AI 的原文）。

    `summary`（可选）= 合同级口径 `{status, days, unpaid}`，由 server 用 `_overdue_status`
    算好传进来。**为什么必须由外面传**：合同级逾期天数（满两年按届满日算）住在 server，
    这里再实现一遍就是第 4 份算法 —— 2026-11-26 之前正是这样，导致 AI 说「逾期 762 天」、
    页面写「逾期 32 天」。不传时（命令行单独跑）不输出该行，节点明细照旧。

    `ref`（可选）= 合同内部主键。两池同编号时按编号取会拿到另一份，喂错合同的上下文，
    所以 server 调用时一律带上；不传则回落按编号。
    """
    today = today or date.today()
    c = (led.contract_by_id(ref) if ref else None) or led.contract(contract_id)
    lines = ["<待分析数据 台账切片>",
             f"contract_id: {c.contract_id}",
             f"name: {c.name}",
             f"counterparty: {c.counterparty}",
             f"cp_type: {c.cp_type}",
             f"amount: {_d2(c.amount)}",
             f"sign_date: {c.sign_date.isoformat() if c.sign_date else ''}",
             f"delivery_date: {c.delivery_date.isoformat() if c.delivery_date else ''}",
             f"acceptance_date: {c.acceptance_date.isoformat() if c.acceptance_date else ''}",
             f"pay_term_days: {c.pay_term_days if c.pay_term_days is not None else ''}",
             f"interest_clause: {c.interest_clause or ''}",
             f"dispute_clause: {c.dispute_clause}",
             f"arbitrator: {c.arbitrator or ''}",
             f"status: {c.status}",
             f"progress: {getattr(c, 'progress', '') or '未登记'}（项目现实进度）"]
    if summary:
        _d = summary.get("days")
        lines.append(f"合同级逾期状态: {summary.get('status') or ''}"
                     f" | 逾期 {'' if _d is None else _d} 天"
                     f"（满两年按竣工日+2 年届满日起算；与页面/台账同一口径）"
                     f" | 合同未付 {summary.get('unpaid') or ''}")
    lines += ["", "[应收节点]（下面每行是**节点级**天数：自该节点应付日/竣工日起算）"]
    # 2026-11-26：按**内部主键**取节点与动作 —— 两池同编号时按编号会把两份合同的
    # 节点/催收流水一起塞进模型上下文（实测 id8 与 id508 同编号，切片里出现两套节点）。
    _ref = int(getattr(c, "id", 0) or 0)
    _nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(contract_id)
    for n in sorted(_nodes, key=lambda x: (x.due_date or date.max, x.node_id)):
        eff = resolve_due_date(n, c)                # 无应付日时按项目现实进度兜底
        od_text = overdue_days_text(n, c, today)    # 2026-10-16：已竣工无验收日 → 「天数不详」
        tail = ""
        if node_is_overdue(n, c, today):
            # 与 patrol.py / 文书同一口径：有日期显示 N 天，无日期显示「天数不详」
            tail = (f" | 节点逾期 {od_text} 天" if eff is not None
                    else f" | 节点逾期（天数不详：未登记竣工验收报告时间）")
        lines.append(
            f"  {n.node_id} | {n.desc} | 应付 {_d2(n.amount)} | 到期 "
            f"{n.due_date.isoformat() if n.due_date else '未定'} | 已付 {_d2(n.paid_amount)} | "
            # 2026-11-27：状态现算（与下一行的逾期天数同一判据）。原来写 `n.status` 是库里的
            # 落库值，只有巡检会刷新 → 会出现「状态 NOT_DUE | 节点逾期 36 天」这种自相矛盾的行。
            f"未付 {_d2(n.unpaid)} | 状态 {node_status(n, c, today)}" + tail)
    lines += ["", "[动作流水]（append-only）"]
    _acts = led.actions_of_ref(_ref) if _ref else led.actions_of(contract_id)
    for a in sorted(_acts, key=lambda x: (x.plan_date, x.action_id)):
        lines.append(
            f"  {a.plan_date.isoformat()} {a.action_type} done={a.done_date.isoformat() if a.done_date else '-'} "
            f"executor={a.executor} interrupt={a.interrupt_effective} "
            f"confirmed_by={a.confirmed_by or '-'} | {a.note}")
    lines.append("</待分析数据 台账切片>")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--contract", required=True)
    args = ap.parse_args()
    led = load_ledger()
    print(export_context_slice(args.contract, led))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
