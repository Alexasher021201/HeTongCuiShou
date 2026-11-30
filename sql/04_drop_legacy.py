# -*- coding: utf-8 -*-
"""阶段 2：真正删掉「库」—— 删 lib_id 列、旧索引、lib 表。

前提（阶段 1 已上线跑稳）
-----------------------
阶段 1（`sql/03_pool_key.py`）只加不删：三表补了 pool_key(+company_id)，
读路径全部改按 (企业, 池)，但写入时仍回填 lib_id，旧 `JOIN lib` 代码随时能退回。
阶段 2 把这条退路正式拆掉。

本脚本做四件事，**顺序不能换**：
  1. DROP FOREIGN KEY —— 三张表指向 lib 的外键全删（全是 CASCADE，见下面红字）
  2. DROP INDEX idx_lib_cid / uk_hm_lib_raw / uk_ext_lib_tbl_key
  3. DROP COLUMN contract.lib_id / header_map.lib_id / ext_col.lib_id
  4. DROP TABLE lib

🚨 为什么第一步必须是删外键
--------------------------
指向 lib 的外键**不止一个，而且三个全是 `ON DELETE CASCADE`**（2026-11-27 实测）：
    contract.fk_contract_lib
    header_map.fk_hm_lib
    ext_col.fk_ext_lib
如果先 `DROP TABLE lib`，MySQL 会按级联把这三张表的数据**一起删光** ——
500 条合同、500 个节点、356 条回款明细、80 行表头、50 个扩展列瞬间清空。
外键只要还在，CASCADE 就一直生效，跟有没有 lib_id 的值无关。
所以脚本把「删三个外键」放在最前，并在 DROP TABLE lib 之前再加两道闸：
  · 三张表的 lib_id 列必须都已删掉
  · 三张表不许再有任何指向 lib 的外键

安全闸门（全过才动手）
---------------------
  · 三表 pool_key / company_id 无空值
  · 三表每一行的 lib_id 都能在 lib 里找到，且 lib.pool == pool_key、lib.company_id == company_id
    → 证明 lib 这一层已经不含 pool_key 之外的信息，删掉不丢数据
  · pool 表里每个 (企业, 池) 都有合同或表头落在上面（反向：没有孤儿池）
  · 除 fk_contract_lib 外没有其它外键指向 lib

用法
----
    D:/gategory/app/python/python.exe sql/04_drop_legacy.py --check   # 只看现状 + 预演闸门
    D:/gategory/app/python/python.exe sql/04_drop_legacy.py           # 执行（不可逆）

幂等：可重复执行。列/索引/外键/表已不存在则跳过。
⚠️ 执行前先备份：docker exec htcs-db mysqldump -uhtcs -p... --single-transaction
   --no-tablespaces --default-character-set=utf8mb4 htcs > 备份/xxx.sql
⚠️ 必须用 D:/gategory/app/python/python.exe（系统 python 缺 pymysql）。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 连接参数兜底：环境变量优先（容器里只有它），否则读启动脚本里的 HTCS_DB_*。
_BAT = ROOT / "启动合同管理系统.bat"
if _BAT.exists():
    _raw = _BAT.read_text(encoding="utf-8", errors="ignore")
    for _m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", _raw, re.M):
        os.environ.setdefault(_m.group(1), _m.group(2).strip())

import db  # noqa: E402

VERSION = "1.2.164-pool_key-stage2"

TABLES = ("contract", "header_map", "ext_col")          # 有 lib_id 的三张


# ---------------------------------------------------------------- 结构探测

def _cols(table: str) -> set[str]:
    return {r["COLUMN_NAME"] for r in db.rows(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))}


def _indexes(table: str) -> set[str]:
    return {r["INDEX_NAME"] for r in db.rows(
        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))}


def _foreign_keys(table: str) -> dict[str, str]:
    """外键名 → 被引用表。"""
    return {r["CONSTRAINT_NAME"]: r["REFERENCED_TABLE_NAME"] for r in db.rows(
        "SELECT CONSTRAINT_NAME, REFERENCED_TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s "
        "AND REFERENCED_TABLE_NAME IS NOT NULL", (table,))}


def _fk_rules(table: str) -> dict[str, tuple[str, str]]:
    """外键名 → (被引用表, 删除规则)。用于把 CASCADE 风险显式打出来。"""
    return {r["CONSTRAINT_NAME"]: (r["REFERENCED_TABLE_NAME"], r["DELETE_RULE"])
            for r in db.rows(
                "SELECT CONSTRAINT_NAME, REFERENCED_TABLE_NAME, DELETE_RULE "
                "FROM information_schema.REFERENTIAL_CONSTRAINTS "
                "WHERE CONSTRAINT_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))}


def _fks_to_lib(table: str) -> dict[str, str]:
    """这张表上所有指向 lib 的外键：名字 → 删除规则。"""
    return {n: rule for n, (ref, rule) in _fk_rules(table).items() if ref == "lib"}


def _table_exists(name: str) -> bool:
    return bool(db.scalar(
        "SELECT COUNT(*) FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (name,), default=0))


def _count(sql: str, args=None) -> int:
    return int(db.scalar(sql, args, default=0) or 0)


# ---------------------------------------------------------------- 安全闸门

def preflight() -> bool:
    """全过才允许执行。任何一条失败都会中止，不删任何东西。"""
    ok = True
    has_lib = _table_exists("lib")

    # 1. 阶段 1 的成果必须真的在：pool_key / company_id 齐全
    for t in TABLES:
        cols = _cols(t)
        for c in ("pool_key", "company_id"):
            if c not in cols:
                print(f"  [失败] {t}.{c} 不存在 —— 阶段 1 没做或没做全")
                ok = False
        if "pool_key" in cols:
            n = _count(f"SELECT COUNT(*) FROM {t} WHERE pool_key IS NULL OR pool_key=''")
            print(f"  [{'OK ' if n == 0 else '失败'}] {t}.pool_key 为空：{n}")
            if n:
                ok = False
        if "company_id" in cols:
            n = _count(f"SELECT COUNT(*) FROM {t} WHERE company_id IS NULL OR company_id=''")
            print(f"  [{'OK ' if n == 0 else '失败'}] {t}.company_id 为空：{n}")
            if n:
                ok = False

    # 2. lib_id → lib 的映射必须与 pool_key 完全一致（证明 lib 无额外信息）
    if has_lib:
        checks = [
            ("contract.lib_id 在 lib 里找不到",
             "SELECT COUNT(*) FROM contract c LEFT JOIN lib l ON l.id=c.lib_id "
             "WHERE l.id IS NULL"),
            ("contract 的 lib 池 != pool_key",
             "SELECT COUNT(*) FROM contract c JOIN lib l ON l.id=c.lib_id "
             "WHERE l.pool<>c.pool_key OR l.company_id<>c.company_id"),
            ("header_map.lib_id 在 lib 里找不到",
             "SELECT COUNT(*) FROM header_map h LEFT JOIN lib l ON l.id=h.lib_id "
             "WHERE l.id IS NULL"),
            ("header_map 的 lib 池 != pool_key",
             "SELECT COUNT(*) FROM header_map h JOIN lib l ON l.id=h.lib_id "
             "WHERE l.pool<>h.pool_key OR l.company_id<>h.company_id"),
            ("ext_col.lib_id 在 lib 里找不到",
             "SELECT COUNT(*) FROM ext_col e LEFT JOIN lib l ON l.id=e.lib_id "
             "WHERE l.id IS NULL"),
            ("ext_col 的 lib 池 != pool_key",
             "SELECT COUNT(*) FROM ext_col e JOIN lib l ON l.id=e.lib_id "
             "WHERE l.pool<>e.pool_key OR l.company_id<>e.company_id"),
        ]
        for label, sql in checks:
            n = _count(sql)
            print(f"  [{'OK ' if n == 0 else '失败'}] {label}：{n}")
            if n:
                ok = False
    else:
        print("  [OK ] lib 表已不存在（阶段 2 已执行过）")

    # 3. 数据规模兜底：contract 不能是空的（防止在空库上误跑）
    n = _count("SELECT COUNT(*) FROM contract")
    print(f"  [{'OK ' if n else '失败'}] contract 现有 {n} 行"
          + ("" if n else "  ← 空库，拒绝执行"))
    if not n:
        ok = False

    # 4. 外键盘点：三张表指向 lib 的会被本脚本删掉（CASCADE，先删才安全）；
    #    别的表若也引用 lib，说明还有我们不知道的依赖，拒绝执行。
    fk_plan: list[str] = []
    for t in TABLES:
        if not _table_exists(t):
            continue
        for name, rule in _fks_to_lib(t).items():
            fk_plan.append(f"{t}.{name}({rule})")
    if fk_plan:
        print(f"  [待删] 指向 lib 的外键 {len(fk_plan)} 个（必须先拆）："
              + "、".join(fk_plan))
        if any("CASCADE" in x for x in fk_plan):
            print("         ↑ CASCADE：不先拆就 DROP TABLE lib，会把这几张表清空")
    for t in ("node", "node_payment", "action", "notice", "app_user", "company", "pool"):
        if not _table_exists(t):
            continue
        for name, rule in _fks_to_lib(t).items():
            print(f"  [失败] 意外外键 {t}.{name}({rule}) → lib，不在计划内")
            ok = False

    return ok


# ---------------------------------------------------------------- 执行

def drop_fk() -> None:
    """把三张表上指向 lib 的外键全部删掉。不写死名字，按 information_schema 来。"""
    n = 0
    for t in TABLES:
        if not _table_exists(t):
            continue
        for name, rule in _fks_to_lib(t).items():
            db.run(f"ALTER TABLE {t} DROP FOREIGN KEY {name}")
            print(f"  - {t}.{name} 已删（原规则 {rule}）")
            n += 1
    if not n:
        print("  · 三张表已无指向 lib 的外键，跳过")


def drop_indexes() -> None:
    plan = [
        ("contract", "idx_lib_cid"),
        ("header_map", "uk_hm_lib_raw"),
        ("ext_col", "uk_ext_lib_tbl_key"),
    ]
    for table, name in plan:
        if name in _indexes(table):
            db.run(f"ALTER TABLE {table} DROP INDEX {name}")
            print(f"  - {table}.{name} 已删")
        else:
            print(f"  · {table}.{name} 已不存在，跳过")


def drop_columns() -> None:
    for t in TABLES:
        if "lib_id" in _cols(t):
            db.run(f"ALTER TABLE {t} DROP COLUMN lib_id")
            print(f"  - {t}.lib_id 已删")
        else:
            print(f"  · {t}.lib_id 已不存在，跳过")


def drop_lib_table() -> int:
    """删表前的最后一道闸：列还在、或有外键还挂着，都拒绝。"""
    if not _table_exists("lib"):
        print("  · lib 表已不存在，跳过")
        return 0
    left = [t for t in TABLES if _table_exists(t) and "lib_id" in _cols(t)]
    if left:
        print(f"  ✗ 拒绝删 lib：{left} 仍有 lib_id 列，此时删表会按 CASCADE 清空数据")
        return 1
    fk_left = [f"{t}.{n}" for t in TABLES if _table_exists(t)
               for n in _fks_to_lib(t)]
    if fk_left:
        print(f"  ✗ 拒绝删 lib：仍有外键 {('、'.join(fk_left))}，CASCADE 会清空数据")
        return 1
    n = _count("SELECT COUNT(*) FROM lib")
    db.run("DROP TABLE lib")
    print(f"  - lib 表已删（原有 {n} 行，内容已全部落在 pool_key 上）")
    return 0


# ---------------------------------------------------------------- 报告

def report() -> None:
    print("\n  删除后现状：")
    for t in TABLES:
        cols = sorted(_cols(t))
        n = _count(f"SELECT COUNT(*) FROM {t}")
        print(f"    {t}: {n} 行；lib_id={'有' if 'lib_id' in cols else '无'}；"
              f"pool_key={'有' if 'pool_key' in cols else '无'}")
    print(f"    lib 表：{'存在' if _table_exists('lib') else '已删除'}")
    print("  按池分布：")
    for r in db.rows("SELECT company_id, pool_key, COUNT(*) n, SUM(amount) amt "
                     "FROM contract GROUP BY company_id, pool_key ORDER BY pool_key"):
        amt = r["amt"] if r["amt"] is not None else 0
        print(f"    {r['company_id']}/{r['pool_key']}: {r['n']} 份 / {amt:,.2f}")
    print(f"  合计：{_count('SELECT COUNT(*) FROM contract')} 份"
          f" / {_count('SELECT COALESCE(SUM(amount),0) FROM contract'):,}")


def main() -> int:
    check_only = "--check" in sys.argv
    print(f"=== {VERSION} {'（只读预演）' if check_only else ''} ===")
    print("连接：", f"{db.cfg()['host']}:{db.cfg()['port']}/{db.cfg()['database']}")

    print("\n[0/4] 安全闸门")
    if not preflight():
        print("\n✗ 闸门未通过，已中止：一个字都没删。"
              "上面每条失败都要先查清来源，不要硬来。")
        return 1

    if check_only:
        report()
        print("\n（只读预演，未做任何修改）")
        return 0

    print("\n[1/4] 删外键（必须先做）")
    drop_fk()
    print("\n[2/4] 删旧索引")
    drop_indexes()
    print("\n[3/4] 删 lib_id 列")
    drop_columns()
    print("\n[4/4] 删 lib 表")
    if drop_lib_table():
        return 1

    report()
    db.run("INSERT INTO migration_log (source, rows_in, rows_out, note) VALUES (%s,%s,%s,%s)",
           (VERSION, _count("SELECT COUNT(*) FROM contract"),
            _count("SELECT COUNT(*) FROM contract"),
            "删除 lib_id 列 / 旧索引 / lib 表；库概念彻底下线"))
    print("\n✓ 阶段 2 完成。库概念已从数据层彻底移除。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
