# -*- coding: utf-8 -*-
"""孤儿附件检测（2026-10-30）

背景：COS 密钥**没有删除权限**，删凭证时只能删记录，桶里的对象留着。
这个脚本每周跑一次，列出「桶里有、库里没有」的文件，人工去控制台删。

用法：
    python scripts/check_orphans.py            # 列出孤儿文件
    python scripts/check_orphans.py --csv out.csv   # 同时导出 CSV 清单

判据：COX 对象键 `<PREFIX>/<合同>/<文件>` ←→ 数据库里
      · actions.attachment
      · node.paid_attachment
      两者都查不到 → 孤儿。

⚠️ 只读：只发 List 请求 + 查库，不写、不删任何东西。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import attach_store as A  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def db_attachments() -> set[str]:
    """从库里收集所有已登记的附件键（COS 键形式）。

    2026-11-18：删掉原来的"CSV 模式就读台账目录"分支 —— 数据只在 MySQL，
    那段代码既不会执行，又会让人以为还存在文件模式。
    """
    import db
    keys: set[str] = set()
    rows = db.rows("SELECT c.contract_id, c.company_id, a.attachment FROM action a "
                   "JOIN contract c ON c.id=a.contract_ref "
                   "WHERE a.attachment IS NOT NULL AND a.attachment <> ''")
    for r in rows:
        for f in str(r["attachment"] or "").split(";"):
            if f.strip():
                keys.add(A.key_of(r["contract_id"], f.strip(), str(r.get("company_id") or "")))
    rows = db.rows("SELECT c.contract_id, c.company_id, n.paid_attachment FROM node n "
                   "JOIN contract c ON c.id=n.contract_ref "
                   "WHERE n.paid_attachment IS NOT NULL AND n.paid_attachment <> ''")
    for r in rows:
        for f in str(r["paid_attachment"] or "").split(";"):
            if f.strip():
                keys.add(A.key_of(r["contract_id"], f.strip(), str(r.get("company_id") or "")))
    return keys


def main() -> int:
    if not A.enabled():
        print("❌ COS 未配置，无法检测（需要 HTCS_COS_* 环境变量）")
        return 1

    objs = A.list_objects()
    known = db_attachments()
    orphans = [o for o in objs if o["key"] not in known]
    missing = sorted(k for k in known if k not in {o["key"] for o in objs})

    print(f"COS 对象 {len(objs)} 个 | 库内已登记 {len(known)} 个")
    print(f"孤儿文件（桶里有、库里没有）：{len(orphans)} 个")
    total = 0
    for o in orphans:
        total += o["size"]
        print(f"  {o['key']}  ({o['size']} 字节)")
    if orphans:
        print(f"  合计可释放 {total/1024:.1f} KB")
        print("  → 请在 COS 控制台按上面的键逐个删除")

    if missing:
        print(f"\n⚠ 反方向异常：库里有登记、桶里没有 {len(missing)} 个（说明文件丢了）")
        for k in missing:
            print(f"  {k}")

    csv_arg = None
    for i, a in enumerate(sys.argv):
        if a == "--csv" and i + 1 < len(sys.argv):
            csv_arg = sys.argv[i + 1]
    if csv_arg and orphans:
        with open(csv_arg, "w", encoding="utf-8-sig", newline="") as f:
            import csv as _csv
            w = _csv.writer(f)
            w.writerow(["对象键", "字节"])
            for o in orphans:
                w.writerow([o["key"], o["size"]])
        print(f"\n清单已导出：{csv_arg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
