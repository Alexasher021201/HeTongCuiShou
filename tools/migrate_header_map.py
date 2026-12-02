# -*- coding: utf-8 -*-
"""表头字典 / 动态列注册表：从 json 文件搬进 MySQL（2026-11-14，C2）

为什么有这一步（说人话）：
    系统要「认字」—— 源表哪一列叫什么、对应系统哪个字段、排第几。
    这份字典一直存在 `_header_map.json` 与 `_ext_cols.json` 两个文件里。
    文件丢了系统**不报错**，只是驾驶舱的「项目现实进度」「项目类型」全空、
    登记卡栏位全空 —— 最难查的那种故障。合同数据在库里、字典在文件里，
    两者不同生共死。现在把字典也放进库：`header_map`（表头）+ `ext_col`（动态列）。

用法：
    python tools/migrate_header_map.py            # 预演：只打印，不写
    python tools/migrate_header_map.py --apply    # 真写（幂等，可重复跑）

前置：`header_map` 需已加 `idx / std` 两列，且存在 `ext_col` 表（见 sql/01_schema.sql）。
连接参数照旧走环境变量 HTCS_DB_HOST / PORT / USER / PASSWORD / NAME。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

import repo_db  # noqa: E402
import ledger as L  # noqa: E402

APPLY = "--apply" in sys.argv


def _all_lib_dirs() -> list[tuple[str, Path]]:
    """[(pool, 库目录)] —— 两个池都要扫（晨越池 / 主表池）。"""
    out: list[tuple[str, Path]] = []
    for pool, root in (("ledger", L.LEDGER_DIR), ("main", L.MAIN_POOL_DIR)):
        for d in L.lib_dirs(root):
            if d.is_dir():
                out.append((pool, d))
    return out


def _read_json(p: Path) -> dict:
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _header_rows_from_json(hm: dict) -> list[tuple]:
    """文件 → [(idx, raw, std, field)]。x 的编号 = std 为空的次序（与服务端同规则）。"""
    rows: list[tuple] = []
    n = 0
    for h in (hm.get("raw_headers") or []):
        raw = str(h.get("raw") or "").strip()
        if not raw:
            continue
        std = str(h.get("std") or "").strip()
        try:
            idx = int(h.get("idx", 0))
        except Exception:
            idx = 0
        if std:
            rows.append((idx, raw, std, None))
        else:
            n += 1
            rows.append((idx, raw, None, f"x{n}"))
    return rows


def _rebuild_from_db(lib_id: int) -> tuple[dict, list[dict], list[dict], list[dict]]:
    """从库重建，做逐项比对用：({std:[raw]}, [{idx,raw,std}], ext_contracts, ext_receivables)"""
    columns: dict[str, list[str]] = {}
    raw_headers: list[dict] = []
    for row in repo_db.db.rows(
            "SELECT idx, raw, std FROM header_map WHERE lib_id=%s ORDER BY idx, id", (lib_id,)):
        raw_name = str(row.get("raw") or "").strip()
        if not raw_name:
            continue
        std_name = str(row.get("std") or "").strip()
        raw_headers.append({"idx": int(row.get("idx") or 0), "raw": raw_name, "std": std_name})
        if std_name:
            columns.setdefault(std_name, []).append(raw_name)
    ext_specs = {table: [] for table in ("contracts", "receivables")}
    for row in repo_db.db.rows(
            "SELECT tbl, col_key, label, col_index FROM ext_col WHERE lib_id=%s "
            "ORDER BY tbl, col_index, id", (lib_id,)):
        table_name = str(row.get("tbl") or "")
        if table_name in ext_specs:
            ext_specs[table_name].append({"key": str(row.get("col_key") or ""),
                                          "label": str(row.get("label") or ""),
                                          "col_index": int(row.get("col_index") or 0)})
    return columns, raw_headers, ext_specs["contracts"], ext_specs["receivables"]


def _normalize_columns(hm: dict) -> dict:
    """文件里的 columns → {std: [raw...]}（按文件顺序，去掉空值）。"""
    out: dict[str, list[str]] = {}
    for k, v in (hm.get("columns") or {}).items():
        k = str(k or "").strip()
        if not k:
            continue
        names = v if isinstance(v, list) else ([v] if v else [])
        out[k] = [str(x).strip() for x in names if str(x or "").strip()]
    return out


def _normalize_ext_cols(ec: dict) -> dict:
    out = {t: [] for t in ("contracts", "receivables")}
    for t in out:
        for it in (ec.get(t) or []):
            if not isinstance(it, dict):
                continue
            k = str(it.get("key") or "").strip()
            if not k:
                continue
            out[t].append({"key": k,
                           "label": str(it.get("label") or "").strip(),
                           "col_index": int(it.get("col_index") or 0)})
    return out


def main() -> int:
    print(f"目标库：{repo_db.db.cfg()['database']}   模式：{'写入' if APPLY else '预演（不写库）'}")
    total_header_rows = 0
    total_ext_cols = 0
    failed_libs = 0
    for pool, lib_dir in _all_lib_dirs():
        header_path = lib_dir / "_header_map.json"
        ext_path = lib_dir / "_ext_cols.json"
        if not header_path.exists() and not ext_path.exists():
            continue
        header_map = _read_json(header_path) if header_path.exists() else {}
        ext_cols = _read_json(ext_path) if ext_path.exists() else {}
        header_rows = _header_rows_from_json(header_map)
        ext_specs = _normalize_ext_cols(ext_cols)

        lib_id = repo_db.lib_id_lookup(pool, lib_dir.name)
        if not lib_id:
            print(f"  ⚠ 跳过 {pool}/{lib_dir.name}：lib 表里没有这个库（先导入过一次再迁移）")
            failed_libs += 1
            continue
        print(f"  [{pool}] {lib_dir.name}  lib_id={lib_id}  表头 {len(header_rows)} 行  "
              f"动态列 {len(ext_specs['contracts'])} + {len(ext_specs['receivables'])}")
        for column_index, raw_name, std_name, field_name in header_rows[:3]:
            print(f"      idx={column_index:<3} raw={raw_name[:28]:<30} "
                  f"std={std_name or '-':<14} field={field_name or '-'}")
        if APPLY:
            with repo_db.db.tx() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM header_map WHERE lib_id=%s", (lib_id,))
                    if header_rows:
                        cur.executemany(
                            "INSERT INTO header_map (lib_id, idx, raw, std, field) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            [(lib_id, *row) for row in header_rows])
                    cur.execute("DELETE FROM ext_col WHERE lib_id=%s", (lib_id,))
                    ext_rows = []
                    for table_name in ("contracts", "receivables"):
                        for spec in ext_specs[table_name]:
                            ext_rows.append((lib_id, table_name, spec["key"][:32],
                                             spec["label"][:255] or None, spec["col_index"]))
                    if ext_rows:
                        cur.executemany(
                            "INSERT INTO ext_col (lib_id, tbl, col_key, label, col_index) "
                            "VALUES (%s,%s,%s,%s,%s)", ext_rows)
                    # 导入来源也一起搬（界面上「来源」那一行读的就是它）
                    source_name = str(header_map.get("source") or "").strip()
                    if source_name:
                        cur.execute("UPDATE lib SET source_file=%s WHERE id=%s",
                                    (source_name[:255], lib_id))
            # 逐项比对：库 vs 文件
            db_columns, db_raw_headers, db_contract_ext, db_receivable_ext = _rebuild_from_db(lib_id)
            columns_match = db_columns == _normalize_columns(header_map)
            raw_headers_match = db_raw_headers == [
                {"idx": row[0], "raw": row[1], "std": row[2] or ""} for row in header_rows]
            ext_match = (db_contract_ext == ext_specs["contracts"]
                         and db_receivable_ext == ext_specs["receivables"])
            print(f"      比对：标准列 {columns_match} / 原始表头 {raw_headers_match} "
                  f"/ 动态列 {ext_match}")
            if not (columns_match and raw_headers_match and ext_match):
                failed_libs += 1
        total_header_rows += len(header_rows)
        total_ext_cols += len(ext_specs["contracts"]) + len(ext_specs["receivables"])
    print(f"\n合计：表头 {total_header_rows} 行、动态列 {total_ext_cols} 条，异常库 {failed_libs} 个")
    if not APPLY:
        print("（预演结束，未写库。确认无误后加 --apply）")
    return 1 if failed_libs else 0


if __name__ == "__main__":
    raise SystemExit(main())
