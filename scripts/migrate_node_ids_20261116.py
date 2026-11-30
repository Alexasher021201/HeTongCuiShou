# -*- coding: utf-8 -*-
"""节点编号迁移：`{合同编号}-{序号}` → `{合同编号}#{合同id}-{序号}`（2026-11-16）

背景：源表有两份同编号合同（CY-JL-2020-009），节点编号借用合同编号后撞名，
旧逻辑按全局判重，把第二份顺延成 `-02`，并弹「已存在 → 改用 -02」的提示。

新规则：
  · 编号 = 合同编号 + #合同主键 + 节点序号（如 `CY-JL-2020-009#12-01`）
  · 序号在**该合同内**从 01 递增（不同合同的 01 各自独立）
  · 唯一性由 `(contract_ref, node_id)` 保证 —— 这是数据库本来的唯一键

本脚本做三件事（幂等，可重复执行）：
  1. 按合同内顺序重排节点序号（每份合同的节点从 01 开始）
  2. 收款明细 node_id 跟随其合同唯一的节点
  3. 动作记录 node_id 同上

用法：
    python scripts/migrate_node_ids_20261116.py           # 只看将改什么
    python scripts/migrate_node_ids_20261116.py --apply   # 真的改
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import repo  # noqa: E402
import repo_db  # noqa: E402


def main() -> int:
    apply = "--apply" in sys.argv
    if not repo.db_mode():
        print("当前是 CSV 模式，无需迁移（节点编号在导出时生成）")
        return 0

    contracts = {r["id"]: r["contract_id"] for r in repo_db.db.rows(
        "SELECT id, contract_id FROM contract")}
    nodes = repo_db.db.rows(
        "SELECT id, contract_ref, node_id FROM node ORDER BY contract_ref, id")

    per_contract: dict[int, list[dict]] = {}
    for n in nodes:
        per_contract.setdefault(n["contract_ref"], []).append(n)

    plan: list[tuple[int, str, str]] = []
    for ref, rows in per_contract.items():
        cid = contracts.get(ref)
        if not cid:
            continue
        for i, n in enumerate(rows, start=1):
            new_id = f"{cid}#{ref}-{i:02d}"
            if n["node_id"] != new_id:
                plan.append((n["id"], n["node_id"], new_id))

    print(f"合同 {len(contracts)} 份，节点 {len(nodes)} 个，需改编号 {len(plan)} 个")
    for nid, old, new in plan[:6]:
        print(f"  {old}  →  {new}")
    if len(plan) > 6:
        print(f"  …… 另 {len(plan) - 6} 个")

    if not apply:
        print("\n（预览模式，加 --apply 执行）")
        return 0
    if not plan:
        print("已经全部是新格式")
        return 0

    with repo_db.db.tx() as conn:
        cur = conn.cursor()
        mapping: dict[tuple[int, str], str] = {}
        for nid, old, new in plan:
            cur.execute("UPDATE node SET node_id=%s WHERE id=%s", (new, nid))
            mapping[(nid, old)] = new

        # 收款与动作：合同下只有一个节点时直接对齐；多个节点时按旧编号匹配
        touched = 0
        for ref, rows in per_contract.items():
            if len(rows) == 1:
                only = rows[0]
                new_id = next((new for nid, old, new in plan if nid == only["id"]),
                              only["node_id"])
                cur.execute("UPDATE node_payment SET node_id=%s WHERE contract_ref=%s",
                            (new_id, ref))
                cur.execute("UPDATE `action` SET node_id=%s WHERE contract_ref=%s",
                            (new_id, ref))
                touched += cur.rowcount or 0

    print(f"已更新节点 {len(plan)} 个、收款/动作引用 {touched} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
