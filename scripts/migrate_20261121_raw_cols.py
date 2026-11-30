# -*- coding: utf-8 -*-
"""2026-11-21：给 contract 补「原文列」—— 让结构化字段也能填文字（如「待定」）。

要解决的事（用户 2026-11-21）：一格里想填数字也想填文字，「待定」「按实际结算」
这类值要能存、能显示、能筛出来，只是不参与合计与联动。

做法是原文与数值**双轨**：
    amount_raw        存用户/源表原文（可以任意文字）
    amount            只存能解析出来的数值（解析不出就是 NULL）
    计算一律只读数值列 → 文字格自然不进合计；显示走「数值 or 原文」回落。

本次新增 8 列（`sign_date_raw` / `acceptance_date_raw` 早就建了，只是写端一直没接，
这次一并接上，不用再加）：
    amount_raw, amount_orig_raw, amount_all_raw, amount_cy_raw, paid_amount_raw,
    delivery_date_raw, last_invoice_date_raw, pay_term_days_raw

只加「用户会手填」的列；unpaid_* / collect_rate* / invoice_count 是系统算出来的，
不开放手填，也就不需要原文列。

用法：
    python scripts/migrate_20261121_raw_cols.py                 # dry-run
    python scripts/migrate_20261121_raw_cols.py --yes           # 执行（默认库 htcs）
    python scripts/migrate_20261121_raw_cols.py --yes --db htcs_t
    python scripts/migrate_20261121_raw_cols.py --yes --root    # 用 root（跨库 / 测试库）

幂等：逐列查 information_schema，已存在跳过；不动任何数据。
"""
import os
import re
import sys

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 本地跑从启动脚本取连接参数；容器内由环境变量提供（没有 .bat 就留空）
try:
    RAW = open(os.path.join(ROOT, "启动合同管理系统.bat"), "rb").read().decode("gbk", "ignore")
except OSError:
    RAW = ""
ENV = {}
for _m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", RAW, re.M):
    ENV[_m.group(1)] = _m.group(2).strip()


def _cfg(key: str, default: str) -> str:
    """环境变量优先（容器内只有它），否则用启动脚本里的值。"""
    v = os.environ.get(key)
    return v if v not in (None, "") else ENV.get(key, default)


YES = "--yes" in sys.argv
DB_NAME = _cfg("HTCS_DB_NAME", "htcs")
if "--db" in sys.argv:
    DB_NAME = sys.argv[sys.argv.index("--db") + 1]

# (列名, 类型, 注释, 放在哪列之后)
COLS = [
    ("amount_raw", "VARCHAR(64) NOT NULL DEFAULT ''",
     "合同金额原文：可填「待定」等文字；数值列只存解析结果", "amount"),
    ("amount_orig_raw", "VARCHAR(64) NOT NULL DEFAULT ''",
     "原合同额原文", "amount_orig"),
    ("amount_all_raw", "VARCHAR(64) NOT NULL DEFAULT ''",
     "合同总额原文", "amount_all"),
    ("amount_cy_raw", "VARCHAR(64) NOT NULL DEFAULT ''",
     "本年合同额原文", "amount_cy"),
    ("paid_amount_raw", "VARCHAR(64) NOT NULL DEFAULT ''",
     "已回款金额原文", "paid_amount"),
    ("delivery_date_raw", "VARCHAR(32) NOT NULL DEFAULT ''",
     "交付日期原文（「待定」等）", "delivery_date"),
    ("last_invoice_date_raw", "VARCHAR(32) NOT NULL DEFAULT ''",
     "最后一次开票时间原文", "last_invoice_date"),
    ("pay_term_days_raw", "VARCHAR(32) NOT NULL DEFAULT ''",
     "约定付款期限原文", "pay_term_days"),
]

COLSET = {c[0] for c in COLS}


def conn():
    """默认应用账号；`--root` 用 root —— 应用账号只授权自己的库（htcs_t 会 1044）。"""
    user, pwd = _cfg("HTCS_DB_USER", "htcs"), _cfg("HTCS_DB_PASSWORD", "")
    if "--root" in sys.argv:
        user = os.environ.get("HTCS_DB_ROOT_USER", "root")
        pwd = os.environ.get("MYSQL_ROOT_PASSWORD") or "htcs_root_2026"
    return pymysql.connect(host=_cfg("HTCS_DB_HOST", "127.0.0.1"),
                           port=int(_cfg("HTCS_DB_PORT", "3317")),
                           user=user, password=pwd,
                           database=DB_NAME, charset="utf8mb4", autocommit=True)


def main() -> int:
    c = conn()
    cur = c.cursor()
    print(f"目标库：{DB_NAME}  ({_cfg('HTCS_DB_HOST', '127.0.0.1')}:{_cfg('HTCS_DB_PORT', '3317')})")

    cur.execute("SELECT COUNT(*) FROM contract")
    n = cur.fetchone()[0]
    print(f"现有合同：{n} 条（本次不读写任何数据）\n")

    cur.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='contract'""", (DB_NAME,))
    have = {r[0] for r in cur.fetchall()}

    todo = [c_ for c_ in COLS if c_[0] not in have]
    skip = [c_[0] for c_ in COLS if c_[0] in have]

    print("--- 计划 ---")
    for name, typ, cmt, after in COLS:
        mark = "已存在，跳过" if name in have else f"ADD COLUMN {name} {typ}"
        print(f"  {name:<22} {mark}")
    if skip:
        print(f"\n已存在：{', '.join(skip)}")
    if not todo:
        print("\n8 列都在，无需改动。")
        c.close()
        return 0

    if not YES:
        print("\n（dry-run）加 --yes 执行。")
        c.close()
        return 0

    print("\n--- 执行 ---")
    for name, typ, cmt, after in todo:
        sql = f"ALTER TABLE contract ADD COLUMN `{name}` {typ} COMMENT %s AFTER `{after}`"
        cur.execute(sql, (cmt,))
        print(f"  ✔ {name}")

    # 列名来自本文件的常量，直接拼；避免 IN (%s,%s…) 的元组拼接出错
    _in = ",".join("'" + x + "'" for x in sorted(COLSET))
    cur.execute(f"""SELECT COLUMN_NAME, COLUMN_TYPE, COLUMN_DEFAULT FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=%s AND TABLE_NAME='contract'
                      AND COLUMN_NAME IN ({_in})""", (DB_NAME,))
    print("\n--- 核对 ---")
    for name, typ, dflt in cur.fetchall():
        print(f"  {name:<22} {typ:<14} default={dflt}")

    cur.execute("SELECT COUNT(*) FROM contract")
    print(f"\n合同条数：{cur.fetchone()[0]}（应与执行前一致：{n}）")
    c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
