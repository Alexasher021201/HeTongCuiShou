# -*- coding: utf-8 -*-
"""把 台账/库/<库名>/ 下的 CSV 灌进 MySQL（2026-10-30）

背景：用户先在 CSV 模式导入了一批数据（01 项目主档 / 02 合同明细 / 03 开票回款流水），
后来数据层强制切到 MySQL，那些数据留在 CSV 里读不出来。
这个脚本把它们搬进库，省得重新导一遍 Excel。

用法（先设好 HTCC_DB_* 环境变量）：
    python tools/migrate_csv_to_mysql.py            # 预演，只统计
    python tools/migrate_csv_to_mysql.py --apply    # 真写

⚠️ 2026-10-30 的一次性迁移，**已经执行完**（数据在 MySQL 里）。
   2026-12-03 从 `归档/旧脚本/` 移到 tools，与其他 migrate_* 放一起，仅作历史参考。
"""
from __future__ import annotations

import csv
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

import db  # noqa: E402
import repo_db  # noqa: E402

LIB_ROOT = ROOT / "台账" / "库"


def read_csv(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with open(p, encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f) if any(str(v or "").strip() for v in r.values())]


def main() -> int:
    apply = "--apply" in sys.argv
    if not db.enabled():
        print("❌ 当前是 CSV 模式（HTCC_DB=csv），本脚本要把 CSV 写进库，请先切回 MySQL")
        return 1
    if not LIB_ROOT.is_dir():
        print("没有 台账/库 目录")
        return 0

    plan = []
    for d in sorted(LIB_ROOT.iterdir()):
        if not d.is_dir():
            continue
        cs = read_csv(d / "contracts.csv")
        ns = read_csv(d / "receivables.csv")
        if not cs and not ns:
            print(f"  跳过空库：{d.name}")
            continue
        plan.append((d, cs, ns))
        print(f"  {d.name}: 合同 {len(cs)} 条，节点 {len(ns)} 条")

    if not plan:
        print("没有可迁移的数据")
        return 0
    total_c = sum(len(x[1]) for x in plan)
    total_n = sum(len(x[2]) for x in plan)
    print(f"\n合计：合同 {total_c} 条，节点 {total_n} 条")

    if not apply:
        print("\n（预演，没有写库。加 --apply 才真的写）")
        return 0

    for d, cs, ns in plan:
        if cs:
            repo_db.write(d / "contracts.csv", "contracts", cs)
        if ns:
            repo_db.write(d / "receivables.csv", "receivables", ns)
        print(f"  ✅ 已写入 {d.name}")

    print(f"\n完成。库里现在是：")
    for t, label in (("lib", "库"), ("contract", "合同"), ("node", "节点")):
        n = db.scalar(f"SELECT COUNT(*) FROM {t}", default=0)
        print(f"  {label} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
