# -*- coding: utf-8 -*-
"""阶段 1：去掉「库」概念 —— 三表加 pool_key（+ company_id），按 lib 回填。

背景（2026-11-27）
---------------
现状其实已经是「一池一库」：`lib` 表只有 2 行（1=晨越池 ledger / 2=润达池 main），
前端库下拉 11-19 已下线，`libNow()` 恒返回空串。`lib` 这一层除了多一次 JOIN，
不提供任何信息 —— 所以彻底去掉，池直接就是池。

本脚本只做**加列 + 回填 + 建索引**，不删任何东西：
  · contract   加 pool_key
  · header_map 加 pool_key / company_id
  · ext_col    加 pool_key / company_id
旧的 lib_id 列、旧唯一键（uk_hm_lib_raw / uk_ext_lib_tbl_key / idx_lib_cid）原样保留。
阶段 2（删 lib_id 列与 lib 表）等线上跑稳后另做，见文件末尾。

为什么 pool_key 必须配 company_id
-------------------------------
`pool` 表主键是 (company_id, pool_key) —— 两家企业可以各有一个叫 `main` 的池。
只按 pool_key 筛，等第二家企业进来，同名表头会撞唯一键、动态列 label 会串池。
contract 自带 company_id；header_map / ext_col 两表原来没有，这次一并补上。

动态列 xN 不用迁移
-----------------
`extra` 里的 key（x1..xN）是**按库编号**的。一池一库一一对应，作用域从 lib_id 换成
(company_id, pool_key) 之后编号含义完全不变，`extra` 一个字节都不用动。

用法
----
    D:/gategory/app/python/python.exe sql/03_pool_key.py --check   # 只看现状，不改
    D:/gategory/app/python/python.exe sql/03_pool_key.py           # 执行

幂等：可重复执行。列/索引已存在则跳过，回填是覆盖写、重跑结果一致。
⚠️ 必须用 D:/gategory/app/python/python.exe（系统 python 缺 pymysql 会连不上）。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 连接参数兜底已收口到 scripts/db.py 的 `_load_bat_env()`（2026-11-27）：
# 没有 HTCS_DB_* 环境变量时自动从「启动合同管理系统.bat」补，任何脚本 import db 都受益。
import db  # noqa: E402

VERSION = "1.2.164-pool_key-stage1"


# ---------------------------------------------------------------- 结构探测

def _cols(table: str) -> set[str]:
    return {r["COLUMN_NAME"] for r in db.rows(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))}


def _indexes(table: str) -> set[str]:
    return {r["INDEX_NAME"] for r in db.rows(
        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))}


def _count(sql: str, args=None) -> int:
    v = db.scalar(sql, args, default=0)
    return int(v or 0)


# ---------------------------------------------------------------- 加列

def add_columns() -> None:
    plan = [
        ("contract", "pool_key", "varchar(32) NULL AFTER lib_id"),
        ("header_map", "pool_key", "varchar(32) NULL AFTER lib_id"),
        ("header_map", "company_id", "varchar(32) NULL AFTER pool_key"),
        ("ext_col", "pool_key", "varchar(32) NULL AFTER lib_id"),
        ("ext_col", "company_id", "varchar(32) NULL AFTER pool_key"),
    ]
    for table, col, spec in plan:
        if col in _cols(table):
            print(f"  · {table}.{col} 已存在，跳过")
            continue
        db.run(f"ALTER TABLE {table} ADD COLUMN {col} {spec}")
        print(f"  + {table}.{col} 已添加")


# ---------------------------------------------------------------- 回填

def backfill() -> None:
    """按 lib 回填。contract 已有 company_id 的优先用自己那行（历史数据可能人工改过）。"""
    n = db.run(
        "UPDATE contract c JOIN lib l ON l.id=c.lib_id "
        "SET c.pool_key=l.pool, "
        "    c.company_id=COALESCE(NULLIF(c.company_id,''), l.company_id) "
        "WHERE c.pool_key IS NULL OR c.pool_key=''")
    print(f"  · contract 回填 {n} 行")

    n = db.run(
        "UPDATE header_map h JOIN lib l ON l.id=h.lib_id "
        "SET h.pool_key=l.pool, h.company_id=l.company_id "
        "WHERE h.pool_key IS NULL OR h.pool_key=''")
    print(f"  · header_map 回填 {n} 行")

    n = db.run(
        "UPDATE ext_col e JOIN lib l ON l.id=e.lib_id "
        "SET e.pool_key=l.pool, e.company_id=l.company_id "
        "WHERE e.pool_key IS NULL OR e.pool_key=''")
    print(f"  · ext_col 回填 {n} 行")


# ---------------------------------------------------------------- 校验

def verify() -> bool:
    """回填完整性 + 唯一性 + 池存在性，三项全过才允许改 NOT NULL / 建唯一键。"""
    ok = True
    checks = [
        ("contract.pool_key 为空",
         "SELECT COUNT(*) FROM contract WHERE pool_key IS NULL OR pool_key=''"),
        ("contract.company_id 为空",
         "SELECT COUNT(*) FROM contract WHERE company_id IS NULL OR company_id=''"),
        ("header_map.pool_key 为空",
         "SELECT COUNT(*) FROM header_map WHERE pool_key IS NULL OR pool_key=''"),
        ("header_map.company_id 为空",
         "SELECT COUNT(*) FROM header_map WHERE company_id IS NULL OR company_id=''"),
        ("ext_col.pool_key 为空",
         "SELECT COUNT(*) FROM ext_col WHERE pool_key IS NULL OR pool_key=''"),
        ("ext_col.company_id 为空",
         "SELECT COUNT(*) FROM ext_col WHERE company_id IS NULL OR company_id=''"),
        # 池必须真实存在，否则后面按池查会静默丢数据
        ("contract 指向不存在的池",
         "SELECT COUNT(*) FROM contract c LEFT JOIN pool p "
         "ON p.company_id=c.company_id AND p.pool_key=c.pool_key "
         "WHERE p.pool_key IS NULL"),
        ("header_map 指向不存在的池",
         "SELECT COUNT(*) FROM header_map h LEFT JOIN pool p "
         "ON p.company_id=h.company_id AND p.pool_key=h.pool_key "
         "WHERE p.pool_key IS NULL"),
        ("ext_col 指向不存在的池",
         "SELECT COUNT(*) FROM ext_col e LEFT JOIN pool p "
         "ON p.company_id=e.company_id AND p.pool_key=e.pool_key "
         "WHERE p.pool_key IS NULL"),
        # 唯一键冲突预检：一池一库时不该有重复，有就是数据脏了
        ("header_map (企业,池,表头) 重复组",
         "SELECT COUNT(*) FROM (SELECT company_id,pool_key,raw FROM header_map "
         "GROUP BY company_id,pool_key,raw HAVING COUNT(*)>1) t"),
        ("ext_col (企业,池,表,列key) 重复组",
         "SELECT COUNT(*) FROM (SELECT company_id,pool_key,tbl,col_key FROM ext_col "
         "GROUP BY company_id,pool_key,tbl,col_key HAVING COUNT(*)>1) t"),
    ]
    for label, sql in checks:
        n = _count(sql)
        flag = "OK " if n == 0 else "失败"
        print(f"  [{flag}] {label}：{n}")
        if n:
            ok = False
    return ok


# ---------------------------------------------------------------- 收紧约束

def tighten() -> None:
    db.run("ALTER TABLE contract MODIFY pool_key varchar(32) NOT NULL")
    print("  · contract.pool_key 已改为 NOT NULL")
    for t in ("header_map", "ext_col"):
        db.run(f"ALTER TABLE {t} MODIFY pool_key varchar(32) NOT NULL, "
               f"MODIFY company_id varchar(32) NOT NULL")
        print(f"  · {t}.pool_key / company_id 已改为 NOT NULL")


def create_indexes() -> None:
    plan = [
        ("contract", "idx_pool_cid",
         "ALTER TABLE contract ADD KEY idx_pool_cid (company_id, pool_key, contract_id)"),
        ("contract", "idx_pool_scope",
         "ALTER TABLE contract ADD KEY idx_pool_scope (company_id, pool_key)"),
        ("header_map", "uk_hm_pool_raw",
         "ALTER TABLE header_map ADD UNIQUE KEY uk_hm_pool_raw (company_id, pool_key, raw)"),
        ("ext_col", "uk_ext_pool_tbl_key",
         "ALTER TABLE ext_col ADD UNIQUE KEY uk_ext_pool_tbl_key "
         "(company_id, pool_key, tbl, col_key)"),
    ]
    for table, name, sql in plan:
        if name in _indexes(table):
            print(f"  · {table}.{name} 已存在，跳过")
            continue
        db.run(sql)
        print(f"  + {table}.{name} 已建")


# ---------------------------------------------------------------- 报告

def report() -> None:
    print("\n  当前按池分布：")
    if "pool_key" in _cols("contract"):
        for r in db.rows(
                "SELECT company_id, pool_key, COUNT(*) n, SUM(amount) amt "
                "FROM contract GROUP BY company_id, pool_key ORDER BY pool_key"):
            amt = r["amt"] if r["amt"] is not None else 0
            print(f"    {r['company_id']}/{r['pool_key']}: {r['n']} 份 / {amt:,.2f}")
    else:
        # 还没迁移：只能借 lib 表看
        for r in db.rows(
                "SELECT l.company_id, l.pool, COUNT(c.id) n, SUM(c.amount) amt "
                "FROM contract c JOIN lib l ON l.id=c.lib_id "
                "GROUP BY l.company_id, l.pool ORDER BY l.pool"):
            amt = r["amt"] if r["amt"] is not None else 0
            print(f"    {r['company_id']}/{r['pool']}: {r['n']} 份 / {amt:,.2f}  (来自 lib 表)")
    print(f"  合计：{_count('SELECT COUNT(*) FROM contract')} 份"
          f" / {_count('SELECT COALESCE(SUM(amount),0) FROM contract'):,}")
    for t in ("header_map", "ext_col"):
        n_null = (_count(f"SELECT COUNT(*) FROM {t} WHERE pool_key IS NULL")
                  if "pool_key" in _cols(t) else -1)
        print(f"  {t}: {_count(f'SELECT COUNT(*) FROM {t}')} 行，"
              f"pool_key 为空 {n_null if n_null >= 0 else '（列未加）'}")
    print("  旧列："
          f" lib={_count('SELECT COUNT(*) FROM lib')} 行，"
          f" contract.lib_id 非空 {_count('SELECT COUNT(*) FROM contract WHERE lib_id IS NOT NULL')} 行")


def main() -> int:
    check_only = "--check" in sys.argv
    print(f"=== {VERSION} {'（只读检查）' if check_only else ''} ===")
    print("连接：", f"{db.cfg()['host']}:{db.cfg()['port']}/{db.cfg()['database']}")

    if check_only:
        if "pool_key" in _cols("contract"):
            verify()
        else:
            print("\n  未迁移：contract.pool_key 不存在（阶段 1 尚未执行）")
        report()
        return 0

    print("\n[1/5] 加列")
    add_columns()
    print("\n[2/5] 回填")
    backfill()
    print("\n[3/5] 校验")
    if not verify():
        print("\n✗ 校验未通过，已中止：未收紧 NOT NULL、未建唯一键。"
              "上面列出的每条都要先查清来源，不要硬改。")
        return 1
    print("\n[4/5] 收紧约束")
    tighten()
    print("\n[5/5] 建索引")
    create_indexes()

    report()
    db.run("INSERT INTO migration_log (source, rows_in, rows_out, note) VALUES (%s,%s,%s,%s)",
           (VERSION, _count("SELECT COUNT(*) FROM contract"),
            _count("SELECT COUNT(*) FROM contract"),
            "pool_key/company_id 加列+回填；lib_id 与旧索引保留，等阶段2"))
    print("\n✓ 阶段 1 完成。代码切换后可跑 --check 复核。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
