# -*- coding: utf-8 -*-
"""append_action.py —— 追加催收动作流水（设计 §4.2/§8.2）。
action_id = sha1(合同号|节点|日期|类型)[:8]；同一四元组再追加时顺延 -2、-3 …（保证唯一）。
2026-10-19 第三十一轮用户口径：**同一个合同同一个动作允许多次上传**（如同日多次催告），
不再按四元组去重。Agent 唯一台账写入口（contracts/receivables 对 Agent 只读）。
"""
from __future__ import annotations
import argparse
import csv
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ledger import (ACTION_COLS, LEDGER_DIR, ActionRecord, ledger_write_lock,  # noqa: E402
                    sha1_key, write_csv_atomic)


class DuplicateActionError(Exception):
    pass


# 动作类型白名单：与 web/index.html 的下拉选项、SOP 四层动作一一对应。
# 2026-10-15 全量自检：原来此处**不校验**，`--type NOT_A_TYPE` 也能 rc=0 落库，
# 会让 patrol 的「已完成动作类型」永远匹配不上（等于留痕无效）。
ACTION_TYPES = (
    "DEMAND_LETTER", "INVOICE", "VISIT", "LAWYER_LETTER", "INSTALLMENT_AGREEMENT",
    "COMPLAINT_MIIT", "COMPLAINT_12345", "SUPERVISOR_LETTER", "DC_TOUSU",
    "PAYMENT_ORDER", "PRESERVATION", "LAWSUIT", "ARBITRATION", "FACTORING",
    "RECONCILIATION", "PARTIAL_PAYMENT", "DEBTOR_REFUSAL_STATED",
)


def append_action(record: ActionRecord, ledger_dir: Path | None = None) -> str:
    """追加一条动作流水，返回其**唯一** action_id。

    唯一化规则（2026-10-19 第三十一轮用户口径：「同一个合同同一个动作多次上传」）：
    基础键 `base = sha1(合同号|节点|日期|类型)[:8]` 仍是首条的 id；**同一四元组再次追加**
    时自动顺延 `-2`、`-3` …（在已用 id 里找第一个空位），因此同日同类型可连记多条而互不冲突。
    旧数据（单条）id 不变 —— base 未被占用时仍然等于 base，向后兼容。

    ⚠️ 「找空位 + 写入」必须是**一段**原子操作：两个并发请求若各自算 id 再写，会双双落到
    同一空位；同时整段要持台账写锁，避免与网页登记/导入/巡检互相覆写。类型白名单同在这里兜一层。"""
    if record.action_type not in ACTION_TYPES:
        raise ValueError(f"未知动作类型：{record.action_type}（可选：{'、'.join(ACTION_TYPES)}）")
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    path = d / "actions.csv"
    base = sha1_key(record.contract_id, record.node_id,
                    record.plan_date.isoformat(), record.action_type)
    with ledger_write_lock(d):
        # 2026-10-29 数据层迁移：走 repo（MySQL 开关生效时读库），
        # 原来直连 CSV 会绕过 repo → 写进文件、库里 0 行（实测踩过）。
        import repo
        rows: list[dict] = repo.read_table(path, unscope=True)
        used = {str(r.get("action_id", "")).strip() for r in rows}
        aid, seq = base, 2
        while aid in used:                      # base 被占 → base-2、base-3 …（同日同类型连记）
            aid = f"{base}-{seq}"
            seq += 1
        record.action_id = aid
        rows.append({
            "action_id": aid, "contract_id": record.contract_id, "node_id": record.node_id,
            "action_type": record.action_type, "plan_date": record.plan_date.isoformat(),
            "done_date": record.done_date.isoformat() if record.done_date else "",
            "executor": record.executor,
            "statute_interrupt": "true" if record.statute_interrupt else "false",
            "confirmed_by": record.confirmed_by or "", "note": record.note,
            "attachment": getattr(record, "attachment", "") or "",
            # 2026-11-20：带上合同主键。不带的话存储层会按编号找合同，而编号允许重复
            # （两池各一份、跨企业同编号），会静默挂到另一份合同上。
            "contract_ref": int(getattr(record, "contract_ref", 0) or 0),
        })
        repo.write_csv(path, ACTION_COLS, rows)
    return aid


def main() -> int:
    ap = argparse.ArgumentParser(description="追加动作流水（同一合同同一动作可多次上传，id 自动顺延）")
    ap.add_argument("--contract", required=True)
    ap.add_argument("--node", default="")
    ap.add_argument("--type", required=True, choices=ACTION_TYPES,
                    help="动作类型（白名单，见 ACTION_TYPES）")
    ap.add_argument("--plan-date", type=date.fromisoformat, default=date.today())
    ap.add_argument("--done-date", type=date.fromisoformat, default=None)
    ap.add_argument("--executor", default="HUMAN", choices=["HUMAN", "AGENT_DRAFT"])
    ap.add_argument("--interrupt", action="store_true", help="构成时效中断")
    ap.add_argument("--confirmed-by", default=None, help="回执凭证：EMS单号/平台登记号/案号")
    ap.add_argument("--note", default="")
    args = ap.parse_args()
    rec = ActionRecord(action_id="", contract_id=args.contract, node_id=args.node,
                       action_type=args.type, plan_date=args.plan_date,
                       done_date=args.done_date, executor=args.executor,
                       statute_interrupt=args.interrupt, confirmed_by=args.confirmed_by,
                       note=args.note)
    try:
        aid = append_action(rec)
    except DuplicateActionError as e:
        print(f"[拒绝] {e}")
        return 1
    print(f"[OK] action_id={aid} 已追加到 台账/actions.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
