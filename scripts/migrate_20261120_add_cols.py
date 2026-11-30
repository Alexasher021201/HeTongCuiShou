# -*- coding: utf-8 -*-
"""2026-11-20：给 contract 表补 5 个字段（源表有列、系统一直没有字段）。

为什么要建：源表这 5 列现在落在 `extra` 动态列里，代码引用不到 ——
只能看、能按文字筛，**不能排序、不能按数值/日期范围筛、不能联动**。

    amount_orig        ← 源表「合同额（元）」            （⚠️ 原合同额，不是计算基数）
    last_invoice_date  ← 源表「最后一次开票时间」
    province / city / district ← 源表「省」「市」「区」

⚠️ amount_orig 与 amount 是两个口径，实测同一份合同差 54 万（id=255：
   amount_orig=10,892,495 / amount=10,347,870）。它**不参与任何计算**，
   建它是为了能按原合同额排序与对账。

用法：
    python scripts/migrate_20261120_add_cols.py                 # dry-run，只打印
    python scripts/migrate_20261120_add_cols.py --yes           # 执行（默认库 htcs）
    python scripts/migrate_20261120_add_cols.py --yes --db htcs_t

幂等：逐列查 information_schema，已存在就跳过，不重复 ADD；不动任何数据。
"""
import os
import re
import sys

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 本地跑：从启动脚本里取连接参数。容器内跑（2026-11-21 上云用）：没有 .bat，
# 连接参数由容器环境变量提供（HTCS_DB_HOST=db 等），这里读不到就留空，不报错。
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

# (列名, 类型, 注释, 放在哪列之后)  —— AFTER 只是可读性，不影响任何逻辑
COLS = [
    ("amount_orig", "DECIMAL(18,2) DEFAULT NULL",
     "原合同额（源表「合同额（元）」）；仅展示与排序，不参与未收/回款率计算", "amount"),
    ("last_invoice_date", "DATE DEFAULT NULL",
     "最后一次开票时间（源表原样；无字段时为 extra 动态列）", "invoice_count"),
    ("province", "VARCHAR(32) NOT NULL DEFAULT ''", "省", "zone"),
    ("city", "VARCHAR(32) NOT NULL DEFAULT ''", "市", "province"),
    ("district", "VARCHAR(32) NOT NULL DEFAULT ''", "区", "city"),
]


def conn():
    """默认用应用账号（与线上启动脚本一致）；`--root` 时用 root ——
    应用账号只被授权到自己的库（htcs_t 这种测试库会 1044），跨库改表必须用 root。"""
    user, pwd = _cfg("HTCS_DB_USER", "htcs"), _cfg("HTCS_DB_PASSWORD", "")
    if "--root" in sys.argv:
        # 密码由调用方用 -e MYSQL_ROOT_PASSWORD=... 传进来（compose 不给 app 容器这个值）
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
        print(f"  {name:<20} {mark}")
    if skip:
        print(f"\n已存在：{', '.join(skip)}")
    if not todo:
        print("\n5 列都在，无需改动。")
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

    cur.execute("""SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA=%s AND TABLE_NAME='contract'
                     AND COLUMN_NAME IN ('amount_orig','last_invoice_date','province','city','district')""",
                (DB_NAME,))
    print("\n--- 核对 ---")
    for name, typ in cur.fetchall():
        print(f"  {name:<20} {typ}")

    cur.execute("SELECT COUNT(*) FROM contract")
    print(f"\n合同条数：{cur.fetchone()[0]}（应与执行前一致）")
    c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
