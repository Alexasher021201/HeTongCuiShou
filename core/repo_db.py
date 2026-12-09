# -*- coding: utf-8 -*-
"""repo 的 MySQL 后端实现（2026-10-29 数据层迁移）

为什么单独一个模块：repo.py 是「唯一门」，把具体存储实现拆出来，
主文件保持轻量，切回 CSV 时只需不启用开关。

启用条件：环境变量 `HTCS_DB=mysql`（见 db.enabled()）。

读写语义与 CSV 完全对齐：
  · 读：按池取全表，返回 dict 列表，键名沿用 CSV 列名（x1..xN 从 extra 展开）
  · 写：整表覆盖语义 —— 按业务键 upsert，再删掉本次没出现的行
"""
from __future__ import annotations

import re

import json
from pathlib import Path

import db

# CSV 里 users / notices 等辅助表没有 zone/owner，读取时不做行过滤

# ---------------------------------------------------------------- 列长保护（2026-11-13）
# 实测事故：源表一行把合同额写成「(1)单项工程的，下浮率为30%(2)小散工程的，下浮率为15%」
# （33 字），导入时按「原文不能丢」塞进 amount_type（原 VARCHAR(32)）→ MySQL 抛 DataError
# → **整批 252 行全部回滚，接口 500，一条都没进**。
# 正确姿势是「坏一行不毁一批」：写入前按目标表的**真实列宽**逐行截断。
# 列宽从 information_schema 现读并缓存 —— 加列/改长度时自动跟上，不会与 DDL 漂移。
_COL_LIMITS: dict[str, dict[str, int]] = {}
CLIP_WARNINGS: list[str] = []


def _col_limits(table: str) -> dict[str, int]:
    if table in _COL_LIMITS:
        return _COL_LIMITS[table]
    out: dict[str, int] = {}
    try:
        for r in db.rows(
                "SELECT COLUMN_NAME AS c, CHARACTER_MAXIMUM_LENGTH AS n "
                "FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s "
                "AND CHARACTER_MAXIMUM_LENGTH IS NOT NULL", (table,)):
            out[str(r["c"])] = int(r["n"])
    except Exception:
        out = {}
    _COL_LIMITS[table] = out
    return out


def _clip_row(table: str, row: dict) -> dict:
    """把超长字符串按目标列宽截断（只动超长的，正常的原样返回）。"""
    lim = _col_limits(table)
    if not lim:
        return row
    for k, v in list(row.items()):
        n = lim.get(k)
        if n and isinstance(v, str) and len(v) > n:
            row[k] = v[:n]
            CLIP_WARNINGS.append(f"{table}.{k} 超 {n} 字（原 {len(v)} 字）已截断")
    return row


CONTRACT_COLS = [
    "id", "contract_id", "contract_no", "name", "counterparty", "cp_type", "amount", "sign_date",
    "delivery_date", "acceptance_date", "pay_term_days", "interest_clause",
    "dispute_clause", "arbitrator", "status", "amount_type",
    "progress", "source", "seq", "proj_type", "amount_all", "amount_cy",
    "paid_amount", "amount_orig", "invoice_unpaid", "unpaid_by_contract", "unpaid_by_invest",
    "collect_rate", "collect_rate_actual", "invoice_count", "last_invoice_date", "zone",
    "province", "city", "district",
    # owner 已从表和代码里删除（负责人功能 11-10 就下掉了）。
    # 留着会让 SELECT 去取一个不存在的列 → 整张合同表读不出行 → 首页报「合同不存在」。
    "company_id",
]
CONTRACT_NUM = {"amount", "amount_all", "amount_cy", "paid_amount", "amount_orig", "invoice_unpaid",
                "unpaid_by_contract", "unpaid_by_invest", "collect_rate", "collect_rate_actual"}
CONTRACT_DATE = {"sign_date", "delivery_date", "acceptance_date", "last_invoice_date"}
CONTRACT_INT = {"pay_term_days", "invoice_count"}
# NOT NULL 无显式默认的文本列：写库时空串不能落 NULL（否则 INSERT 撞 NOT NULL 约束，
# 手工登记留空省市区直接 IntegrityError）。这些列空值统一兜底 ""。
# ⚠️ 只这三列是 NOT NULL 文本列（information_schema 实测 2026-11-21）；以后再加 NOT NULL
# 文本列，必须同步加进这里，否则同款空值会再炸。
CONTRACT_NOTNULL_TEXT = {"province", "city", "district"}

# ============ 原文列（2026-11-21）============
# 一格里既能填数字也能填文字（「待定」「按实际结算」这类），靠双轨：
#   数值列（decimal/int/date）只放**能解析出来**的值，解析不出就是 NULL；
#   原文列（varchar）原样存用户/源表写的那串字，不为计算负责。
# 计算一律只读数值列 → 文字格自然不进合计；显示走「数值 or 原文」回落（见 _read_contracts）。
#
# ⚠️ 只登记**用户会手填**的列。unpaid_* / collect_rate* / invoice_count 是系统算出来的，
#    不开放手填，也就没有原文列 —— 想填文字请先确认那一列是不是该手填。
CONTRACT_RAW = {
    "amount": "amount_raw",
    "amount_orig": "amount_orig_raw",
    "amount_all": "amount_all_raw",
    "amount_cy": "amount_cy_raw",
    "paid_amount": "paid_amount_raw",
    "sign_date": "sign_date_raw",
    "delivery_date": "delivery_date_raw",
    "acceptance_date": "acceptance_date_raw",
    "last_invoice_date": "last_invoice_date_raw",
    "pay_term_days": "pay_term_days_raw",
}
RAW_TO_COL = {v: k for k, v in CONTRACT_RAW.items()}
# 用户会手填、因而允许出现文字的结构化列（server 端 _norm_edit_value 用它判断放行）
TEXT_OK_COLS = set(CONTRACT_RAW)


NODE_COLS = ["node_id", "contract_id", "desc", "amount", "due_date", "invoice_no",
             "request_date", "status", "paid_amount", "paid_attachment", "source"]
# contract_ref 是**内部主键**，不是业务列 —— 不落 CSV 表头、不进 extra JSON，
# 只在库模式读写时携带（编号允许重复，节点必须靠它定位到哪一份合同）。
NODE_EXTRA_SKIP = set(NODE_COLS) | {"contract_ref"}

ACTION_COLS = ["action_id", "contract_id", "node_id", "action_type", "plan_date",
               "done_date", "executor", "statute_interrupt", "confirmed_by", "note",
               "attachment"]


def pool_of(path: Path) -> str:
    """从表目录路径推池 key。

    2026-11-27 库概念下线：路径里可能还带历史库名段（`台账/库/<名>/`、
    `台账/主表池/库/<名>/`），一律**忽略**——池就是池，没有第二层。

        /app/台账/contracts.csv            → ledger
        /app/台账/库/任一库/contracts.csv   → ledger
        /app/台账/主表池/contracts.csv      → main
        /app/台账/池3/...                  → p3
    """
    parts = path.parts
    pool = "main" if "主表池" in parts else "ledger"
    if pool == "ledger":
        for _seg in parts:
            _m = re.fullmatch(r"池(\d+)", str(_seg))
            if _m and int(_m.group(1)) >= 3:
                return "p" + _m.group(1)
    return pool


def pool_scope(pool_key: str, company_id: str = "") -> str:
    """池归属的企业。显式给了就用；没给就查 `pool` 表 —— 唯一则用它，多个则返回空。

    为什么要这一步：`pool` 表主键是 (company_id, pool_key)，两家企业可以各有一个 `main`。
    读路径靠行级权限过滤，不强制企业；**写路径必须精确定位企业**，否则会跨企业删数据。
    """
    cid = str(company_id or "").strip()
    if cid:
        return cid
    try:
        cids = {str(r["company_id"]) for r in db.rows(
            "SELECT company_id FROM pool WHERE pool_key=%s", (pool_key,))}
    except Exception:
        return ""
    return cids.pop() if len(cids) == 1 else ""


def lib_of(path: Path) -> tuple[str, str | None]:
    """【历史脚本专用，运行时禁止调用】从 CSV 路径反推 (pool, 库名)。

    2026-11-27：库概念已下线，运行时一律用 `pool_of()`。保留本函数只为让
    `core/migrate_header_map.py` 这类一次性脚本还能 import —— 它们读的是旧表结构，
    阶段 2 删掉 `lib` 表后自然作废。**新代码不要再用它。**
    """
    pool = pool_of(path)
    parent = path.parent
    # 判定顺序（每条都是被实测坑出来的）：
    #   ① 池根自身：/app/台账/contracts.csv、/app/台账/主表池/contracts.csv
    #      —— 不判这条的话，父目录名「台账」会被当成库名，凭空建出一个空库「台账」
    #   ② 池结构下一层：/app/台账/库/contracts.csv、/app/台账/主表池/库/...
    #   ③ 库内：父父目录是「库」→ parent 就是库名（所以有库就叫「库」也不能只看名字）
    if parent.name in ("台账", "主表池"):
        return pool, None
    if parent.name == "库" and parent.parent.name in ("台账", "主表池"):
        return pool, None
    if parent.parent.name != "库":
        return pool, None          # 认不出的路径按池根处理，宁可读空也不乱建库
    return pool, parent.name


def _merge_extra(row: dict, extra) -> dict:
    if extra:
        try:
            d = json.loads(extra) if isinstance(extra, str) else extra
            for k, v in d.items():
                row[k] = "" if v is None else str(v)
        except Exception:
            pass
    return row


# ---------------------------------------------------------------- 读
# ---------------------------------------------------------------- 全局表（不分库）
NOTICE_COLS = ["notice_id", "to_user", "kind", "title", "body", "link", "created_at", "read_at"]
REQUEST_COLS = ["request_id", "pool", "lib", "contract_id", "contract_name", "nodes_json",
                "company_id",
                "status", "requester_id", "requester_name", "created_at",
                "reviewer_id", "reviewer_name", "reviewed_at", "note"]
# 企业删除申请（2026-11-10）：与 core/company_requests.py 的 COLS 一致
CO_REQUEST_COLS = ["request_id", "company_id", "company_name", "confirm_text", "snapshot",
                   "status", "requester_id", "requester_name", "created_at",
                   "reviewer_id", "reviewer_name", "reviewed_at", "note"]


def _read_simple(table: str, cols: list[str]) -> list[dict]:
    sql = "SELECT " + ", ".join(f"`{c}`" for c in cols) + f" FROM {table}"
    return [{c: ("" if r.get(c) is None else str(r.get(c))) for c in cols} for r in db.rows(sql)]


def _replace_simple(table: str, cols: list[str], key: str, rows: list[dict]) -> None:
    keep = []
    with db.tx() as c:
        with c.cursor() as cur:
            for r in rows:
                k = str(r.get(key) or "").strip()
                if not k:
                    continue
                keep.append(k)
                cur.execute(
                    f"INSERT INTO {table} (" + ", ".join(f"`{x}`" for x in cols) + ") VALUES ("
                    + ",".join(["%s"] * len(cols)) + ") ON DUPLICATE KEY UPDATE "
                    + ", ".join(f"`{x}`=VALUES(`{x}`)" for x in cols if x != key),
                    tuple(None if str(r.get(x) or "") == "" else str(r.get(x)) for x in cols))
            if keep:
                ph = ",".join(["%s"] * len(keep))
                cur.execute(f"DELETE FROM {table} WHERE `{key}` NOT IN ({ph})", tuple(keep))
            else:
                cur.execute(f"DELETE FROM {table}")


def read(path: Path, table: str) -> list[dict]:
    if table == "users":
        return _read_users()
    if table == "notices":
        return _read_simple("notice", NOTICE_COLS)
    if table == "node_requests":
        return _read_simple("node_request", REQUEST_COLS)
    if table == "company_requests":
        return _read_simple("company_request", CO_REQUEST_COLS)
    pool = pool_of(path)
    # 池根不再返回空。库概念下线后「池」就是唯一容器，
    # 原来那条「池根 == 空表、调用方拿池根+各库相加」的语义随之作废。
    if table == "contracts":
        return _read_contracts(pool)
    if table == "receivables":
        return _read_nodes(pool)
    if table == "actions":
        return _read_actions(pool)
    return []


def _read_contracts(pool: str) -> list[dict]:
    sel = ", ".join(f"c.`{c}`" for c in CONTRACT_COLS)
    # 原文列不在 CONTRACT_COLS 里（它不是业务字段，只是「显示回落」的备胎），
    # 统一按 CONTRACT_RAW 一张表选出来，避免每加一个字段就来这里补一句。
    sel_raw = ", ".join(f"c.`{c}`" for c in CONTRACT_RAW.values())
    # 不再 JOIN lib。作用域直接是 c.pool_key（动态列 xN 编号与池一一对应，
    # 换成池作用域后编号含义不变，extra 不需要迁移）。
    sql = (f"SELECT {sel}, {sel_raw}, c.extra, c.pool_key "
           f"FROM contract c WHERE c.pool_key=%s ORDER BY c.id")
    out = []
    for r in db.rows(sql, (pool,)):
        row = {}
        for c in CONTRACT_COLS:
            v = r.get(c)
            raw = r.get(c + "_raw") or ""
            # 数值列优先，取不到再回落原文 —— 这一格填的是「待定」时，
            # 数值列是 NULL，用户看到的就是他敲的那两个字，而不是空白。
            if c in CONTRACT_NUM:
                row[c] = db.num(v) or raw
            elif c in CONTRACT_DATE:
                row[c] = db.d(v) or raw
            elif c in CONTRACT_INT:
                row[c] = ("" if v is None else str(int(v))) or raw
            else:
                row[c] = "" if v is None else str(v)
        # 池 key（动态列作用域）随行走。写路径只取 CONTRACT_COLS + 原文列
        # 拼 SQL、extra 只收 xN 键，所以这个额外键不会被写回库。
        row["pool_key"] = str(r.get("pool_key") or pool)
        # 原文列也带进行里：写路径是「读整表 → 改一行 → 整表写回」，
        # 行里不带原文，写回时就会把别人的原文清空（`_write_contracts` 按列取值，
        # 取不到就写 ''）—— 2026-11-21 建这批列时就是这么差点踩掉的。
        for _rc in CONTRACT_RAW.values():
            row[_rc] = r.get(_rc) or ""
        out.append(_merge_extra(row, r.get("extra")))
    return out


def _read_nodes(pool: str) -> list[dict]:
    sql = ("SELECT n.node_id, n.contract_ref, c.contract_id, n.desc_text AS node_desc, n.amount, "
           "n.due_date, n.due_date_raw, n.invoice_no, n.request_date, n.status, n.paid_amount, "
           "n.paid_attachment, n.source, n.extra FROM node n "
           "JOIN contract c ON c.id=n.contract_ref "
           "WHERE c.pool_key=%s ORDER BY n.id")
    out = []
    for r in db.rows(sql, (pool,)):
        row = {
            "node_id": r.get("node_id") or "",
            "contract_id": r.get("contract_id") or "",
            "contract_ref": r.get("contract_ref") or 0,
            "desc": r.get("node_desc") or "",
            "amount": db.num(r.get("amount")),
            "due_date": db.d(r.get("due_date")) or (r.get("due_date_raw") or ""),
            "invoice_no": r.get("invoice_no") or "",
            "request_date": db.d(r.get("request_date")),
            "status": r.get("status") or "",
            "paid_amount": db.num(r.get("paid_amount")),
            "paid_attachment": r.get("paid_attachment") or "",
            # 来源（import=导入生成 / manual=界面新增），老数据为空按 import
            "source": (r.get("source") or "import"),
        }
        out.append(_merge_extra(row, r.get("extra")))
    return out


def _read_actions(pool: str) -> list[dict]:
    sql = ("SELECT a.action_id, a.contract_ref, a.contract_id, a.node_id, a.action_type, "
           "a.plan_date, a.done_date, "
           "a.executor, a.statute_interrupt, a.confirmed_by, a.note, a.attachment, a.extra "
           "FROM action a LEFT JOIN contract c ON c.id=a.contract_ref "
           "WHERE c.pool_key=%s ORDER BY a.id")
    out = []
    for r in db.rows(sql, (pool,)):
        row = {
            "action_id": r.get("action_id") or "",
            "contract_id": r.get("contract_id") or "",
            "contract_ref": r.get("contract_ref") or 0,
            "node_id": r.get("node_id") or "",
            "action_type": r.get("action_type") or "",
            "plan_date": db.d(r.get("plan_date")),
            "done_date": db.d(r.get("done_date")),
            "executor": r.get("executor") or "",
            "statute_interrupt": "true" if r.get("statute_interrupt") else "false",
            "confirmed_by": r.get("confirmed_by") or "",
            "note": r.get("note") or "",
            "attachment": r.get("attachment") or "",
        }
        out.append(_merge_extra(row, r.get("extra")))
    return out


def _read_users() -> list[dict]:
    sql = ("SELECT user_id, name, account, phone, email, pass_hash, salt, role, zones, "
           "owner_key, status, company_id FROM app_user ORDER BY user_id")
    return [{k: ("" if v is None else str(v)) for k, v in r.items()} for r in db.rows(sql)]


# ---------------------------------------------------------------- 写
def _f(x):
    """数值列落库值 → float / None。

    2026-11-21：**解析不出就返回 None，不再抛异常**。
    原文列（amount_raw 等）已经把那串文字完整存下来了，数值列留空正是我们要的语义
    （「待定」不参与合计）。原来这里 `float(s)` 会抛 ValueError，把整次保存打断，
    结果就是用户敲了「待定」点保存 → 报错 → 一栏都没落。
    """
    s = str(x if x is not None else "").strip().replace(",", "")
    if s in ("", "-", "—", "—"):
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _int_or_none(x):
    """整型列落库值 → int / None。同上：文字一律留空，不抛。"""
    s = str(x if x is not None else "").strip().replace(",", "")
    if s in ("", "-", "—"):
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _dt(x):
    s = str(x if x is not None else "").strip()
    return s if len(s) == 10 and s[4] == "-" and s[7] == "-" else None


# `DEFAULT_LIB` 与「手工登记」影子库一起删除。库概念下线后，
# 手工登记就是往当前池写一行，不再需要一个虚构的库名来当容器。


def _company_of_rows(pool: str, table: str, rows: list[dict]) -> str:
    """从待写的数据行反推企业归属（`pool_scope` 查不出唯一企业时的兜底）。

    合同行自带 company_id；节点/动作没有，按 `contract_ref` 反查合同。
    这是多企业场景的正确路径，单企业时走不到这里。
    """
    if table == "contracts":
        for r in rows:
            cid = str(r.get("company_id") or "").strip()
            if cid:
                return cid
        return ""
    for r in rows:
        try:
            ref = int(str(r.get("contract_ref") or "").strip() or 0)
        except (TypeError, ValueError):
            continue
        if not ref:
            continue
        cid = db.scalar("SELECT company_id FROM contract WHERE id=%s AND pool_key=%s",
                        (ref, pool), default="")
        if cid:
            return str(cid)
    return ""


def write(path: Path, table: str, rows: list[dict], replace_scope: dict | None = None) -> None:
    CLIP_WARNINGS.clear()
    if table == "users":
        _write_users(rows)
        return
    if table == "notices":
        _replace_simple("notice", NOTICE_COLS, "notice_id", rows)
        return
    if table == "node_requests":
        _replace_simple("node_request", REQUEST_COLS, "request_id", rows)
        return
    if table == "company_requests":
        _replace_simple("company_request", CO_REQUEST_COLS, "request_id", rows)
        return
    pool = pool_of(path)
    # 🚨 2026-11-06 事故护栏（库里删列后依然要守）：启动时 `_ensure_ledger_files()` 会给
    # 不存在的表「补空表」→ 调到这里且 rows=[]。空写入是"补文件头"，不是"把池清空"，
    # 必须直接丢弃（当年一次重启清空 261 条）。
    # ⚠️ 2026-12-09 补口子：调用方**显式声明了 replace_scope** 时，rows=[] 的语义是
    #    「把这个范围清空」，不是补空表 —— 典型就是删掉某合同最后一条动作日志：
    #    keep 为空 → 这里 return → 接口回 ok、库里还在（用户实测「提示已删除，刷新还在」）。
    #    所以带 scope 的空写入必须放行到下面的差集删除，只有无 scope 的才继续丢弃。
    if not rows and not replace_scope:
        return
    # 作用域 = (企业, 池)。企业取不到就拒绝写 —— 宁可报错，也不能
    # 用「只按 pool_key」的条件去删别家企业的同池数据。
    company_id = pool_scope(pool) or _company_of_rows(pool, table, rows)
    if not company_id:
        raise RuntimeError(
            f"写入被拒绝：池 {pool} 无法确定企业归属（pool 表里有多家企业用同名池）。"
            "写入必须显式指定 company_id。")
    if table == "contracts":
        _write_contracts(company_id, pool, rows)
    elif table == "receivables":
        _write_nodes(company_id, pool, rows, replace_scope)
    elif table == "actions":
        _write_actions(company_id, pool, rows, replace_scope)


# ---------------------------------------------------------------- 统一的「整表写回」语义
# 以前每张表各自写一套"UPSERT + 差集删除"，删除条件靠"本次行里有什么"推断。
# 一旦某个作用域内的行**全被删光**，条件就成了空集、语句被跳过 → 删不掉
# （实测：节点删空接口返回 removed 两条，库里还在）。
# 现在统一成三条规则：
#   1. UPSERT 永远做（按表声明的主键）；
#   2. 删除**只按声明的作用域**做：`replace_scope={"lib": True}` 或 `{"contract_refs": [...]}`；
#      · lib           —— 该**池**内、主键不在本次集合里的行（沿用 11-06 的护栏：本次行数 ≥ 池内现有行数）
#                         ⚠️ 键名沿用旧名 `lib`，语义已是「整个池」（2026-11-27 库概念下线）
#      · contract_refs —— 这些合同范围内、主键不在本次集合里的行（不受行数护栏限制）
#   3. 声明了作用域就**照删**，`keep` 为空即"清空该范围"——这正是"删光"该有的语义。
def _delete_not_in(cur, table: str, key_cols: tuple, keep_keys: list,
                   where: str, args: tuple) -> int:
    """删除 where 范围内、主键不在 keep_keys 的行。keep_keys 为空 = 清空该范围。"""
    sql = f"DELETE FROM {table} WHERE {where}"
    params = list(args)
    if keep_keys:
        if len(key_cols) == 1:
            head = f"`{key_cols[0]}`"
            holes = "(" + ",".join(["%s"] * len(keep_keys)) + ")"
            params.extend([k[0] if isinstance(k, (tuple, list)) else k for k in keep_keys])
        else:
            head = "(" + ",".join(f"`{c}`" for c in key_cols) + ")"
            one = "(" + ",".join(["%s"] * len(key_cols)) + ")"
            holes = "(" + ",".join([one] * len(keep_keys)) + ")"
            for k in keep_keys:
                params.extend(list(k))
        sql += f" AND {head} NOT IN {holes}"
    cur.execute(sql, tuple(params))
    return cur.rowcount


def _write_contracts(company_id: str, pool: str, rows: list[dict]) -> None:
    """整批 UPSERT 合同，作用域 = (企业, 池)。

    🚨 2026-11-13 事故修复：11-12 去掉 `uk_lib_cid` 唯一键后，这张表**只剩自增 id 一个唯一键**，
    而这里写库时又把 `id` 排除在列外 → `ON DUPLICATE KEY UPDATE` 永远不触发，
    每写一次就整库重新 INSERT 一遍。实测：保存一次节点，254 条变 508 条。
    现在**带上 id**：有 id 的行按键更新，没有 id 的行（新登记）交给 AUTO_INCREMENT。
    """
    _W = list(CONTRACT_COLS) + list(CONTRACT_RAW.values())   # 含 id（唯一键）+ 原文列
    with db.tx() as c:
        with c.cursor() as cur:
            for r in rows:
                r = _clip_row("contract", r)
                cid = str(r.get("contract_id") or "").strip()
                if not cid:
                    continue
                # 企业归属以本次写入的作用域为准：行里空着就补上，
                # 否则新登记/导入的行落库后 company_id 为空 → 所有账号都看不见。
                if not str(r.get("company_id") or "").strip():
                    r["company_id"] = company_id
                rid = int(str(r.get("id") or "").strip() or 0) or None
                vals = []
                for col in _W:
                    if col == "id":
                        vals.append(rid)
                        continue
                    if col in RAW_TO_COL:
                        # 原文列：只存字面，不管能不能解析（这就是它的全部职责）
                        vals.append(str(r.get(col) or "").strip()[:64])
                        continue
                    v = r.get(col)
                    if col in CONTRACT_NUM:
                        vals.append(_f(v))
                    elif col in CONTRACT_DATE:
                        vals.append(_dt(v))
                    elif col in CONTRACT_INT:
                        vals.append(_int_or_none(v))
                    else:
                        # NOT NULL 文本列（省/市/区）空串兜底 ""，其余可空文本列空串才落 NULL。
                        vals.append("" if col in CONTRACT_NOTNULL_TEXT and v == "" else
                                    (None if v == "" else str(v)))
                extra = {k: v for k, v in r.items()
                         if k.startswith("x") and k[1:].isdigit() and str(v or "").strip()}
                cols = ", ".join(f"`{x}`" for x in _W)
                ph = ",".join(["%s"] * len(_W))
                upd = ", ".join(f"`{x}`=VALUES(`{x}`)" for x in _W
                                if x not in ("id", "contract_id"))
                _head, _holes, _lead_vals = "pool_key", "%s", (pool,)
                cur.execute(
                    f"INSERT INTO contract ({_head}, {cols}, extra) "
                    f"VALUES ({_holes}, {ph}, %s) "
                    f"ON DUPLICATE KEY UPDATE pool_key=VALUES(pool_key), {upd}, "
                    f"extra=VALUES(extra)",
                    (*_lead_vals, *vals,
                     json.dumps(extra, ensure_ascii=False) if extra else None))
                # 新插入的行要把自增 id 写回内存行。
                # 否则同一请求里再写一次（如导入后做金额重算）仍认为它"没有 id" → 又 INSERT 一行。
                # 实测症状：导入 1 行偶尔出现 2 条合同。
                if rid is None:
                    _new = int(cur.lastrowid or 0)
                    if _new:
                        r["id"] = _new
            # 差集删除（统一走 _delete_not_in）：
            # 键优先用自增 id（唯一键），没拿到 id 的行用编号兜底（插入失败/异常行）。
            # 🚨 2026-11-06 护栏保留：只有「全量写」（本次行数 ≥ 池内现有行数）才允许删，
            # 局部写（只 append 自己那一行）一律只 UPSERT，绝不删别人的合同。
            _ids = [int(str(r.get("id"))) for r in rows
                    if str(r.get("id") or "").strip().isdigit()]
            _cids = [str(r.get("contract_id") or "").strip() for r in rows
                     if not str(r.get("id") or "").strip().isdigit()
                     and str(r.get("contract_id") or "").strip()]
            _scope_sql = "company_id=%s AND pool_key=%s"
            cur.execute(f"SELECT COUNT(*) AS n FROM contract WHERE {_scope_sql}",
                        (company_id, pool))
            _n_now = int((cur.fetchone() or {}).get("n") or 0)
            if (_ids or _cids) and (len(_ids) + len(_cids)) >= _n_now:
                if _ids:
                    _delete_not_in(cur, "contract", ("id",), _ids, _scope_sql,
                                   (company_id, pool))
                if _cids:
                    ph = ",".join(["%s"] * len(_cids))
                    cur.execute(f"DELETE FROM contract WHERE {_scope_sql} "
                                "AND contract_id NOT IN (" + ph + ")",
                                (company_id, pool, *_cids))
            elif not _ids and not _cids and _n_now == 0:
                cur.execute(f"DELETE FROM contract WHERE {_scope_sql}", (company_id, pool))


def _write_nodes(company_id: str, pool: str, rows: list[dict],
                 replace_scope: dict | None = None) -> None:
    # 编号 → 内部 id 的兜底映射。⚠️ 编号允许重复，这里**保留全部候选**：
    # 前是 `{cid: id}` 字典（后者覆盖前者），两条同编号合同的节点会被
    # 静默写到后一条上。正常路径已由行内 `contract_ref` 精确定位，这个映射只在
    # 回退（行里没有 contract_ref）时才用。
    _refs: dict[str, list[int]] = {}
    for r in db.rows("SELECT id, contract_id FROM contract WHERE company_id=%s AND pool_key=%s",
                     (company_id, pool)):
        _refs.setdefault(str(r["contract_id"]), []).append(int(r["id"]))
    keep = []
    with db.tx() as c:
        with c.cursor() as cur:
            for r in rows:
                r = _clip_row("node", r)
                nid = str(r.get("node_id") or "").strip()
                cid = str(r.get("contract_id") or "").strip()
                ref = int(str(r.get("contract_ref") or "").strip() or 0) or None
                if not ref:
                    cand = _refs.get(cid) or []
                    ref = cand[0] if cand else None      # 与 _alias_hit 的「取第一条」口径一致
                if not nid or not ref:
                    continue
                keep.append((ref, nid))
                extra = {k: v for k, v in r.items()
                         if k not in NODE_EXTRA_SKIP and str(v or "").strip()}
                cur.execute(
                    "INSERT INTO node (contract_ref, node_id, desc_text, amount, due_date, "
                    "invoice_no, request_date, status, paid_amount, paid_attachment, source, extra) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE desc_text=VALUES(desc_text), amount=VALUES(amount), "
                    "due_date=VALUES(due_date), invoice_no=VALUES(invoice_no), "
                    "request_date=VALUES(request_date), status=VALUES(status), "
                    "paid_amount=VALUES(paid_amount), paid_attachment=VALUES(paid_attachment), "
                    "source=VALUES(source), extra=VALUES(extra)",
                    (ref, nid, r.get("desc") or None, _f(r.get("amount")), _dt(r.get("due_date")),
                     r.get("invoice_no") or None, _dt(r.get("request_date")),
                     r.get("status") or None, _f(r.get("paid_amount")),
                     r.get("paid_attachment") or None,
                     (str(r.get("source") or "").strip() or "import"),
                     json.dumps(extra, ensure_ascii=False) if extra else None))
            # 期初回款**不在这里插** —— 用户口径是「放进统一收款入口」。
            # 存储层只负责写节点本身（paid_amount 由导入方写 0），期初明细由
            # `server._record_opening_payments()` 走 `_record_payment()` 落库。
            # 在这里直插 SQL 等于又开一个写入口，正是 11-14 那次账差的老病因。
            # 整库删空时 keep 为空 → 下面那条 DELETE 不会执行 → 节点删不掉。
            # 由调用方显式传「这些合同一个节点都不留」，这里按合同精确清空（只清没被保留的）。
            # ---- 差集删除（统一走 _delete_not_in），两个作用域可同时声明 ----
            _scope = replace_scope or {}
            # ① 合同维度：显式声明"这些合同的节点由本次集合决定"，keep 为空就清空它们
            _refs_scope = []
            for _x in (_scope.get("contract_refs") or []):
                try:
                    _v = int(_x)
                except (TypeError, ValueError):
                    continue
                if _v and _v not in _refs_scope:
                    _refs_scope.append(_v)
            if _refs_scope:
                _ph = ",".join(["%s"] * len(_refs_scope))
                _delete_not_in(cur, "node", ("contract_ref", "node_id"), keep,
                               f"contract_ref IN ({_ph})", tuple(_refs_scope))
            # ② 池维度：**必须显式声明** `{"lib": True}` 才整池收敛；
            # 另外加一道行数护栏：本次行数 ≥ 池内现有行数才允许删（与 repo.py 注释里的规则一致）。
            # 🚨 2026-11-19 事故：原来写的是 `if keep or _scope.get("lib")` ——
            # 只要本次有节点就整库删差集。实测导入一份「只有 1 条合同」的 xlsx，
            # 把同库另外 249 条合同的节点全删了（节点 250 → 1），且接口回 ok、无任何提示。
            # 导入是「追加/更新」，绝不能顺手清理别人的节点；真要清池由调用方显式声明。
            # ⚠️ `{"lib": True}` 这个键名保留不变：调用方（server）还在传，改名纯属自找麻烦。
            _existing = 0
            _scope_sql = "company_id=%s AND pool_key=%s"
            try:
                cur.execute("SELECT COUNT(*) AS n FROM node WHERE contract_ref IN "
                            "(SELECT id FROM contract WHERE " + _scope_sql + ")",
                            (company_id, pool))
                _row = cur.fetchone()
                # ⚠️ 这个游标返回**字典**（DictCursor），按元组取会抛异常 → 被 except 吞成 0，
                # 护栏就永远失效（实测：existing 一直 0，于是每次都整库删）。
                if isinstance(_row, dict):
                    _existing = int(list(_row.values())[0] or 0)
                elif _row:
                    _existing = int(_row[0] or 0)
            except Exception as e:
                print("[warn] 读取池内节点数失败：", e, file=__import__("sys").stderr)
            if _scope.get("lib") or (keep and len(keep) >= _existing):
                _delete_not_in(cur, "node", ("contract_ref", "node_id"), keep,
                               "contract_ref IN (SELECT id FROM contract WHERE "
                               + _scope_sql + ")", (company_id, pool))


def _write_actions(company_id: str, pool: str, rows: list[dict],
                   replace_scope: dict | None = None) -> None:
    # 同 _write_nodes：编号可重复，映射保留候选列表，精确值走行内 contract_ref。
    # 兜底映射**必须限定本池本企业** —— 原来是全库 `SELECT id, contract_id`，
    # 编号撞上别的企业/别的池时，没带 ref 的行会静默写到那份合同上（跨企业写脏数据）。
    _refs: dict[str, list[int]] = {}
    for r in db.rows("SELECT id, contract_id FROM contract WHERE company_id=%s AND pool_key=%s",
                     (company_id, pool)):
        _refs.setdefault(str(r["contract_id"]), []).append(int(r["id"]))
    keep = []
    with db.tx() as c:
        with c.cursor() as cur:
            for r in rows:
                r = _clip_row("action", r)
                aid = str(r.get("action_id") or "").strip()
                if not aid:
                    continue
                keep.append(aid)
                cid = str(r.get("contract_id") or "").strip()
                cref = int(str(r.get("contract_ref") or "").strip() or 0) or None
                if not cref:
                    cand = _refs.get(cid) or []
                    cref = cand[0] if cand else None
                si = 1 if str(r.get("statute_interrupt", "")).lower() in ("1", "true", "是") else 0
                cur.execute(
                    "INSERT INTO action (action_id, contract_ref, contract_id, node_id, action_type, "
                    "plan_date, done_date, executor, statute_interrupt, confirmed_by, note, attachment) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE contract_ref=VALUES(contract_ref), "
                    "contract_id=VALUES(contract_id), node_id=VALUES(node_id), "
                    "action_type=VALUES(action_type), plan_date=VALUES(plan_date), "
                    "done_date=VALUES(done_date), executor=VALUES(executor), "
                    "statute_interrupt=VALUES(statute_interrupt), "
                    "confirmed_by=VALUES(confirmed_by), note=VALUES(note), "
                    "attachment=VALUES(attachment)",
                    (aid, cref, cid or None, r.get("node_id") or None,
                     r.get("action_type") or None, _dt(r.get("plan_date")), _dt(r.get("done_date")),
                     r.get("executor") or None, si, r.get("confirmed_by") or None,
                     r.get("note") or None, r.get("attachment") or None))
            # 原来写的是 `if keep:` —— 删掉**最后一条**动作时 keep 为空，
            # 这条 DELETE 直接被跳过，接口回 ok 但库里还在（删除功能一直是坏的）。
            # 与节点同语义：只按调用方声明的范围做差集，没声明就只 UPSERT 不删。
            _scope = replace_scope or {}
            _refs_scope = []
            for _x in (_scope.get("contract_refs") or []):
                try:
                    _v = int(_x)
                except (TypeError, ValueError):
                    continue
                if _v and _v not in _refs_scope:
                    _refs_scope.append(_v)
            if _refs_scope:
                _ph = ",".join(["%s"] * len(_refs_scope))
                _delete_not_in(cur, "action", ("action_id",), keep,
                               f"contract_ref IN ({_ph})", tuple(_refs_scope))


def _write_users(rows: list[dict]) -> None:
    keep = []
    with db.tx() as c:
        with c.cursor() as cur:
            for r in rows:
                uid = str(r.get("user_id") or "").strip()
                if not uid:
                    continue
                keep.append(uid)
                cur.execute(
                    "INSERT INTO app_user (user_id, name, account, phone, email, pass_hash, salt, "
                    "role, zones, owner_key, status, company_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE name=VALUES(name), account=VALUES(account), "
                    "phone=VALUES(phone), email=VALUES(email), pass_hash=VALUES(pass_hash), "
                    "salt=VALUES(salt), role=VALUES(role), zones=VALUES(zones), "
                    "owner_key=VALUES(owner_key), status=VALUES(status), "
                    "company_id=VALUES(company_id)",
                    (uid, r.get("name") or "", r.get("account") or "", r.get("phone") or "",
                     r.get("email") or "", r.get("pass_hash") or "", r.get("salt") or "",
                     r.get("role") or "clerk", r.get("zones") or "",
                     r.get("owner_key") or "", r.get("status") or "active",
                     (r.get("company_id") or None)))
            if keep:
                ph = ",".join(["%s"] * len(keep))
                cur.execute(f"DELETE FROM app_user WHERE user_id NOT IN ({ph})", tuple(keep))
