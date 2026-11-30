# -*- coding: utf-8 -*-
"""CSV → MySQL 数据迁移（生成 SQL 文件，再用 mysql 客户端导入）

用法：
    python sql/02_migrate.py                 # 生成 sql/02_data.sql
    docker exec -i htcs-db mysql -uroot -p*** htcs < sql/02_data.sql

设计：
  · 每个「库」→ 一行 lib；合同/节点按 lib_id 归属
  · 30 个固定字段进列，x1..xN 动态列进 extra JSON
  · 残缺日期（如 2021-09）→ 日期列留 NULL，原文存 *_raw
  · 金额为空 → NULL（不是 0），避免"没填"和"0 元"混淆
"""
from __future__ import annotations
import csv, json, re, sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent / "02_data.sql"

POOLS = [("ledger", ROOT / "台账" / "库"), ("main", ROOT / "台账" / "主表池" / "库")]

CONTRACT_FIXED = [
    "contract_id", "name", "counterparty", "cp_type", "amount", "sign_date",
    "delivery_date", "acceptance_date", "pay_term_days", "interest_clause",
    "dispute_clause", "arbitrator", "status", "amount_type",
    "progress", "source", "seq", "proj_type", "amount_all", "amount_cy",
    "paid_amount", "invoice_unpaid", "unpaid_by_contract", "unpaid_by_invest",
    "collect_rate", "collect_rate_actual", "invoice_count", "zone",
    # 2026-11-16：owner 列已从表结构删除（负责人功能 11-10 下掉），这里同步去掉，
    # 否则生成的 SQL 会往不存在的列插值 → 整批失败。
]
CONTRACT_NUM = {"amount", "amount_all", "amount_cy", "paid_amount", "invoice_unpaid",
                "unpaid_by_contract", "unpaid_by_invest"}
CONTRACT_DATE = {"sign_date", "delivery_date", "acceptance_date"}

NODE_FIXED = ["node_id", "desc", "amount", "due_date", "invoice_no", "request_date",
              "status", "paid_amount", "paid_attachment"]
# CSV 键 → 数据库列名（desc 是 MySQL 保留字，入库改用 desc_text）
DB_COL = {"desc": "desc_text"}
NODE_NUM = {"amount", "paid_amount"}
NODE_DATE = {"due_date", "request_date"}

ACTION_FIXED = ["action_id", "contract_id", "node_id", "action_type", "plan_date",
                "done_date", "executor", "statute_interrupt", "confirmed_by", "note",
                "attachment"]


def q(v) -> str:
    """SQL 字符串字面量（None → NULL）"""
    if v is None or v == "":
        return "NULL"
    s = str(v).replace("\\", "\\\\").replace("'", "''").replace("\n", "\\n").replace("\r", "")
    return f"'{s}'"


def num(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", "").replace("¥", "").replace("元", "")
    if s in ("", "-", "—", "/"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(v):
    """返回 ('YYYY-MM-DD'|None, 原文|None)"""
    if v is None:
        return None, None
    s = str(v).strip()
    if not s:
        return None, None
    m = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat(), (s if not re.match(r"^\d{4}-\d{2}-\d{2}$", s) else None)
        except ValueError:
            return None, s
    m = re.match(r"^(\d{4})[-/.年](\d{1,2})月?$", s)
    if m:
        return None, s          # 只有年月 → 精度不足，留原文
    m = re.match(r"^(\d{4})$", s)
    if m:
        return None, s
    return None, s


def read_csv(p: Path):
    if not p.exists():
        return [], []
    with open(p, encoding="utf-8-sig", newline="") as f:
        r = list(csv.DictReader(f))
        f.seek(0)
        cols = next(csv.reader(f))
    return cols, r


def main() -> int:
    lines: list[str] = []
    stats = {"lib": 0, "contract": 0, "node": 0, "action": 0, "user": 0, "hm": 0, "ext": 0}
    lines.append("SET NAMES utf8mb4;")
    lines.append("SET FOREIGN_KEY_CHECKS = 0;")
    # 2026-11-14：ext_col 必须一起清 —— 它引用 lib，只清 lib 会留下指向不存在库的动态列，
    # 下一次导入建出 id=1 的新库时，这些旧动态列会"挂"到新库上，登记卡凭空多出栏位。
    lines.append("TRUNCATE TABLE ext_col; TRUNCATE TABLE header_map;"
                 " TRUNCATE TABLE node_payment; TRUNCATE TABLE node; TRUNCATE TABLE action;")
    lines.append("TRUNCATE TABLE contract; TRUNCATE TABLE lib; TRUNCATE TABLE app_user;"
                 " TRUNCATE TABLE notice; TRUNCATE TABLE node_request;")
    lines.append("SET FOREIGN_KEY_CHECKS = 1;")

    lib_id_of: dict[tuple[str, str], int] = {}
    contract_ref: dict[tuple[str, str, str], int] = {}   # (pool, lib, cid) -> contract.id
    next_cid = 1

    for pool, base in POOLS:
        if not base.exists():
            print(f"  跳过（不存在）: {base}")
            continue
        for lib_dir in sorted([d for d in base.iterdir() if d.is_dir()], key=lambda x: x.name):
            name = lib_dir.name
            stats["lib"] += 1
            lid = stats["lib"]
            lib_id_of[(pool, name)] = lid
            lines.append(
                f"INSERT INTO lib (id, pool, name, sort_no) VALUES ({lid}, {q(pool)}, {q(name)}, {lid});")

            # header_map（2026-11-14 新结构：一行 = 源表一列）
            # 旧版这里只写 (lib_id, field, raw) 且把 std 塞进 field —— 新表里 field 是
            # 动态列 key（x1..xN）、std 才是标准列名；照旧写法会写出 std=NULL 的行，
            # 结果是「表头字典读出来是空的」（界面：进度/类型/栏位全空，且不报错）。
            hm_p = lib_dir / "_header_map.json"
            if hm_p.exists():
                try:
                    hm = json.loads(hm_p.read_text(encoding="utf-8"))
                    _n = 0
                    _rh = hm.get("raw_headers")
                    if isinstance(_rh, list) and _rh:
                        for h in _rh:
                            raw = str(h.get("raw") or "").strip()
                            if not raw:
                                continue
                            std = str(h.get("std") or "").strip()
                            try:
                                idx = int(h.get("idx", 0))
                            except Exception:
                                idx = 0
                            if std:
                                lines.append(
                                    f"INSERT INTO header_map (lib_id, idx, raw, std, field) "
                                    f"VALUES ({lid}, {idx}, {q(raw)}, {q(std)}, NULL);")
                            else:
                                _n += 1
                                lines.append(
                                    f"INSERT INTO header_map (lib_id, idx, raw, std, field) "
                                    f"VALUES ({lid}, {idx}, {q(raw)}, NULL, {q(f'x{_n}')});")
                        stats["hm"] += len(_rh)
                    else:
                        # 兼容 v1 快照（没有 raw_headers）→ 只能拿到已映射列
                        for i, (std, raws) in enumerate((hm.get("columns") or {}).items()):
                            raw = raws[0] if isinstance(raws, list) and raws else str(raws)
                            lines.append(
                                f"INSERT INTO header_map (lib_id, idx, raw, std, field) "
                                f"VALUES ({lid}, {i}, {q(raw)}, {q(std)}, NULL);")
                            stats["hm"] += 1
                except Exception as e:
                    print(f"  ⚠ header_map 解析失败 {lib_dir.name}: {e}")

            # 动态列注册表（2026-11-14 入库，一张表两个 tbl 值）
            ec_p = lib_dir / "_ext_cols.json"
            if ec_p.exists():
                try:
                    ec = json.loads(ec_p.read_text(encoding="utf-8"))
                    for tbl in ("contracts", "receivables"):
                        for it in (ec.get(tbl) or []):
                            if not isinstance(it, dict):
                                continue
                            k = str(it.get("key") or "").strip()
                            if not k:
                                continue
                            lines.append(
                                f"INSERT INTO ext_col (lib_id, tbl, col_key, label, col_index) "
                                f"VALUES ({lid}, {q(tbl)}, {q(k[:32])}, "
                                f"{q(str(it.get('label') or '')[:255])}, "
                                f"{int(it.get('col_index') or 0)});")
                            stats["ext"] = stats.get("ext", 0) + 1
                except Exception as e:
                    print(f"  ⚠ _ext_cols.json 解析失败 {lib_dir.name}: {e}")

            # 合同
            cols, rows = read_csv(lib_dir / "contracts.csv")
            dyn = [c for c in cols if re.match(r"^x\d+$", c)]
            for r in rows:
                cid = str(r.get("contract_id") or "").strip()
                if not cid:
                    continue
                vals = []
                for f in CONTRACT_FIXED:
                    v = r.get(f)
                    if f in CONTRACT_NUM:
                        n = num(v)
                        vals.append("NULL" if n is None else f"{n:.2f}")
                    elif f in CONTRACT_DATE:
                        d, _raw = parse_date(v)
                        vals.append(q(d))
                    else:
                        vals.append(q(v))
                # 原始残缺日期
                sign_raw = parse_date(r.get("sign_date"))[1]
                acc_raw = parse_date(r.get("acceptance_date"))[1]
                extra = {k: r.get(k) for k in dyn if str(r.get(k) or "").strip()}
                extra_sql = q(json.dumps(extra, ensure_ascii=False)) if extra else "NULL"
                c_cols = ["id", "lib_id"] + CONTRACT_FIXED + ["sign_date_raw", "acceptance_date_raw", "extra"]
                cols_sql = ", ".join("`" + c + "`" for c in c_cols)
                vals_sql = ", ".join([str(next_cid), str(lid)] + vals
                                     + [q(sign_raw), q(acc_raw), extra_sql])
                lines.append(f"INSERT INTO contract ({cols_sql}) VALUES ({vals_sql});")
                contract_ref[(pool, name, cid)] = next_cid
                next_cid += 1
                stats["contract"] += 1

            # 节点
            ncols, nrows = read_csv(lib_dir / "receivables.csv")
            ndyn = [c for c in ncols if c not in NODE_FIXED and c not in ("contract_id",)]
            for r in nrows:
                cid = str(r.get("contract_id") or "").strip()
                nid = str(r.get("node_id") or "").strip()
                ref = contract_ref.get((pool, name, cid))
                if not ref or not nid:
                    continue
                nvals = []
                for f in NODE_FIXED:
                    v = r.get(f)
                    if f in NODE_NUM:
                        n = num(v)
                        nvals.append("NULL" if n is None else f"{n:.2f}")
                    elif f in NODE_DATE:
                        d, _ = parse_date(v)
                        nvals.append(q(d))
                    else:
                        nvals.append(q(v))
                due_raw = parse_date(r.get("due_date"))[1]
                nexs = {k: r.get(k) for k in ndyn if str(r.get(k) or "").strip()}
                nexs_sql = q(json.dumps(nexs, ensure_ascii=False)) if nexs else "NULL"
                is_ret = 1 if "质保" in str(r.get("desc") or "") else 0
                node_cols = ["contract_ref"] + [DB_COL.get(f, f) for f in NODE_FIXED]                             + ["due_date_raw", "is_retention", "extra"]
                cols_sql = ", ".join("`" + c + "`" for c in node_cols)
                vals_sql = ", ".join([str(ref)] + nvals + [q(due_raw), str(is_ret), nexs_sql])
                lines.append(f"INSERT INTO node ({cols_sql}) VALUES ({vals_sql});")
                stats["node"] += 1

    # 动作（池根 actions.csv）
    for pool, base in POOLS:
        ap = (ROOT / "台账" / "actions.csv") if pool == "ledger" else (ROOT / "台账" / "主表池" / "actions.csv")
        cols, rows = read_csv(ap)
        if not rows:
            continue
        for r in rows:
            aid = str(r.get("action_id") or "").strip()
            if not aid:
                continue
            vals = []
            for f in ACTION_FIXED:
                v = r.get(f)
                if f == "statute_interrupt":
                    vals.append("1" if str(v).strip().lower() in ("1", "true", "是") else "0")
                elif f in ("plan_date", "done_date"):
                    vals.append(q(parse_date(v)[0]))
                else:
                    vals.append(q(v))
            cid = str(r.get("contract_id") or "").strip()
            ref = next((v for (p, l, c), v in contract_ref.items() if c == cid), None)
            cols_sql = ", ".join("`" + c + "`" for c in (["contract_ref"] + ACTION_FIXED))
            vals_sql = ", ".join([str(ref) if ref else "NULL"] + vals)
            lines.append(f"INSERT INTO action ({cols_sql}) VALUES ({vals_sql});")
            stats["action"] += 1

    # 账号
    ucols, urows = read_csv(ROOT / "台账" / "users.csv")
    for r in urows:
        if not r.get("user_id"):
            continue
        f = ["user_id", "name", "account", "phone", "email", "pass_hash", "salt",
             "role", "zones", "owner_key", "status"]
        cols_sql = ", ".join("`" + c + "`" for c in f)
        vals_sql = ", ".join(q(r.get(k)) for k in f)
        lines.append(f"INSERT INTO app_user ({cols_sql}) VALUES ({vals_sql});")
        stats["user"] += 1

    # 通知（全局表）
    NCT = ["notice_id", "to_user", "kind", "title", "body", "link", "created_at", "read_at"]
    _, nrows = read_csv(ROOT / "台账" / "notices.csv")
    for r in nrows:
        if not r.get("notice_id"):
            continue
        lines.append("INSERT INTO notice (" + ", ".join(f"`{c}`" for c in NCT) + ") VALUES ("
                     + ", ".join(q(r.get(c)) for c in NCT) + ");")
        stats["notice"] = stats.get("notice", 0) + 1

    # 审核申请（全局表）
    RCT = ["request_id", "pool", "lib", "contract_id", "contract_name", "nodes_json",
           "status", "requester_id", "requester_name", "created_at",
           "reviewer_id", "reviewer_name", "reviewed_at", "note"]
    _, rrows = read_csv(ROOT / "台账" / "node_requests.csv")
    for r in rrows:
        if not r.get("request_id"):
            continue
        lines.append("INSERT INTO node_request (" + ", ".join(f"`{c}`" for c in RCT) + ") VALUES ("
                     + ", ".join(q(r.get(c)) for c in RCT) + ");")
        stats["request"] = stats.get("request", 0) + 1

    lines.append(
        f"INSERT INTO migration_log (source, rows_in, rows_out, note) VALUES "
        f"('CSV 全量迁移', {stats['contract']}, {stats['contract']}, "
        f"'库 {stats['lib']} / 节点 {stats['node']} / 动作 {stats['action']} / 账号 {stats['user']}');")

    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("已生成:", OUT)
    print(f"  库 {stats['lib']} | 合同 {stats['contract']} | 节点 {stats['node']} "
          f"| 动作 {stats['action']} | 账号 {stats['user']} | 表头映射 {stats['hm']} "
          f"| 动态列 {stats.get('ext',0)} "
          f"| 通知 {stats.get('notice',0)} | 审核 {stats.get('request',0)}")
    print(f"  SQL 行数: {len(lines)}  体积: {OUT.stat().st_size/1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
