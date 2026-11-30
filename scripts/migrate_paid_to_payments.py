# -*- coding: utf-8 -*-
"""把导入时带进来的「已回款」转成收款明细（结转）。

背景：新模型规定 node.paid_amount = SUM(node_payment)，但旧的导入表把已回款直接写进
node.paid_amount、明细表是空的。若不做结转，下一次「确认收款」重算时，
导入的已回款会被冲成"只剩新加那一笔"。

做法：为每个 paid_amount<>0 但还没有明细的节点，补一条「导入结转」记录，
金额＝原 paid_amount，日期＝今天，备注写明来源。转完 paid_amount 不变。

用法：
    python scripts/migrate_paid_to_payments.py           # dry-run
    python scripts/migrate_paid_to_payments.py --yes     # 执行
"""
import os
import re
import sys

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = open(os.path.join(ROOT, "启动合同管理系统.bat"), "rb").read().decode("gbk", "ignore")
ENV = {}
for _m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", RAW, re.M):
    ENV[_m.group(1)] = _m.group(2).strip()

YES = "--yes" in sys.argv

c = pymysql.connect(host=ENV.get("HTCS_DB_HOST", "127.0.0.1"),
                    port=int(ENV.get("HTCS_DB_PORT", "3317")),
                    user=ENV.get("HTCS_DB_USER", "htcs"),
                    password=ENV.get("HTCS_DB_PASSWORD", ""),
                    database=ENV.get("HTCS_DB_NAME", "htcs"),
                    charset="utf8mb4", autocommit=True)
cur = c.cursor()

cur.execute("""
    SELECT n.contract_ref, n.node_id, n.desc_text, n.paid_amount,
           (SELECT COUNT(*) FROM node_payment p
             WHERE p.contract_ref=n.contract_ref AND p.node_id=n.node_id) AS pays
      FROM node n
     WHERE n.paid_amount IS NOT NULL AND n.paid_amount <> 0
     ORDER BY n.contract_ref, n.node_id
""")
rows = cur.fetchall()

todo = [r for r in rows if int(r[4] or 0) == 0]
skip = [r for r in rows if int(r[4] or 0) > 0]

total_amt = sum(float(r[3]) for r in todo)
print(f"有已回款且无明细的节点：{len(todo)} 个，合计 {total_amt:,.2f}")
print(f"已有明细（跳过，避免重复结转）：{len(skip)} 个")

if todo:
    print("\n前 10 条预览：")
    for r in todo[:10]:
        print(f"  {r[0]:>5} {r[1]:<26} {str(r[2] or ''):<10} ¥{float(r[3]):,.2f}")

if not YES:
    print("\n（dry-run）确认后加 --yes 执行。")
    c.close()
    sys.exit(0)

if not todo:
    print("\n没有需要结转的记录。")
    c.close()
    sys.exit(0)

print("\n开始结转…")
cur.execute("SET FOREIGN_KEY_CHECKS=0")
try:
    cur.executemany(
        "INSERT INTO node_payment (contract_ref, node_id, amount, paid_date, note, created_by) "
        "VALUES (%s,%s,%s,CURDATE(),%s,%s)",
        [(r[0], r[1], r[3], "导入结转（原表已回款）", "system") for r in todo])
finally:
    cur.execute("SET FOREIGN_KEY_CHECKS=1")

# 校对：明细合计应等于原 paid_amount
cur.execute("""
    SELECT COUNT(*) FROM node n
     WHERE n.paid_amount IS NOT NULL AND n.paid_amount <> 0
       AND ABS(n.paid_amount - (SELECT COALESCE(SUM(p.amount),0) FROM node_payment p
                                 WHERE p.contract_ref=n.contract_ref AND p.node_id=n.node_id)) > 0.005
""")
bad = cur.fetchone()[0]
cur.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM node_payment")
n_pay, sum_pay = cur.fetchone()
print(f"  已插入 {len(todo)} 条明细；现在明细共 {n_pay} 条，合计 {float(sum_pay):,.2f}")
print(f"  与节点 paid_amount 不一致的节点：{bad} 个（应为 0）")
c.close()
print("\n✅ 结转完成。")
