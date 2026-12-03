# -*- coding: utf-8 -*-
"""导入域：一键导入 / 预演 / 表头字典 / 动态列（2026-12-03 第 2 步·第四批）

搬来的主体：

    _import_table_locked(361 行)   真正落库的那一段（第 1 步已经拆出 4 个子函数）
    api_import / api_import_preview  一键导入入口 / 只读预演
    _save_header_map / _load_header_map  表头字典（「导入多少表头露多少表头」的依据）
    _ext_cols_from_header / _register_ext_cols  动态列（只增不减，每池各一份）
    _decode_upload / _cols_from_override / _detect_kind  上传解析 / 列映射 / 表类型判定
    _IMPORT_FIELDS / _IMPORT_FIELD_HINTS  字段中文名与说明（唯一真源）
    _record_opening_payments / _sync_contract_money_bulk  导入后的期初明细与金额同步

⚠️ 导入是**纯追加**语义（2026-10-20 用户口径）：不查重、不覆盖、不跳过，每行都新建，
编号冲突自动顺延。重新导入相同数据会再建一条 —— 这是设计，不是 bug。

⚠️ 快照只能覆盖 `api_import_preview`（只读预演）。`api_import` 真正落库的路径
必须人工导一张表验证。
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import attach_store
import auth
import company_requests as CQ
import config_loader
import ledger as L
import notices as N
import repo
import repo_db
import table_io
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.contracts import (_AMOUNT_NEW_COLS, _DATE_FIELDS, _INT_NEW_COLS, _STD_OF_HDR_CACHE,
                           _alloc_cid, _header_map_file, _header_map_in_db, _hkey, _hkey_raw,
                           _load_raw_headers, _map_columns, _next_cid, _scope_of_dir)
from api.nodes import _next_node_id, _recalc_contract_money, _record_payment
from api.settings import _zone_values

from api_base import (ROOT, POOL_DIR, NODE_ATTACH_COL, _POOL_KEY_RE, _UNIT_SCALES, _vis_cache, _alias_hit, _attach_safe_name, _contract_ref_of, _contract_row_for_write, _current_company_id, _db_pool_rows, _default_company_id, _ensure_contract_visible, _ensure_pool_files, _ext_col_keys, _guard_contract_write, _key_aliases, _ledger_denied, _norm_pool, _num_norm, _pool_dir, _pool_of_dir, _pools_for, _ref_int, _strip_num_symbols, _vis_pair, _visible_cids, _visible_refs, _date_norm, _dec_or_zero, _is_retention, _load_all, _read_csv_dicts, _ensure_ledger_files)

RUNTIME = ROOT / "runtime"


def _normalize_node_ids() -> int:
    """把节点编号规范成 `{合同编号}#{合同id}-{序号}`（幂等，已是新格式的跳过）。

    为什么需要：导入时合同 id 还没生成，节点只能先写 `{合同编号}-01`；
    合同落库后再补上 `#{id}`，这样同编号的两份合同（009）节点不再同名。
    收款明细与动作里的 node_id 一并同步，避免关联断掉。
    """
    try:
        import repo_db
    except Exception:
        return 0
    fixed = 0
    with repo_db.db.tx() as conn:
        cur = conn.cursor()
        for table, col in (("node", "node_id"), ("node_payment", "node_id"), ("action", "node_id")):
            cur.execute(
                f"UPDATE `{table}` t JOIN contract ct ON ct.id = t.contract_ref "
                f"SET t.`{col}` = CONCAT(ct.contract_id, '#', ct.id, '-', SUBSTRING_INDEX(t.`{col}`, '-', -1)) "
                f"WHERE t.`{col}` IS NOT NULL AND t.`{col}` <> '' AND t.`{col}` NOT LIKE '%#%'")
            fixed += cur.rowcount or 0
    return fixed


def _has_payment(cur, creg: int, nid: str) -> bool:
    """该节点有没有收款明细（判断"这笔已收是不是已经落成流水了"）。"""
    cur.execute("SELECT 1 FROM node_payment WHERE contract_ref=%s AND node_id=%s LIMIT 1",
                (creg, nid))
    return cur.fetchone() is not None


def _record_opening_payments(items: list[dict],
                             note: str = "期初：导入时源表回款汇总（无逐笔日期）") -> int:
    """导入后，把源表的「已回款金额」按**统一收款入口**落成一条条期初明细。

    `items` = `[{contract_ref, node_id, amount}]`；已有明细的节点跳过（幂等）。
    一条事务批量写入 —— 既有统一入口的语义，又不必开 252 个事务。
    失败不抛（导入不能因为期初而整批失败），返回成功写入的条数。
    """
    if not items:
        return 0
    import repo_db
    created_count = 0
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                for item in items:
                    try:
                        creg = int(item.get("contract_ref") or 0)
                        nid = str(item.get("node_id") or "")
                        pay_amount = Decimal(str(item.get("amount") or "0"))
                    except Exception:
                        continue
                    if not creg or not nid or pay_amount <= 0:
                        continue
                    if _has_payment(cur, creg, nid):
                        continue
                    _record_payment(cur, creg, nid, pay_amount, None, note, "import")
                    created_count += 1
    except Exception:
        return created_count
    return created_count


def _sync_contract_money_bulk(d: Path) -> int:
    """把某库**所有**合同的金额列按节点重算一次（导入末尾调用）。

    与单笔版 `_sync_contract_money` 同一口径 —— 都走 `_recalc_contract_money`，
    只是"读一次、全算、写一次"，避免 252 个合同各读写一遍。
    返回有改动的合同数。

    2026-11-14：配合「已收只认明细」——导入时节点已收先写 0，期初明细落库后
    由这里把合同级已收改回**推导值**（而不是继续抄源表那个数）。
    """
    import repo
    try:
        contract_rows = repo.read_table(d / "contracts.csv", unscope=True)
        node_rows = repo.read_table(d / "receivables.csv", unscope=True)
    except Exception:
        return 0
    if not contract_rows:
        return 0
    changed_count = 0
    for contract_row in contract_rows:
        try:
            result = _recalc_contract_money(contract_row, node_rows,
                                            _ref_int(contract_row.get("id")))
        except Exception:
            continue
        if result.get("changed"):
            changed_count += 1
    if changed_count:
        try:
            repo.write_csv(d / "contracts.csv",
                           L.merge_ledger_header(L.CONTRACT_COLS, d / "contracts.csv",
                                                 _ext_col_keys("contracts", d)), contract_rows)
        except Exception:
            return 0
    return changed_count


def _load_header_map(d=None) -> dict:
    """读表头快照 → {标准列: [源表头原文, ...]}。缺失 / 损坏 / 形状不对 → {}（绝不抛错）。

    2026-11-14：MySQL 模式唯一来源是 `header_map` 表；文件分支仅给 CSV 兼容模式。
    2026-11-27：作用域从 lib_id 换成 (企业, 池)。
    """
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool:
            return {}
        try:
            where, args = ["std IS NOT NULL", "pool_key=%s"], [pool]
            if cid:
                where.append("company_id=%s")
                args.append(cid)
            rows = repo_db.db.rows(
                "SELECT std, raw FROM header_map WHERE " + " AND ".join(where)
                + " ORDER BY idx, id", tuple(args))
        except Exception:
            return {}
        out: dict[str, list[str]] = {}
        for row in rows:
            std_name = str(row.get("std") or "").strip()
            raw_name = str(row.get("raw") or "").strip()
            if std_name and raw_name:
                out.setdefault(std_name, []).append(raw_name)
        return out
    try:
        with _header_map_file(d).open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    cols = data.get("columns") if isinstance(data, dict) else None
    if not isinstance(cols, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in cols.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, list):
            out[k] = [str(x) for x in v]
        else:
            out[k] = [str(v)] if v else []
    return out


def _save_header_map(cols: list[tuple[int, str]], header_row: list[str], source: str = "",
                     d=None) -> list[str]:
    """把本次导入的表头并入本库的「列档案」；返回告警列表（**不再静默失败**）。

    - `cols`       = `_map_columns` 的产物 `[(列位置, 标准列)]`
    - `header_row` = 表头行原文（用它把「标准列」还原成用户看得懂的源表头）

    ⚠️ 2026-11-23 重写（原因见下），三条不变量：
      ① **`idx` 只表示展示顺序，不再是源表物理列号**。多工作表导入全部落进同一个库
         （server.py:9352 起），不同 sheet 的物理列号本来就不可比；旧代码把旧 `idx`
         原样留下，于是同一 `idx` 上挂两列（实测：idx=4 =「项目来源」+「建设单位联系人」）。
         现在改为「库内首次出现顺序」稳定分配，永不复用、永不冲突。
      ② **本函数不再编动态列 key（`xN`）**。key 的唯一来源是 `ext_col` 注册表
         （`_ext_cols_from_header` 分配、只增不减）。旧的 `dynamic_index` 按列表顺序重编号，
         与注册表两套规则；只要表头少一列/换顺序，`header_map.field` 就整体错位一格
         （实测 3/3 条不一致），界面显示名挂到别人的列上。`field` 列现在**停写**，
         读路径也已改为查 `ext_col`（`L.ext_col_map`）。
      ③ 合并只按**归一化表头名**去重：本次出现的列以本次为准（原文、标准列升级），
         本次没出现的列**保留**（分批导入同一张表不能把前一批的列弄丢）。

    同名列：同一张表里两列都叫「备注」时，映射只认第一列，第二条返回告警；
    值不会丢 —— `_ext_cols_from_header` 会给第二列单独分配 key。
    """
    warns: list[str] = []
    std_by_idx = {idx: std for idx, std in cols}
    # ---- 本次表头：按列序整理，同名列只登记第一条
    cur_rows: list[dict] = []
    seen_label: dict[str, int] = {}
    for i, cell in enumerate(header_row or []):
        raw = str(cell).strip()
        if not raw:
            continue
        key = _hkey_raw(raw) or raw
        if key in seen_label:
            warns.append(f"表头有重复列名「{raw}」（第 {seen_label[key] + 1} 列与第 {i + 1} 列）："
                         f"列映射只认第一列，第二列按独立数据列保存，值不会丢")
            continue
        seen_label[key] = i
        cur_rows.append({"raw": raw, "std": std_by_idx.get(i, "")})
    if not cur_rows:
        return warns

    # ---- 与已有列档案合并
    prev = _load_raw_headers(d)
    prev_by_key: dict[str, dict] = {}
    for r in prev:
        prev_by_key.setdefault(_hkey_raw(r.get("raw", "")) or str(r.get("raw") or ""),
                               {"idx": int(r.get("idx") or 0),
                                "raw": str(r.get("raw") or ""),
                                "std": str(r.get("std") or "")})
    next_idx = max([r["idx"] for r in prev_by_key.values()], default=-1) + 1
    merged: list[dict] = []
    for row in cur_rows:
        key = _hkey_raw(row["raw"]) or row["raw"]
        old = prev_by_key.pop(key, None)
        if old is not None:
            old["raw"] = row["raw"]                       # 原文以本次为准（换行/写法可能变了）
            if row["std"]:
                old["std"] = row["std"]                   # 本次升级成标准列 → 记住
            merged.append(old)
        else:
            merged.append({"idx": next_idx, "raw": row["raw"], "std": row["std"]})
            next_idx += 1
    merged.extend(prev_by_key.values())                   # 本批没出现的列：保留
    merged.sort(key=lambda r: r["idx"])                   # 稳定排序，保持历史顺序

    # ---- 不变量①：idx 必须唯一。历史脏数据（重复列序）在这里就地自愈
    if len({r["idx"] for r in merged}) != len(merged):
        for i, r in enumerate(merged):
            r["idx"] = i
        warns.append("表头列序存在重复（历史脏数据），已按首次出现顺序重新编号")

    # ---- 幂等：内容没变就不写
    if merged == [{"idx": int(r.get("idx") or 0), "raw": str(r.get("raw") or ""),
                   "std": str(r.get("std") or "")} for r in prev]:
        return warns

    # 2026-11-14：MySQL 模式写 `header_map` 表（唯一真相源），不再落 json 文件。
    # 行 = 源表一列：idx（库内展示序号）/ raw（原名）/ std（标准列，动态列为 NULL）/
    # field（**停写**：动态列 key 只认 ext_col 注册表，这里一律 NULL）。
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool or not cid:
            return warns + ["表头映射未保存：定位不到所属池，本次导入的列名可能显示不对"]
        # 2026-11-23：`field` 不再由本函数编号，但**必须保留历史值** ——
        # 回退到 1.2.133 时旧代码仍读 `field`，清成 NULL 会让动态列取值全空
        # （表现就是「状态全变待审核」，也就是我们要修的那个症状）。
        prev_field: dict[str, str] = {}
        _scope_sql = "company_id=%s AND pool_key=%s"
        try:
            for _r in repo_db.db.rows(
                    f"SELECT raw, field FROM header_map WHERE {_scope_sql} "
                    "AND field IS NOT NULL", (cid, pool)):
                prev_field[str(_r["raw"])] = str(_r["field"])
        except Exception:
            prev_field = {}
        header_rows = [(cid, pool, r["idx"], r["raw"][:255], (r["std"] or None),
                        prev_field.get(r["raw"]))
                       for r in merged if r["raw"]]
        try:
            with repo_db.db.tx() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"DELETE FROM header_map WHERE {_scope_sql}", (cid, pool))
                    if header_rows:
                        cur.executemany(
                            "INSERT INTO header_map (company_id, pool_key, idx, raw, std, field) "
                            "VALUES (%s,%s,%s,%s,%s,%s)", header_rows)
                    # 2026-11-27：`lib.source_file` 不再记录（用户口径：导入来源不要了）。
                    # 一池一库时它本来就只能存「最近一次导入的文件名」，没有决策价值。
        except Exception as exc:
            # 不再 `except: pass` —— 写失败必须让用户看见（这次故障就是脏了没人知道）
            return warns + [f"表头映射未写入（{type(exc).__name__}: {exc}）："
                            f"本批数据的列名可能与源表不一致，请把这条反馈给管理员"]
        try:
            _STD_OF_HDR_CACHE.clear()
            # 2026-11-24：动态列 key 的缓存搬到了 ledger（按库缓存），一并失效
            L.clear_ext_col_cache()
        except Exception:
            pass
        return warns

    # CSV 兼容模式（已下线，保留兜底）：columns 由 merged 反推
    columns: dict[str, list[str]] = {}
    for r in merged:
        if r["std"]:
            columns.setdefault(r["std"], []).append(r["raw"])
    payload = {"version": 2, "imported_at": datetime.now().isoformat(timespec="seconds"),
               "source": str(source or ""), "columns": columns, "raw_headers": merged}
    try:
        L.write_text_atomic(_header_map_file(d),
                            json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        return warns + [f"表头映射未写入（{type(exc).__name__}: {exc}）"]
    return warns


def _ext_cols_from_header(table: str, header_row: list[str], mapped_idxs: set[int],
                          ledger_dir: Path | None = None) -> list[dict]:
    """表头里「未映射到标准列」的列 → 动态列规格 `[{key,label,idx}]`（按列序）。

    同 label 复用已注册 key（跨批次/跨文件稳定，值可被同名整行刷新正确覆盖）；
    新 label 分配 `x{全局递增序号}`。返回的 key 就是台账列名（写盘 / 读 / 筛统一用它）。
    `ledger_dir`：动态列注册表所在目录（润达池 / 晨越池各一份，2026-10-20 双池隔离）。
    """
    if not header_row:
        return []
    cur = L.load_ext_cols(ledger_dir)
    # 2026-10-23 修复：label 比对必须**去掉所有空白（含换行）**。
    # 原来用原始 label 比对，于是同一列只因源表里换行位置不同就被当成两列：
    #   「项目概况\n（规模）」→ x10 ；「项目概况（规模）」→ x39 ；「项目概况」→ x49
    #   「中标通知书时间」→ x12 ；「中标通\n知书时间」→ x34
    # 用户实测：源表 22 个表头，导入后变成 66 个 —— 就是这种重复注册累积出来的。
    def _nk(s) -> str:
        return re.sub(r"\s+", "", str(s or ""))

    label2key: dict[str, str] = {}
    maxn = 0
    for items in cur.values():
        for it in items:
            label2key.setdefault(_nk(it.get("label")), str(it.get("key", "") or ""))
            m = re.fullmatch(r"x(\d+)", str(it.get("key", "") or ""))
            if m:
                maxn = max(maxn, int(m.group(1)))
    out: list[dict] = []
    used_in_batch: set[str] = set()
    for idx, cell in enumerate(header_row):
        raw = str(cell or "").strip()
        if not raw or idx in mapped_idxs:
            continue
        nk = _nk(raw)
        key = label2key.get(nk)
        # 2026-11-23：同一张表里两列同名（如两个「备注」）→ 第二列**必须单独一个 key**。
        # 原来复用同一个 key，第二列的值会直接覆盖第一列（实测：两列都拿到 x3，静默丢数据）。
        # 现在第二列新分配一个 key：值各自保留，界面上两列同名由导入结果里的告警提示。
        if not key or nk in used_in_batch:
            maxn += 1
            key = f"x{maxn}"
            label2key.setdefault(nk, key)      # 首条登记；重复出现的不覆盖首条
        used_in_batch.add(nk)
        out.append({"key": key, "label": raw, "idx": idx})
    return out


def _register_ext_cols(table: str, specs: list[dict], ledger_dir: Path | None = None) -> None:
    """把新发现的动态列合并进注册表（只增不减；已有 key 不动）。附属产物，失败静默。"""
    if not specs:
        return
    data = L.load_ext_cols(ledger_dir)
    items = list(data.get(table, []))
    have = {str(it.get("key", "") or "") for it in items}
    changed = False
    for sp in specs:
        k = str(sp.get("key", "") or "")
        if not k or k in have:
            continue
        items.append({"key": k, "label": str(sp.get("label", "") or ""),
                      "col_index": int(sp.get("idx", 0) or 0)})
        have.add(k)
        changed = True
    if changed:
        data[table] = items
        L.save_ext_cols(data, ledger_dir)


# 「字段也是同步导入的表格的，就是表头有的修改节点里面也有对应的栏」——
#   修改模块露出的栏目 = 该合同在导入时**实际映射到的标准列**（映射真源见 _HEADER_ALIASES）。
# 2026-10-17 用户口径（推翻上一版「只读」）：
#   「都改成可填的 …… 其他栏都支持手动更改数据，更改完数据以后点击同步就会同步到该项目」
#   → 台账扩列到源表全量表头（`L.CONTRACT_COLS` 29 列），下表 18 栏**全部可编辑可写回**。
#   「自动填入」只发生在「项目名称」栏：选中项目 → 其余栏自动回填该合同当前值。
EDITABLE_COLS: tuple[str, ...] = (
    "name", "counterparty", "cp_type", "amount", "sign_date", "delivery_date",
    "acceptance_date", "pay_term_days", "interest_clause", "dispute_clause",
    "arbitrator", "status", "amount_type", "progress",
    # 2026-10-17 新增 12 栏 —— 与导入表 18 栏一一对应（台账 `CONTRACT_COLS` 已同步扩列）。
    "seq", "proj_type", "amount_all", "amount_cy", "paid_amount", "invoice_unpaid",
    "unpaid_by_contract", "unpaid_by_invest", "collect_rate", "collect_rate_actual",
    "invoice_count", "zone",
    # 2026-10-23：责任人 —— 三级权限的判据之一（项目负责人只看自己录入的）
)


# 由金额/节点**推导**出来的四列（2026-11-25 用户口径「一份数据、别处引用」）：
# 它们永远是「合同额 − 已收」和「已收 ÷ 合同额」的函数，写在合同表上也会被下次重算覆盖，
# 手填只会得到"改了没反应"。界面上按只读回显（`editable=False` → 前端画在只读区），
# 接口也一并拒绝写（界面拦得住 ≠ 接口拦得住）。
_DERIVED_MONEY_COLS = ("unpaid_by_contract", "unpaid_by_invest",
                       "collect_rate", "collect_rate_actual")
EDIT_COL_CN: dict[str, str] = {
    "name": "项目名称", "counterparty": "甲方全称", "cp_type": "业主类型",
    "amount": "合同金额", "sign_date": "签订日期", "delivery_date": "交付日期",
    "acceptance_date": "验收合格日", "pay_term_days": "约定付款期限",
    "interest_clause": "逾期利率条款", "dispute_clause": "争议解决方式",
    "arbitrator": "仲裁机构", "status": "合同状态", "amount_type": "金额性质",
    "progress": "项目进度",
    # 中文名一律取**源表头原文**（用户从那张表来，两卡显示名必须一致）。
    "seq": "序号", "proj_type": "项目类型", "amount_all": "全部合同金额",
    "amount_cy": "晨越合同金额", "paid_amount": "已回款金额",
    "invoice_unpaid": "已开票未回款",
    "unpaid_by_contract": "未收款金额（依据合同额）",
    "unpaid_by_invest": "未收款金额（依据实际投资额）",
    "collect_rate": "回款率", "collect_rate_actual": "回款率（实际）",
    "invoice_count": "开票笔数", "zone": "所属片区",
}
# 「台账里已有值的去重列表」表达不出全部合法取值的枚举列 → 补上固定预设（并集）。
# 用户口径：这些栏「只支持自定义搜索选择 + ▾ 二级菜单按钮选择」，预设即菜单里的常选项。
# 2026-11-23：`zone` **已从这里移除** —— 片区改为动态字典（见 `_zone_values`），
# 合法值只来自合同数据本身，不再有固定清单。
EDIT_PRESET_VALUES: dict[str, list[str]] = {
    "cp_type": ["ORGAN（机关/事业单位）", "PUBLIC_INST（事业单位）",
                "LARGE_ENT（大型企业）", "SME（中小微企业）"],
    "dispute_clause": ["LITIGATION（诉讼）", "ARBITRATION（仲裁）"],
    "status": ["ACTIVE（在管）", "CLOSED（已结）"],
    "amount_type": ["固定", "暂定"],
    "progress": ["在建", "在建且停工", "未开工", "已完工待验收", "已完待验收",
                 "完工待验收", "已完工有竣工报告", "已完有竣工报告", "已竣工验收",
                 "已完工等决算", "项目已完结", "项目取消", "？"],
    "pay_term_days": ["30", "60", "90", "120", "180"],
}


def _edit_code(v: str) -> str:
    """把「ACTIVE（在管）」这类带中文注释的展示值还原成落盘码 `ACTIVE`。"""
    s = str(v or "").strip()
    if "（" in s and s.endswith("）"):
        return s.split("（", 1)[0].strip()
    return s


def _edit_display(field: str, raw: str) -> str:
    """台账原值 → 界面展示值：枚举列挂上预设里的中文注释（`ACTIVE` → `ACTIVE（在管）`）。"""
    v = str(raw or "").strip()
    if not v:
        return ""
    code = _edit_code(v).lower()
    for p in EDIT_PRESET_VALUES.get(field, []):
        if _edit_code(p).lower() == code:
            return p
    return v


def _edit_all_fields_for_contract(cid: str, path: Path, pool: bool = False) -> list[dict]:
    """按**所选池的真实表头**给出栏位规格 + 当前值（供卡片全量渲染）。

    每个元素：`{key, label, std, editable, value, raw_label}`；全栏可编辑、可写回。

    2026-10-21 修复（用户口径：「两池表头不一样，字段栏必须跟着池换」）：
      ① 标准栏 = 全量 `EDITABLE_COLS`（26 个），不再只露导入快照映射到的那几个
         —— 两个池的 CSV 里本来就有这些列，晨越池（无动态列）也能全栏登记/修改；
      ② 动态列**只认所选池自己注册的**（`ext_cols_of(..., Path(path).parent)`）：
         润达池 x1…x31 在册 → 露出；晨越池从没注册过 → 0 个；
      ③ 快照里既没映射到标准列、又不是本池注册动态列的源表头 → 不属于这个池，**不露**
         （旧版在这里返回 editable=False 的容错栏，导致晨越池卡上出现一堆润达池专属栏）。
    label：标准栏优先用源表头原文（快照映射到的），没有 → `EDIT_COL_CN` 中文名。
    """
    # 2026-10-23：快照按**本池**读（原来全局一份，两池互相覆盖）
    _pdir = Path(path).parent
    raw = _load_raw_headers(_pdir)
    hmap = _load_header_map(_pdir)
    try:
        db = _read_csv_dicts(path)
    except Exception:
        db = []
    hit_func = _alias_hit      # 2026-11-28：两池编号体系统一，别名反推共用一套
    hit = hit_func(cid, (r.get("contract_id", "") for r in db)) if cid else None
    row = next((r for r in db if str(r.get("contract_id", "")) == hit), None) if hit else None

    def _lv(std: str) -> str:
        return _edit_display(std, row.get(std, "")) if row is not None else ""

    raw_of_std = {it["std"]: it["raw"] for it in raw if it.get("std")}
    # 2026-10-23 用户口径（第三次，最终）：
    # 「无需兜底知道吗，这是自主产物，而我要的是纯净式映射栏」。
    # → **纯映射**：本池表头快照里映射到过的标准列才露，映射为空就是空（0 栏）。
    #   不做「没导入就退化成全量 27 栏」的兜底 —— 那会凭空造出源表里根本没有的栏目。
    #   也不再强制插入 `name`：`name` 同样要由映射产生。
    _std_keep = [c for c in EDITABLE_COLS if c in hmap]
    out = [{"key": c, "label": raw_of_std.get(c) or EDIT_COL_CN.get(c, c), "std": c,
            "editable": c not in _DERIVED_MONEY_COLS,
            "derived": c in _DERIVED_MONEY_COLS,
            "raw_label": raw_of_std.get(c, ""), "value": _lv(c)}
           for c in _std_keep]
    have = {f["key"] for f in out}
    # 2026-10-21 二次修复（用户：「这个池里面很多表头都是我表格里没有的」）：
    # 注册表 `_ext_cols.json` 是**只增不减**的持久 schema —— 历史上导入过别的表（各片区表 /
    # 另一份表头写法略异的表）时登记过的 key，本池 CSV 里**根本没有这一列**（实证：润达池
    # 注册了 36 个动态列 x1–x36，而 contracts.csv 表头只有 x1–x31，x32–x36 是幽灵列），
    # 卡片上却照样露出来 → 用户看到一堆自己表里不存在的表头。
    # 处置：① 只露本池 CSV 表头里**真实存在**的动态列；② 与已露栏**同名**（仅换行/空格差异，
    # 如 x12「中标通知书\n时间」与 x34「中标通知书时间」）的不重复露。
    head = set(L._csv_header(path))
    seen_label: dict[str, str] = {}
    for c in EDITABLE_COLS:
        seen_label.setdefault(re.sub(r"\s+", "", raw_of_std.get(c) or EDIT_COL_CN.get(c, c)), c)
    for it in L.ext_cols_of("contracts", Path(path).parent):
        key = it["key"]
        if key in have:
            continue
        if head and key not in head:
            continue                     # 幽灵列：注册过但本池表里没有 → 不露
        lbl = it["label"] or key
        nrm = re.sub(r"\s+", "", lbl)
        if nrm in seen_label:
            continue                     # 与已露栏同名（仅空白差异）→ 不重复露
        seen_label[nrm] = key
        out.append({"key": key, "label": lbl, "std": "",
                    "editable": True, "raw_label": lbl, "value": _lv(key)})
        have.add(key)
    return out


def _import_field_spec(pool: str = "ledger", lib: str = "") -> list[dict]:
    """导入表全量表头的**空值**规格（「新增合同登记」卡用：尚无合同 → 无值可回显）。

    2026-10-23：必须按**所选池**取 —— 原来写死 `L.LEDGER_DIR`，
    于是选「晨越池」时栏位还是润达池那一套（用户：「这模块你和我说本来就是池映射？」）。
    2026-11-27：`lib` 参数保留但**不再起作用**（库已下线，池就是池）。"""
    _p = _norm_pool(pool)
    # 池内表头 = 该池 contracts 的全部动态列；一个池一个容器，不存在"库内表头"。
    _dirs = [d for d in L.lib_dirs(_pool_dir(_p)) if d.is_dir()]
    _out, _seen = [], set()
    for _d in _dirs:
        try:
            _fs = _edit_all_fields_for_contract("", _d / "contracts.csv", pool=(_p == "main"))
        except Exception:
            continue
        for f in _fs:
            _k = str(f.get("key") or "")
            if not _k or _k in _seen:
                continue
            _seen.add(_k)
            _out.append({k: v for k, v in f.items() if k != "value"})
    return _out


def _header_map_source(pool: str = "ledger") -> str:
    """导入来源文件名 —— 恒为空串。

    2026-11-27：用户口径「导入来源不要了」。一池一库时 `lib.source_file` 只能记住
    「最近一次导入的文件名」，删掉 `lib` 表后它无处安放，也没有决策价值。
    函数保留只为让调用方（/api/meta）结构不变。
    """
    return ""


def api_import_fields(q: dict | None = None) -> dict:
    """GET /api/import_fields?pool=ledger|main —— 导入表全量表头（新增登记卡渲染用）。

    2026-10-20：额外带 `receivable_extra_cols`（应收节点表的动态列），供「新增应收节点」
    卡自动扩容渲染；`contract_extra_cols` 供合同登记卡参考（本已并入 fields）。
    2026-10-23：**必须按池返回** —— 原来 `fields` 写死读润达池、快照也全局一份，
    选「晨越池」时栏位还是润达池的（用户实测指出）。现在 `?pool=` 决定读哪个池的
    表头快照，前端切池时重新拉一次。"""
    _p = _norm_pool((q or {}).get("pool"))
    # 2026-11-10：润达池表头对片区角色不再返回（与池可见性保持一致）
    if _p == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return {**_deny, "fields": []}
    _d = _pool_dir(_p)
    # 2026-11-27：`pool_extra_cols` 原来**硬编码 ledger/main 两个池**，新增 p3 就不生效 ——
    # 正是「维度从表动态取、禁写死」那条规矩的反例。现在按 pool 表实际存在的池逐个取。
    _pool_cols: dict = {}
    for _pk in _all_pool_keys():
        _pdir = _pool_dir(_pk)
        _pool_cols[_pk] = {"contracts": L.ext_cols_of("contracts", _pdir),
                           "receivables": L.ext_cols_of("receivables", _pdir)}
    return {"ok": True, "pool": _p,
            "fields": _import_field_spec(_p),
            "source": _header_map_source(_p),
            # 2026-10-23：片区固定选项（前端渲染下拉用；空串＝「无片区」由前端加一项）
            "zones": _zone_values(),
            "receivable_extra_cols": L.ext_cols_of("receivables", _d),
            "contract_extra_cols": L.ext_cols_of("contracts", _d),
            "pool_extra_cols": _pool_cols}


# 日期列的中文名（导入校验提示用）
_DATE_FIELD_CN = {"sign_date": "签订日期", "delivery_date": "交付日期",
                  "acceptance_date": "验收合格日", "last_invoice_date": "最后一次开票时间",
                  "due_date": "应付日", "request_date": "请款日期"}
_MAX_ERRORS = 20
# 业务表里的「空值写法」：统一当空串处理，避免把「无」当日期/金额存进台账
# ⚠️ 2026-10-16 用户口径：「?」「？」在源表里是**真实取值**（「项目现实进度」列里表示
#    进度未知/待定），不是占位空值 → 已从本集合移除。否则导入会被吞成空串，导致
#    「项目进度」列筛选不出问号（催收队列快照保留原文，故驾驶舱能筛、主档不能）。
#    已核：`?`/`？` 在主表与各片区表里**只出现在「项目现实进度」一列**，移除影响可控。
_NULL_TOKENS = {"无", "none", "null", "n/a", "na", "空", "暂无", "未填", "待补", "-", "--",
                "—", "——", "/", "\\",
                # 2026-11-20：源表「最后一次开票时间」118 行写「无开票」—— 这是"没有开票"，
                # 是正常业务写法，不是脏值。不归空的话每一行都报一条"无法识别为日期"，
                # 用户看到的导入结果就是一片红。
                "无开票", "未开票", "暂未开票", "无需开票", "未开具"}


# ⚠️ 2026-10-20 用户口径：占位符归一化**只对结构化列生效**（日期 / 金额 / 整型）。
# 自由文本列（所属片区 zone / 项目现实进度 progress / 名称 / 业主 / 备注 / 动态列…）
# **原样保留**，不做任何吞并 —— 否则会把源表里的**真实取值**当占位符清掉。
# 实证：源表「所属片区」列有 **73 行**真实写的是「/」，此前被 `_nullblank` 通吃成空串，
# 导致片区列凭空变空、`/` 识别不到（用户 2026-10-20 指出）。
_STRUCT_COLS = set(_DATE_FIELDS) | set(_AMOUNT_NEW_COLS) | set(_INT_NEW_COLS) | {"amount"}


# 表头里的单位附注：「合同额（万元）」「合同额\n(万 元)」「合同额（万）」都能认出来。
# ⚠️ 正则交替按书写顺序匹配，长单位必须写在短单位之前（「万元」在「万」前）。
_UNIT_HEADER_RE = re.compile(r"[（(]\s*(亿元|万元|千元|亿|万|元)\s*[)）]")


# 金额绝对值上限：超过即视为脏值（源表复制串行、误填电话号码等），留空而不是写进台账。
_AMOUNT_MAX_ABS = Decimal("1" + "0" * 18)


# 比率列：源表可能是 0.85 / 85% / 85 三种写法，落库**统一存小数**（0.85），
# 与展示层 `v * 100` 的假设一致（原来原样存字符串，85 会显示成 8500%）。
_RATE_COLS = ("collect_rate", "collect_rate_actual")


# 判「填充行」时忽略的列：**序号只是行号**，源表常把序号预填到几百行。
# 2026-10-26 实测：13 条「只有序号、其余全空」的行被当成真实项目导入（当时生成了 223~227 号）。
_FILLER_IGNORE_COLS = ("seq",)


# 一行能认出 ≥N 个标准列名 → 判为**重复表头行**（多页拼接/分段导出常见）。
# 真实数据行不可能同时有这么多单元格恰好等于列名，所以这个阈值不会误伤。
_REPEAT_HEADER_MIN = 3


def _header_unit(cell: str) -> str:
    """表头声明的金额单位（「合同额（万元）」→「万元」）；没写 → 空串（＝按元）。"""
    s = str(cell or "").replace("\n", "").replace("\r", "").replace(" ", "")
    m = _UNIT_HEADER_RE.search(s)
    return m.group(1) if m else ""


def _nullblank(val: str, col: str = "") -> str:
    """把「无 / - / 暂无」这类占位写法归一为空串。

    ⚠️ 只对**结构化列**（`_STRUCT_COLS`：日期 / 金额 / 整型）归一；
    其余列（含 `zone`、`progress`、`name`、动态列等自由文本列）**原样保留**。
    理由见 `_STRUCT_COLS` 上方注释（源表片区列 73 行写「/」被吞的真实事故）。
    默认 `col=""` → 按自由文本处理（原样保留），避免动态列等未知列被误吞。
    """
    s = str(val or "").strip()
    if col in _STRUCT_COLS:
        # 金额列存不了 "/" —— MySQL 里是 DECIMAL 列（实测报 1366 Incorrect decimal value）。
        # 所以导入时仍归一成空，前端再把空显示成「/」或「—」，见 fmtYOpt。
        return "" if s.lower() in _NULL_TOKENS else s
    return s


# 用户口径（原话）：「导入前先预演，弹对照表，你的列名｜自动识别成什么｜下拉可改；
# 体检条显示必备字段对错；确认后才写库；记住映射，下次自动套用」，
# 以及「没事就标黄吧——不管识别程度如何都必须人工逐行确认」。
#
# 三个约束必须守住：
#   ① 预演**一行都不写**（不建合同、不注册动态列、不动表头快照）——用户看到的是"还没导"；
#   ② 必备字段缺失只**提示不拦截**：导入语义仍是纯追加、异常照常进入（2026-10-20 口径），
#      缺的列按空/0 落库；把后果摆在确认页上，由用户决定，不替用户做主；
#   ③ 映射记忆按 **企业 + 池** 存（同一企业两个池表头本来就不一样），键是**表头原文**的
#      归一值（`_hkey_raw`，保留括号），因为「未收款金额（依据合同额）」和
#      「未收款金额（依据实际投资额）」归一后同名，撞成一条就永久错位。
_IMPORT_FIELDS: dict[str, list[tuple[str, str]]] = {
    "contracts": [
        ("contract_id", "合同编号"),
        ("contract_no", "合同档案编号"),
        ("name", "项目名称"),
        ("counterparty", "甲方全称"),
        ("cp_type", "业主类型"),
        ("amount", "合同金额"),
        ("sign_date", "签订日期"),
        ("delivery_date", "交付日期"),
        ("acceptance_date", "验收合格日"),
        ("pay_term_days", "约定付款期限"),
        ("interest_clause", "逾期利率条款"),
        ("dispute_clause", "争议解决方式"),
        ("arbitrator", "仲裁机构"),
        ("status", "合同状态"),
        ("amount_type", "金额性质"),
        ("progress", "项目进度"),
        ("seq", "序号"),
        ("proj_type", "项目类型"),
        ("amount_all", "全部合同金额"),
        ("amount_cy", "晨越合同金额"),
        # 2026-11-20：源表「合同额（元）」→ 原合同额。**不是计算基数**（基数是上面的「合同金额」
        # = 实际合同额）。实测 id=255 两者差 54 万，选错就把未收/回款率整体换口径。
        ("amount_orig", "原合同额（元）"),
        ("paid_amount", "已回款金额"),
        ("invoice_unpaid", "已开票未回款"),
        ("unpaid_by_contract", "未收款金额（依据合同额）"),
        ("unpaid_by_invest", "未收款金额（依据实际投资额）"),
        ("collect_rate", "回款率"),
        ("collect_rate_actual", "回款率（实际）"),
        ("invoice_count", "开票笔数"),
        ("last_invoice_date", "最后一次开票时间"),
        ("province", "省"),
        ("city", "市"),
        ("district", "区"),
        ("zone", "所属片区"),
    ],
    "receivables": [
        ("node_id", "节点编号"),
        ("contract_id", "合同编号"),
        ("desc", "节点描述"),
        ("amount", "金额"),
        ("due_date", "应付日期"),
        ("invoice_no", "发票号"),
        ("request_date", "请款日期"),
        ("status", "节点状态"),
        ("paid_amount", "已付金额"),
    ],
}
# 体检条分两级（只提示，不拦截 —— 导入铁律是「表格啥样导入啥样」）：
#   必备：缺了这张表导进去没有意义（合同没名字/没金额，节点挂不上合同、不知道是什么节点）
#   建议：缺了功能受限（编号会按序号自动生成、验收日缺了算不出逾期天数）
_IMPORT_REQUIRED: dict[str, tuple[str, ...]] = {
    "contracts": ("name", "amount"),
    "receivables": ("contract_id", "desc"),
}
_IMPORT_ADVISED: dict[str, tuple[str, ...]] = {
    "contracts": ("contract_id", "acceptance_date"),
    "receivables": ("amount", "due_date"),
}
# 2026-11-20 用户口径（原话：「你的前端分区后端却没分区」「前端拆分意义是什么」）：
# 原来这里有一份 `_IMPORT_CORE`（9 个「参与计算」字段），唯一用途是给前端一个 `core` 布尔，
# 让它在下拉里分两组、把其余 27 行列成「仅查看」。后端没有任何计算、校验、写库逻辑用它 ——
# 等于分类的定义权完全在前端，前端一改，同一份数据就显示成另一个分类。
# **已整份删除**：字段只有一份平的清单（`_IMPORT_FIELDS`），前端也只平铺展示。
# 真正有业务含义的只有下面 `_IMPORT_REQUIRED` / `_IMPORT_ADVISED` —— 那是体检提示
# （缺这列会怎样），不是分类。
_IMPORT_CN: dict[str, str] = {}

# 2026-12-03：这段填充循环原来留在 server.py 的**模块级**，搬迁脚本只搬 def 和赋值，
# 漏了顶层 for。结果下面 `_IMPORT_STD_ALL = frozenset(_IMPORT_CN)` 在 import 时把
# **空字典**冻结成白名单 —— 导入映射记忆里的 name/amount/zone 全被判非法，
# 确认页的「上次记住的列」永远 0 条（快照 memo_count 3 → 0 抓到的）。
# 教训：模块级 for / if 也是代码，搬函数时不能只搬 def。
for _ks in _IMPORT_FIELDS.values():          # 合同表在前 → `amount` 取「合同金额」（同名键保留首个）
    for _k, _cn in _ks:
        _IMPORT_CN.setdefault(_k, _cn)


def _import_cn(kind: str, key: str) -> str:
    """按表类型取字段中文名：节点表的 `amount` 是「金额」，合同表才是「合同金额」。
    混用一张全局表会把节点表的体检条写成「缺合同金额」，用户看着莫名其妙。"""
    for k, cn in _IMPORT_FIELDS.get(kind, []):
        if k == key:
            return cn
    return _IMPORT_CN.get(key, key)


_IMPORT_STD_ALL: frozenset[str] = frozenset(_IMPORT_CN)


# 用户在确认页问的只有一件事：「选了这个字段它会干什么；不选又会怎样」。
# 以前下拉里只有中文名，「序号」「合同档案编号」这种看不出差别的字段全靠猜，
# 选错就直接改变计算口径（例如把「原合同额」当「合同金额」，未收和回款率整体错 54 万）。
# 每条都按「作用 → 不选后果」写，界面显示在每行下拉下方。
# 唯一真源：随 `/api/import_preview` 下发，前端不硬编码文案。
_IMPORT_FIELD_HINTS: dict[str, dict[str, str]] = {
    "contracts": {
        "contract_id": "这条合同的唯一身份，节点、收款、附件都靠它挂靠。不选：合同之间分不开，节点挂不上去。",
        "contract_no": "源表里原来的编号，只用于界面显示。不选：列表上显示系统内部编号（带 -2 后缀那种）。",
        "name": "台账显示名，也是「按项目名称匹配合并」的依据。不选：这条合同在台账上没有名字。",
        "counterparty": "甲方单位的正式名称，催收函抬头用它。不选：甲方为空，文书抬头缺失。",
        "cp_type": "业主类型（国企/事业单位/大企业/中小），用于分类统计。不选：类型留空。",
        "amount": "★ 计算基数：未收款、回款率、逾期金额全部按它算。不选：金额记 0，所有金额指标失真。",
        "sign_date": "合同签订日，用于算账龄。不选：签订日期为空。",
        "delivery_date": "交付日期，部分合同据此推算应付日。不选：交付日期为空。",
        "acceptance_date": "竣工验收日。竣工即应付，逾期天数从这天起算。不选：算不出逾期天数，显示「天数不详」。",
        "pay_term_days": "验收后多少天内付款，用来推应付日。不选：应付日只认验收日当天。",
        "interest_clause": "逾期利息条款原文，算逾期利息用。不选：利息按 0 计。",
        "dispute_clause": "争议解决方式（诉讼/仲裁），决定文书措辞。不选：默认按诉讼。",
        "arbitrator": "约定的仲裁机构，文书里要写。不选：文书该处留空。",
        "status": "合同是否还在履行（在履行/已终止）。不选：默认在履行。",
        "amount_type": "金额是「固定」还是「暂定」，影响催款措辞。不选：默认固定。",
        "progress": "★ 项目进度（在建/已竣工/待验收…）。系统靠它判断该不该付、是否逾期。不选：这条被判成「待审核」，不计入逾期。",
        "seq": "源表行号，只用于列表排序。不选：列表按导入顺序排，不影响任何计算。",
        "proj_type": "项目类型，用于筛选和统计。不选：类型留空。",
        "amount_all": "源表「全部合同金额」，只展示和排序，不参与计算。不选：该栏为空。",
        "amount_cy": "源表「晨越合同金额」，只展示和排序，不参与计算。不选：该栏为空。",
        "amount_orig": "源表「合同额（元）」。只展示和排序，★不是计算基数。不选：该栏为空，不影响任何计算。",
        "paid_amount": "已回款金额，用来算未收和回款率。不选：已收按 0 算，未收金额会虚高。",
        "invoice_unpaid": "已开票但还没收到的钱，只展示。不选：该栏为空。",
        "unpaid_by_contract": "源表自带的未收款（按合同额），只展示；系统自己还会另算一份。不选：不影响系统计算。",
        "unpaid_by_invest": "源表自带的未收款（按实际投资额），只展示；系统自己另算。不选：不影响系统计算。",
        "collect_rate": "源表自带的回款率，只展示；系统按实际数据另算。不选：该栏为空。",
        "collect_rate_actual": "源表自带的「回款率（实际）」，只展示；系统另算。不选：该栏为空。",
        "invoice_count": "开票笔数，只展示。不选：该栏为空。",
        "last_invoice_date": "最后一次开票时间，用来看开票节奏。不选：该栏为空。",
        "province": "省，地址展示和地区筛选用。不选：该栏为空。",
        "city": "市，地址展示和地区筛选用。不选：该栏为空。",
        "district": "区，地址展示和地区筛选用。不选：该栏为空。",
        "zone": "★ 数据归属与隔离：项目负责人、项目经理只能看到自己片区的合同。选它，这条合同就归到源表这一列写的片区；不选，整条按无片区处理，只有企业管理员和超管能看到。",
    },
    "receivables": {
        "node_id": "节点的唯一编号，收款记录挂在它上面。不选：节点之间分不开，收款记不进去。",
        "contract_id": "这个节点属于哪条合同。不选：节点找不到合同，等于孤儿数据。",
        "desc": "节点名称（如「主体封顶」「竣工验收」）。不选：节点没有名字，看不出来是什么款。",
        "amount": "该节点的应付金额，逾期金额按它累计。不选：金额记 0，逾期统计偏小。",
        "due_date": "该节点的应付日期，逾期天数从这天算。不选：系统按合同进度反推应付日。",
        "invoice_no": "发票号，只展示和对账用。不选：该栏为空。",
        "request_date": "请款日期，只展示。不选：该栏为空。",
        "status": "节点状态（未到期/部分/逾期/已收清），系统平时会自己重算。不选：按金额和日期自动判定。",
        "paid_amount": "该节点已收到的钱，会转成期初收款明细。不选：节点已收按 0 算。",
    },
}


# 「不选」= 下拉里的「正常导入（原样保留，可查看与筛选）」
_IMPORT_FIELD_RAW_HINT = (
    "作为普通列保存：原样显示、可筛选、可编辑，但不参与任何自动计算，"
    "也不影响归属和权限。拿不准是哪一类时就选这一项。")


# 放在 runtime/ 而不是台账目录：它是**配置性记忆**（跟人不跟数据），
# 台账被清空/重建时不该跟着丢。
_IMPORT_MAP_FILE = RUNTIME / "import_col_map.json"
# 读-改-写必须串行：两个企业同时导入时，各自读到同一份旧文件、各自写回，
# 后写的会把前一个企业的记忆整段抹掉（文件小、写很快，但丢的是配置，不是缓存）。
_IMPORT_MAP_LOCK = threading.Lock()


def _import_std_ok(std: str) -> bool:
    """这个标准列名能不能通过导入映射写入。白名单＝上表，避免前端传 `id`/`company_id` 这类系统列。"""
    return str(std or "") in _IMPORT_STD_ALL


def _import_map_all() -> dict:
    try:
        d = json.loads(_IMPORT_MAP_FILE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _import_map_get(company_id: str, pool: str) -> dict:
    """该企业 + 该池记住的「表头原文 key → 标准列」（非法值一律丢弃）。"""
    d = _import_map_all()
    got = (d.get(str(company_id or "default")) or {}).get(str(pool or "ledger")) or {}
    if not isinstance(got, dict):
        return {}
    return {str(k): str(v) for k, v in got.items() if _import_std_ok(str(v))}


def _import_map_put(company_id: str, pool: str, pairs: dict) -> int:
    """合并写入映射记忆（只增补，不删历史）。返回本次新增/改写条数。"""
    if not pairs:
        return 0
    with _IMPORT_MAP_LOCK:
        return _import_map_put_locked(company_id, pool, pairs)


def _import_map_put_locked(company_id: str, pool: str, pairs: dict) -> int:
    d = _import_map_all()
    cid = str(company_id or "default")
    ent = d.get(cid)
    if not isinstance(ent, dict):
        ent = d[cid] = {}
    bucket = ent.get(str(pool or "ledger"))
    if not isinstance(bucket, dict):
        bucket = ent[str(pool or "ledger")] = {}
    n = 0
    for k, v in pairs.items():
        k, v = str(k or ""), str(v or "")
        if not k or not _import_std_ok(v):
            continue
        if bucket.get(k) != v:
            bucket[k] = v
            n += 1
    if n:
        _IMPORT_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _IMPORT_MAP_FILE.with_name(_IMPORT_MAP_FILE.name + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, _IMPORT_MAP_FILE)      # 原子替换：写一半崩掉不会留下半截 JSON
    return n


def _cols_from_override(ov: dict) -> list[tuple[int, str]]:
    """前端确认过的列映射 {列序号: 标准列} → [(列位置, 标准列)]。

    ⚠️ 非法项**直接丢弃**而不是报错：前端传的是用户点出来的东西，出现非法值只可能是
    版本错位或手工构造，宁可少导一列，也不能把数据写到错的字段上。
    """
    out: list[tuple[int, str]] = []
    for k, v in (ov or {}).items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        std = str(v or "").strip()
        if idx < 0 or not _import_std_ok(std):
            continue
        out.append((idx, std))
    out.sort()
    # 同一字段被两列选中时**只取第一列**（与 `_map_columns` 的取舍一致）。
    # 不去重的话逐行取值是 dict 覆盖，后一列会悄悄盖掉前一列 —— 与用户看到的「重复，已忽略」不符。
    seen: set[str] = set()
    uniq: list[tuple[int, str]] = []
    for idx, std in out:
        if std in seen:
            continue
        seen.add(std)
        uniq.append((idx, std))
    return uniq


def _remember_mapping(data: dict, pool: str, cid: str) -> int:
    """把「本次确认的列名 → 字段」记下来（只记用户真正选了字段的列）。"""
    mp = data.get("mapping")
    if not isinstance(mp, dict):
        return 0
    pairs: dict = {}
    for _label, m in mp.items():
        if not isinstance(m, dict):
            continue
        hdr = m.get("headers") or []
        cols = m.get("cols") or {}
        if not isinstance(cols, dict) or not isinstance(hdr, list):
            continue
        _seen_std: set[str] = set()          # 去重按**工作表**做：不同 sheet 列名不同，各自都要记住
        for k, v in cols.items():
            try:
                i = int(k)
            except (TypeError, ValueError):
                continue
            raw = str(hdr[i]).strip() if 0 <= i < len(hdr) else ""
            std = str(v or "").strip()
            if not raw or not _import_std_ok(std):
                continue
            # 同一字段被多列选中时只记**第一列**（与写库口径一致）：
            # 否则第二列会把记忆里的正确对应改写成错的，下次自动套用就全错。
            if std in _seen_std:
                continue
            _seen_std.add(std)
            pairs[_hkey_raw(raw)] = std
    return _import_map_put(cid, pool, pairs)


def api_import_preview(data: dict) -> dict:
    """POST /api/import_preview —— 导入前**只读预演**（2026-11-20）。

    与 `/api/import` 吃同一份入参（file_b64/file_name 或 csv，加 pool），但**一行都不写**：
    不建合同/节点、不注册动态列、不动表头快照。返回每张表的：
      · 表头在第几行、有几行数据、自动识别成合同表还是节点表；
      · 每一列「源表列名 → 认成什么字段」（auto=自动、saved=上次记住的、空=没认出来）；
      · 该列第一条有值的样例（帮用户判断这列到底是什么）；
      · 必备字段缺哪几个（只提示，不拦）。
    前端据此弹确认页；用户确认后带 mapping 再调 /api/import。
    """
    _me = auth.get_request_user() or {}
    if _me and _me.get("role") not in U.SEE_ALL_ROLES:
        return {"ok": False, "error": "只有超级管理员或经营部可以导入数据"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    try:
        tables, source, hidden = _decode_upload(data)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"预演失败（{type(e).__name__}: {e}）"}
    cid = str(data.get("company_id") or "").strip() or _current_company_id()
    if _me.get("role") != U.ROLE_SUPER:
        cid = str(_me.get("company_id") or "") or cid
    memo = _import_map_get(cid, pool)
    sheets: list[dict] = []
    for label, rows in tables:
        if not rows or not any(any(str(c or "").strip() for c in r) for r in rows):
            sheets.append({"label": label, "empty": True, "kind": "", "header_row": -1,
                           "nrows": 0, "columns": [], "unmapped": 0,
                           "missing": [], "headers": []})
            continue
        hidx, cols = _find_header(rows)
        auto = {i: s for i, s in cols}
        kind = _detect_kind(set(auto.values()))
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        # 每列取第一条有值的样例（截 40 字）：用户看一眼就知道「标的额（含税）」是不是合同金额
        sample_val: dict[int, str] = {}
        for r in rows[hidx + 1: hidx + 21]:
            for i, c in enumerate(r):
                v = str(c if c is not None else "").strip()
                if v and i not in sample_val:
                    sample_val[i] = v[:40]
        columns: list[dict] = []
        for i, cell in enumerate(header_row):
            raw = str(cell if cell is not None else "").strip()
            if not raw:
                continue                 # 空表头列不上确认页（它们照样会作为动态列落库）
            std, src = auto.get(i, ""), ""
            if std:
                src = "auto"
            else:
                hit = memo.get(_hkey_raw(raw)) or memo.get(_hkey(raw)) or ""
                if hit:
                    std, src = hit, "saved"
            columns.append({"idx": i, "raw": raw, "std": std, "src": src,
                            "std_cn": _IMPORT_CN.get(std, ""),
                            "sample": sample_val.get(i, "")})
        mapped = {c["std"] for c in columns if c["std"]}
        # 类型没认出来（unknown）时按合同表的必备去体检 —— 绝大多数表是合同表，
        # 空着不显示反而让用户以为「没问题」。
        req = _IMPORT_REQUIRED.get(kind if kind in _IMPORT_REQUIRED else "contracts", ())
        adv = _IMPORT_ADVISED.get(kind if kind in _IMPORT_ADVISED else "contracts", ())
        missing = [{"key": k, "cn": _import_cn(kind, k)} for k in req if k not in mapped]
        advised = [{"key": k, "cn": _import_cn(kind, k)} for k in adv if k not in mapped]
        nrows = sum(1 for r in rows[hidx + 1:]
                    if any(str(c if c is not None else "").strip() for c in r))
        sheets.append({
            "label": label, "empty": False, "kind": kind,
            "header_row": hidx, "header_row_no": hidx + 1,     # 1-based，界面显示用
            "nrows": nrows, "ncols": len(columns),
            "columns": columns,
            "unmapped": sum(1 for c in columns if not c["std"]),
            "missing": missing,
            "advised": advised,
            # 表头原文全量（前端回传 mapping 时用它把「列序号 → 列名」还原成记忆键）
            "headers": [str(x if x is not None else "") for x in header_row[:400]],
        })
    return {
        "ok": True, "source": source, "pool": pool,
        "sheets": sheets,
        "hidden": [{"name": n, "rows": c} for n, c in hidden],
        # 字段清单：一份平的 28 项，不带任何分类标记（`core` 已随 `_IMPORT_CORE` 删除）。
        # 前端据此把下拉渲染成一整列，不再分组。
        # 2026-11-23：每项带 `hint`（这个字段干什么、不选会怎样），前端显示在下拉下方。
        "fields": {k: [{"key": a, "cn": b, "hint": _IMPORT_FIELD_HINTS.get(k, {}).get(a, "")}
                       for a, b in v]
                   for k, v in _IMPORT_FIELDS.items()},
        "field_raw_hint": _IMPORT_FIELD_RAW_HINT,
        "required": {k: [{"key": x, "cn": _import_cn(k, x)} for x in v]
                     for k, v in _IMPORT_REQUIRED.items()},
        "advised": {k: [{"key": x, "cn": _import_cn(k, x)} for x in v]
                    for k, v in _IMPORT_ADVISED.items()},
        "memo_count": len(memo),
    }


def _detect_kind(stds: set[str]) -> str:
    """按已映射的标准列自动识别导入类型：合同主档 or 应收节点。

    兜底（2026-10-20 用户口径「导入表格都能导入进去」）：
      · 有「节点编号」→ 应收节点（保持不变，最明确的信号）；
      · 有「合同编号」→ 合同主档；
      · 有「序号 + 项目名称」→ 合同主档（项目级汇总表）；
      · 只有「项目名称」（无序号/无编号，如只列项目与金额的分公司表）→ **也按合同主档**。
        否则这类表会被判成 unknown 整表拒绝——用户手里确实有这种表（如第一列是
        「档案编号」而非「序号」的分公司项目表），宁可按合同表收进来（编号自动生成），
        也不要因「类型识别不出来」而一行都进不去。
    """
    if "node_id" in stds:
        return "receivables"
    if "contract_id" in stds:
        return "contracts"
    if "seq" in stds and "name" in stds:
        return "contracts"
    if "name" in stds:
        return "contracts"
    return "unknown"


def _make_cid(seq: str) -> str:
    """无合同编号列时按「序号」生成编号：序号 1 → `001`（纯数字三位，无任何前缀）。

    2026-11-28 用户口径：自动编号全链路就是 `001`，内部也不带前缀。
    序号不是数字（空 / 「小计」/ 文字）→ 返回空串，由调用方接着**本池最大号 +1** 发一个
    纯数字号 —— 不再造 `CY-R{行号}` 那种兜底号（会和真编号混，且带前缀）。
    """
    s = str(seq or "").strip()
    m = re.fullmatch(r"(\d+)(?:\.0+)?", s)
    return f"{int(m.group(1)):03d}" if m else ""


def _dedup_node_id(nid: str, exist_ids: set[str]) -> str:
    """节点编号冲突时顺延（2026-10-20 纯追加口径）：`{合同}-01` 冲突 → `{合同}-02` …，
    其它编号冲突 → 后缀 -2 / -3 …。重复节点绝不跳过。"""
    if nid not in exist_ids:
        return nid
    m = re.fullmatch(r"(.*)-(\d{2})", str(nid))
    if m:
        prefix = m.group(1)
        n = int(m.group(2))
        for k in range(1, 100000):
            cand = f"{prefix}-{n + k:02d}"
            if cand not in exist_ids:
                return cand
    for k in range(2, 100000):
        cand = f"{nid}-{k}"
        if cand not in exist_ids:
            return cand
    return nid


# 汇总行标记（小计 / 合计 / 总计）：源表里用于「分类汇总」的行，不是项目，导入时跳过。
# 与 core/collection_queue.py 既有口径一致（「源表最后一行是『合计』行…按设计跳过」）。
_SUMMARY_TOKENS = {"小计", "合计", "总计", "共计", "累计", "小計", "合計", "總計", "總合計"}
# 汇总标记可能带「合计：」「合计(元)」这类后缀，判定前剥掉尾部标点与金额单位
_SUMMARY_STRIP_RE = re.compile(r"[：:：,，、。．.\s]+$|[(（][^()（）]*[)）]$")


def _summary_reason(row: dict, keys: tuple[str, ...] = ("seq", "name", "contract_id")) -> str:
    """判定是否汇总行（小计 / 合计 / 总计），是则返回**可读原因**，否则返回空串。

    2026-10-20 事故：源表「全过程」sheet 的 `小计` 汇总行（seq 列写「小计」、其余列是
    求和数字）被误导入成 `CY-R0020`（编号 = 源行号），把求和值当成一个项目。
    2026-10-21 事故：主表源表最后一行「合计」（序号列写「合计」、项目名留空、金额列是
    全表求和）被导入成 `num235` —— 该行由旧版代码导入；现判定不变，但**导入结果里会
    写明跳过的是第几行、命中哪个字段**（用户 2026-10-21 要求「跳过哪一行为什么没写进去」）。"""
    for key in keys:
        raw = str(row.get(key, "") or "")
        v = re.sub(r"\s+", "", raw)
        for _ in range(2):
            t = _SUMMARY_STRIP_RE.sub("", v)
            if t == v:
                break
            v = t
        if v in _SUMMARY_TOKENS:
            key_cn = {"seq": "序号", "name": "项目名称", "contract_id": "合同编号",
                      "node_id": "节点编号", "desc": "款项说明"}.get(key, key)
            return f"{key_cn}为「{raw.strip()}」，判定为汇总行（非项目）"
    return ""


def _skip(res: dict, line: int, row: dict, reason: str) -> None:
    """记一条「跳过」明细（2026-10-21 用户要求：导入结果必须写明**跳过的是第几行、
    是哪个项目、为什么跳**），同时累加 skipped 计数。

    行号与源文件一致（`i` 从表头下一行起算，含源表标题行），便于用户回源表核对。
    """
    res["skipped"] += 1
    res.setdefault("skips", []).append({
        "line": line,
        "seq": str(row.get("seq", "") or ""),
        "name": str(row.get("name", "") or ""),
        "contract_id": str(row.get("contract_id", "") or row.get("node_id", "") or ""),
        "reason": reason,
    })


def _is_filler_row(row: dict) -> bool:
    """无身份填充行：**除金额列与序号外所有字段都空**，且所有金额列都为空或 0。

    ⚠️ 2026-10-26：`seq`（序号）**不算身份** —— 它只是行号，源表常把序号一路预填到几百行。
    实测事故：13 条「只有序号、项目名称与金额全空」的行被当成真实项目导入
    （当时生成的 223~227 / 248~249 / 243~244 / 35 号等），在催收队列里表现为
    「有编号、点进去什么都没有」的空壳。判定改为忽略 `_FILLER_IGNORE_COLS` 后，
    这类行归为填充行跳过；而「只填了档案编号/业主」的真实行仍然照常导入（不误伤）。

    2026-10-20 事故：源表「全过程」sheet 的空白填充行（仅「已收款」列有 0）被误导入成
    `CY-R0018` / `CY-R0019`。

    ⚠️ 2026-10-22 用户口径：「我数据都是有的瞎跳过」——原实现只看 name/contract_id/seq
    三个字段，于是**只填了「档案编号」「业主」而项目名称空着**的真实行也被当成填充行丢掉。
    现在改为看**整行所有字段**（含动态列）：只要行里任何非金额字段有内容，就不算填充行。"""
    for key, val in row.items():
        if key == "amount" or key in _AMOUNT_NEW_COLS or key in _FILLER_IGNORE_COLS:
            continue
        if re.sub(r"\s+", "", str(val or "")):
            return False
    for key in ("amount",) + _AMOUNT_NEW_COLS:
        raw = re.sub(r"\s+", "", str(row.get(key, "") or ""))
        if not raw:
            continue
        try:
            if Decimal(_num_norm(raw) or "0") != 0:
                return False
        except Exception:
            return False
    return True


def _is_repeated_header(raw: list[str], min_hits: int = _REPEAT_HEADER_MIN) -> bool:
    """该行是否是**重复出现的表头行**（多页拼接、按片区分段导出时常见）。

    判据：这一行能被列名映射认出 ≥`min_hits` 个标准列 —— 真实数据行不可能同时有这么多个
    单元格恰好等于列名（项目名称不会叫「项目名称」，业主不会叫「甲方全称」）。
    命中 → 调用方跳过，避免把一整行「项目名称｜甲方全称｜合同金额…」当成一个项目导进去。
    """
    if not raw:
        return False
    return len(_map_columns(raw)) >= min_hits


def _find_header(rows: list[list[str]]) -> tuple[int, list[tuple[int, str]]]:
    """定位表头行：取前 25 行中首个能匹配 ≥2 个已知列名的行（容忍标题行/空行）。"""
    fallback = None
    for i, row in enumerate(rows[:25]):
        if not any(str(c or "").strip() for c in row):
            continue
        cols = _map_columns(row)
        if len(cols) >= 2:
            return i, cols
        if fallback is None:
            fallback = (i, cols)
    if fallback is not None:
        return fallback
    return 0, []


def _cell(row: list[str], idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) else ""


def _rate_norm(val: str) -> tuple[str, str]:
    """比率列归一 → (落库值, 提示)。落库**统一为小数**（0.85），与展示层 `v*100` 同口径。

    源表可能写三种形态，全部收敛：
      · `0.85` → 0.85（本来就是小数，≤1 不动）
      · `85%`  → 0.85（带百分号，÷100）
      · `85`   → 0.85（无百分号但 >1，按百分数理解）
      · 空 / 占位符 → 空串（缺项留空，不猜）
      · 非数字 / 越界（<0 或 >100%）→ 空串并给提示
    """
    raw = str(val or "").strip()
    if not raw or raw.lower() in _NULL_TOKENS:
        return "", ""
    pct = ("%" in raw) or ("％" in raw)
    s = _strip_num_symbols(raw).replace("%", "").replace("％", "")
    if not s:
        return "", ""
    try:
        d = Decimal(s)
    except Exception:
        return "", f"「{raw}」不是有效数字，已留空"
    if pct or d > 1:
        d = d / 100
    if d < 0 or d > 1:
        return "", f"「{raw}」不在 0~100% 范围内，已留空"
    return f"{d:f}", ""


def _all_pool_keys() -> list[str]:
    """当前实际存在的池 key（取自 `pool` 表，**不写死**）。

    2026-11-27：原来 /api/meta 的 `pool_extra_cols` 硬编码 ledger/main 两个池，
    新增 p3 就取不到列定义。池数量与名字一律从表里来。
    跨企业同名池合并成一个 key（列定义按池共用，同 key 取一次即可）。
    """
    try:
        import db as _db
        keys: list[str] = []
        for r in _db.rows("SELECT DISTINCT pool_key FROM pool ORDER BY pool_key"):
            k = str(r["pool_key"] or "").strip()
            if k and k not in keys:
                keys.append(k)
        return keys or ["ledger", "main"]
    except Exception:
        return ["ledger", "main"]


def _import_table(rows: list[list[str]], kind: str, source: str = "",
                  pool: str = "ledger", lib: str = "", company_id: str = "",
                  override: dict | None = None) -> dict:
    """导入入口：整段「读 → 改 → 写」必须持台账写锁（并发导入会互相吞行 —— 见 ledger 顶部说明）。

    `pool`：`ledger`（润达池，默认）/ `main`（晨越池）—— 两个池对等，导入时选择进哪个。
    `override`：用户在确认页确认过的列映射 `{header_row: int, cols: {列序号: 标准列}}`；
      为 None 时走原来的自动识别（老调用方/脚本不受影响）。"""
    d = _pool_dir(pool)
    with L.ledger_write_lock(d):
        return _import_table_locked(rows, kind, source, pool, lib, company_id, override)


def _imp_alloc_contract_cid(row: dict, db: list[dict], exist_ids: set,
                            res: dict, i: int) -> tuple:
    """给一行导入数据定合同编号。返回 (cid, raw_cid)。

    源表带编号 → **原样用**（2026-11-12 死律「表什么样导入就什么样」），重复只计
    `dup_ids`、不加后缀 —— 唯一性由自增主键 `id` 保证。源表没编号 → 按「序号」发；
    序号不是数字就接**本池最大号 +1**（2026-11-28：编号只有一套纯数字模板）。
    """
    _raw_cid = ""                     # 2026-11-12：源表原编号，原样存、原样显示
    if row.get("contract_id"):
        _raw_cid = row["contract_id"]
        cid = _raw_cid
        # 2026-11-16 用户口径：编号重复是源表本来如此、系统原样接收，
        # 属于正常情况，不再报（唯一性由自增主键 id 保证）。
        if cid in exist_ids:
            res["dup_ids"] = int(res.get("dup_ids") or 0) + 1
    else:                                 # 无合同编号 → 按序号发纯数字编号（001、002…）
        # 2026-11-28 用户口径：自动编号只有一套模板 = 第一个池那套（纯数字三位、无前缀），
        # `main` 与企业自建池 `p3` 一律同一套 —— 原来的「main 走 num 体系、其它走 CY 体系」
        # 两套前缀一起废掉。序号不是数字（空 / 「小计」/ 文字）→ 不再造 `CY-R{行号}`
        # 兜底号（会和真编号混、还带前缀），直接接着**本池最大号 +1** 发一个纯数字号。
        base = _make_cid(row.get("seq", ""))
        if base:
            cid = _alloc_cid(base, exist_ids)
            if cid != base:
                res["errors"].append(f"第{i}行：编号 {base} 已被其它项目占用 → 本项目改用 {cid}")
        else:
            cid = _next_cid([r.get("contract_id", "") for r in db]
                            + [r.get("contract_no", "") for r in db])
            if cid in exist_ids:              # 极端：与已占编号撞了再顺延
                cid = _alloc_cid(cid, exist_ids)
    return cid, _raw_cid


def _imp_parse_amount(row: dict, col_units: dict, res: dict, i: int, cid: str) -> tuple:
    """解析「合同金额」一格，返回 (amt, amt_raw)。

    amt 为 None 表示**留空**（三种情况：源表写的是文字 / 负数 / 天文数字）。
    `amt_raw` 是源表原文，进 `amount_raw` 列，界面照原样显示。
    """
    # 金额异常不再拦截：解析失败按 0 进入（2026-10-20 用户口径「异常也正常进入」）。
    _amt_raw = ""                      # 金额格原文（文字时用它回填 amount_raw）
    try:
        amt = Decimal(_num_norm(row.get("amount"),
                                col_units.get("amount", "")) or "0")
    except Exception:
        # 2026-10-23 修复：原来把异常对象塞进文案，用户看到的是
        # 「金额格式错误（<class 'decimal.ConversionSyntax'>）」—— 完全看不懂。
        # 改成回显源表里的原值，一眼能定位是哪一格写错了。
        _bad_amt = str(row.get("amount", "") or "").strip()
        # 2026-11-16 用户口径：金额格是文字（如「中标下浮率：25%」）时，
        # 原文会存进「金额性质」列、界面与导出照原样显示 —— 数据没丢，不算异常，
        # 不再逐条报错，只在导入结果里汇总一句（见 res["amount_text"]）。
        res["amount_text"] = int(res.get("amount_text") or 0) + 1
        # 2026-11-16 用户口径：**导入值与源表不符的必须提示**。
        # 源表这格是文字，系统只能存 0.00 —— 数值变了，所以要报；
        # 文案要说清"原文没丢、存在哪"，而不是只说"已按 0 导入"。
        # 2026-11-17 用户口径：这类**不是错误、是"导入值与源表不一致"**，
        # 单独放进 warns（前端黄色），错误（errors）仍是红色。
        res["warns"].append(
            f"第{i}行：{cid} 合同金额源表是文字「{_bad_amt}」，系统不计入金额"
            f"（原文原样显示，不参与合计）")
        # 2026-11-12 用户死律「表什么样导入就什么样」：原文不能丢。
        if _bad_amt and not str(row.get("amount_type") or "").strip():
            row["amount_type"] = _bad_amt
        # 2026-11-21：原文进专用列 `amount_raw`，数值列留空（NULL）——
        # 界面就会显示用户写的那串字（「待定」），而不是「¥0.00」冒充真实金额。
        _amt_raw = _bad_amt
        amt = None
    # 2026-10-26：负数与超长**留空**，不写进台账。
    # 口径：格式错（上一段）尚可按 0 兜底；但负数/天文数字是"值本身不可信"，
    # 写 0 会把它变成真实金额参与对账，写原值会让合计与节点校验全崩 → 只能留空。
    if amt is not None and amt < 0:
        res["errors"].append(
            f"第{i}行：{cid} 的合同金额为负数（{amt}），已留空，请回源表核对")
        amt = None
    elif amt is not None and abs(amt) > _AMOUNT_MAX_ABS:
        res["errors"].append(
            f"第{i}行：{cid} 的合同金额超出可表示范围（{amt}），已留空，请回源表核对")
        amt = None
    return amt, _amt_raw


def _imp_normalize_contract_row(new_row: dict, res: dict, i: int, cid: str,
                                col_units: dict) -> None:
    """新合同行的「金额类 / 整数类 / 日期 / 回款率」四组列归一化（就地改 new_row）。

    统一口径：解析不出来的**不拦人**，数值列留空、原文进 `*_raw` 列，界面照原样显示。
    """
    # 金额类 / 整数类新列做归一化（补 2 位小数 / 取整），异常留空不拦截。
    for nc in _AMOUNT_NEW_COLS:
        if new_row.get(nc):
            try:
                new_row[nc] = f"{Decimal(_num_norm(new_row[nc], col_units.get(nc, '')) or '0'):.2f}"
            except Exception:
                # 2026-11-17：与「合同金额」同口径 —— 源表是文字不是错误，是"导入值与源表不一致"；
                # 原文并入「金额性质」列保住（原先只留空，原文丢失）。
                # 原文只记一次：金额性质列若已含同一段文字（多数框架合同三列写的一样），不重复追加
                _raw_txt = str(new_row.get(nc) or "").strip()
                # 2026-11-20：原来用 `EDIT_COL_CN.get(nc, nc)` —— 那份是旧的手工映射，
                # 新建字段不在里面，提示直接吐英文键（「的「amount_orig」源表是文字」），
                # 用户看不懂。统一从 `_IMPORT_FIELDS` 取中文名（唯一真源）。
                _cn = _import_cn("contracts", nc)
                _cur_type = str(new_row.get("amount_type") or "").strip()
                if _raw_txt and _raw_txt not in _cur_type:
                    _note = f"{_cn}：{_raw_txt}"
                    new_row["amount_type"] = (_cur_type + "；" + _note) if _cur_type else _note
                res["warns"].append(
                    f"第{i}行：{cid} 的「{_cn}」源表是文字「{_raw_txt}」，"
                    f"系统留空（原文原样显示，不参与合计）")
                # 2026-11-21：原文进对应的 *_raw 列，界面显示它、筛选能筛到它
                new_row[nc + "_raw"] = _raw_txt
                new_row[nc] = ""
    for nc in _INT_NEW_COLS:
        if new_row.get(nc):
            try:
                new_row[nc] = str(int(Decimal(_num_norm(new_row[nc], col_units.get(nc, '')) or "0")))
            except Exception:
                res["errors"].append(
                    f"第{i}行：{cid} 的「{_import_cn('contracts', nc)}」格式错误，已留空")
                # 2026-11-21：原文留一份，界面照原样显示（数值列留空，不参与计算）
                new_row[nc + "_raw"] = str(new_row.get(nc) or "").strip()
                new_row[nc] = ""
    for f in _DATE_FIELDS:                    # 其余日期列做序列号容错 + 精度规范化
        if f == "sign_date" or not new_row.get(f):
            continue
        raw_v = new_row[f]
        new_row[f] = _date_norm(raw_v)
        if not new_row[f]:
            # 2026-11-20 用户口径：「别因为一格写了备注就报错」。
            # 日期格写文字（「无开票」「暂未交至公司」）是源表常见写法，系统留空即可，
            # 归到 warns（提示）而不是 errors（错误）—— 否则一次导入 20 条"错误"，
            # 用户以为整张表有问题。真写错的日期同样能在这条提示里看到原值。
            # 2026-11-21：原文进 *_raw，界面照原样显示（「待定」不再变成空白）。
            new_row[f + "_raw"] = str(raw_v or "").strip()
            res["warns"].append(
                f"第{i}行：{cid} 的「{_DATE_FIELD_CN.get(f, f)}」"
                f"源表写的是「{raw_v}」，系统留空（原样显示，不参与联动）")
    # 回款率归一到小数（2026-10-26）：源表 `0.85` / `85%` / `85` 三种写法统一成 `0.85`，
    # 与展示层 `v * 100` 同口径。原来原样存字符串 → 源表写 85 时页面显示 8500%。
    for rc in _RATE_COLS:
        if new_row.get(rc):
            _rv, _rnote = _rate_norm(new_row[rc])
            new_row[rc] = _rv
            if _rnote:
                res["errors"].append(
                    f"第{i}行：{cid} 的「{EDIT_COL_CN.get(rc, rc)}」{_rnote}")


def _imp_make_contract_node(row: dict, new_row: dict, cid: str, nid: str, amt,
                            col_units: dict, today, res: dict, i: int,
                            owner_index: int) -> dict:
    """构造一行合同对应的「合同款」汇总节点。

    已收**先写 0**，源表那个数放 `_opening` 交给主线走统一收款入口落成期初明细 ——
    这样「节点已收 = 明细合计」是结构保证，不靠"记得同步"（2026-11-14）。
    """
    try:                                # 已收款列可能带「（决算退款xxx）」这类文本，不能崩整表
        paid = Decimal(_num_norm(row.get("paid_amount"),
                                 col_units.get("paid_amount", "")) or "0")
    except Exception:
        res["errors"].append(f"第{i}行：{cid} 已收款格式错误，按 0 导入")
        paid = Decimal("0")
    # 2026-10-26：**必须落应付日** —— 没有应付日就永远算不出逾期（用户实测"全是未逾期"）。
    # 口径：竣工即应付 → 应付日 = 竣工验收日（acceptance_date）+ 付款期限天数（有则加）。
    _due = ""
    _acc = new_row.get("acceptance_date") or ""
    if _acc:
        _due = _acc
        try:
            _pt = int(str(new_row.get("pay_term_days") or "0").strip() or 0)
        except Exception:
            _pt = 0
        if _pt:
            from datetime import timedelta as _td
            # 2026-11-19 修：原来写的是 PartialDate.parse(...) 与 .to_date()，
            # 两个都不存在 —— 只要导入的数据带「约定付款期限」，
            # 整个导入直接 500（实测：模板一贴就报 AttributeError）。
            # 正确入口是模块级 parse_date()，返回 date（部分精度时是 PartialDate，也是 date 子类）。
            from ledger import parse_date as _parse_date
            _d = _parse_date(_acc)
            if _d:
                _due = (_d + _td(days=_pt)).isoformat()
    # 已竣工 → 应付日=竣工日、无日期时按项目进度判到期，都在读取时由
    # ledger.resolve_due_date / node_is_overdue 统一推导。
    # 这里状态只按「节点自身应付日」算（导入时为空 → PARTIAL/NOT_DUE），
    # 好让巡检引擎用进度判定把状态翻转成 OVERDUE 并生成待办告警。
    return {"node_id": nid, "contract_id": cid, "desc": "合同款",
            # 2026-11-13：记下本行挂在合同列表的哪个位置。合同写完后
            # 按这个索引回填 contract_ref —— 否则同编号两条合同时，
            # 节点只带编号、存储层退回"按编号取第一条"，两条合同的节点
            # 会全挂到前一条上（实测 CY-QZ-2022-001：211 有 2 个节点、
            # 251 有 0 个，且 1887910 = 809070 + 1078840）。
            "_owner_idx": owner_index,
            "source": "import",
            "amount": (f"{amt:.2f}" if amt is not None else "0.00"),
            "due_date": _due, "invoice_no": "",
            "request_date": "",
            "status": L.derive_node_status(None, amt, paid, today),
            # 2026-11-14（用户口径「期初改成登记收款，放进统一接口」）：
            # 节点已收**不再直接抄源表** —— 先写 0，源表那个数交给
            # 下面的 `_record_opening_payments` 走统一收款入口落成期初明细，
            # 再由明细算回 `paid_amount`。
            "paid_amount": "0.00",
            "_opening": f"{paid:.2f}"}


def _import_table_locked(rows: list[list[str]], kind: str, source: str = "",
                         pool: str = "ledger", lib: str = "", company_id: str = "",
                         override: dict | None = None) -> dict:
    """把一张表（rows）导入台账。返回 {ok, kind, imported, updated, skipped, nodes, errors[, error]}。

    表头行自动定位 → 列别名映射 → 逐行导入 → 写回。语义是**纯追加**（2026-10-20 用户口径）：
    不查同名、不整行刷新、不拦截歧义、不跳过 —— 每一行都新建一条；重新导入相同数据会再建一条
    （编号冲突自动顺延，绝不覆盖、绝不跳过）；字段异常（金额/日期格式错、编号/名称空）一律
    照常进入，异常字段按 0 / 留空处理。仅整行全空才跳过。

    为什么靠编号顺延而不是编号去重：编号（序号）会随排名变动，靠编号去重会把新项目当老项目
    静默丢掉；纯追加 + 编号顺延可保证每一行都落账、且键不冲突。
    """
    res: dict = {"ok": False, "kind": kind, "imported": 0, "updated": 0, "skipped": 0, "nodes": 0,
                 "errors": [], "warns": [], "skips": []}
    # 2026-11-10 多企业：整批数据归当前账号的企业。
    # 超管没有企业归属，导入时可用 data["company_id"] 指定；非超管强制本企业（防越权写入别家）。
    _imp_cid = str(company_id or "").strip() or _current_company_id()
    _me_imp = auth.get_request_user() or {}
    if _me_imp.get("role") != U.ROLE_SUPER:
        _imp_cid = str(_me_imp.get("company_id") or "") or _imp_cid
    d = _pool_dir(pool)             # 导入目标目录：池 / 库（空库＝池根）
    hidx, cols = _find_header(rows)
    # 2026-11-20：用户在确认页改过的映射优先于自动识别（预演与写库必须用同一套列，
    # 否则「确认页显示导 12 列、实际导 18 列」—— 用户签字的东西跟落库的东西不一致）。
    if isinstance(override, dict):
        _ov = override.get("cols")
        if isinstance(_ov, dict):
            _new = _cols_from_override(_ov)
            # 一列字段都没指认（全选「不导入」）→ 交回自动识别，而不是整表拒绝：
            # 用户看到的是"什么都没导"，跟他「全部当普通列」的意图相反。
            if _new:
                auto_cols = cols
                cols = _new
                _hr = override.get("header_row")
                if isinstance(_hr, int) and 0 <= _hr < len(rows):
                    hidx = _hr
                # 确认页把 node_id/contract_id 都设成「不导入」时，自动识别仍能定类型；
                # 用自动结果兜底，避免整表因为「定不了类型」被拒。
                if kind == "auto" and _detect_kind({s for _i, s in cols}) == "unknown":
                    kind = _detect_kind({s for _i, s in auto_cols})
    if not cols:
        res["error"] = "无法识别表头：须含 合同编号/contract_id 或 节点编号/node_id 等已知列名"
        return res
    stds = {std for _i, std in cols}
    if kind == "auto":
        kind = _detect_kind(stds)
    if kind not in ("contracts", "receivables"):
        # 2026-10-23：这句原来只写「表头须含 合同编号 或 节点编号」，用户不知道说的是
        # 哪张表、也不知道后果。改成指明"整张表被跳过"，并给出实际表头前几个名字。
        _sample = "、".join(str(x) for x in list(stds)[:5]) if stds else "（一个已知列都没认出来）"
        res["error"] = (f"这张表被跳过：表头里既没有「合同编号」也没有「节点编号」，"
                        f"判断不出是合同表还是节点表。识别到的列：{_sample}")
        return res
    res["kind"] = kind
    today = date.today()

    if kind == "contracts":
        path = d / "contracts.csv"
        # ⚠️ 两个东西必须分开：
        #   db       = **本库**自己的行，最终整表写回的就是它（写成整池会把别的库的行复制进来）
        #   exist_ids= **本库**范围的主键。
        # 2026-11-03 用户口径：「表格啥样导入啥样」—— 原来要求整池唯一，三个 sheet 各自
        # 从 P0001 开始编号，第二个库导进来全撞号 → 静默改成 P0017-2、P0017-3（一次改了 528 条）。
        # 现在编号只在本库内唯一，不同库允许同号：编号和你 Excel 完全一致。
        db = _read_csv_dicts(path)
        exist_ids = {r.get("contract_id", "") for r in db}

        # 动态列（2026-10-20）：表头里未映射到标准列的列 → 注册为真实台账列（只增不减）。
        # 每个池各有自己的动态列注册表（d/_ext_cols.json），互不串列。
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        mapped_idxs = {idx for idx, _std in cols}
        ext_specs = _ext_cols_from_header("contracts", header_row, mapped_idxs, d)
        _register_ext_cols("contracts", ext_specs, d)
        ext_keys = _ext_col_keys("contracts", d)      # 含本次 + 历史全部动态列
        # 2026-10-26：表头声明的金额单位（「合同额（万元）」→ 万元）。
        # 必须在取值前抓住 —— `_hkey` 会把括号附注剥掉，抓晚了单位信息就永久丢失，
        # 值会被当「元」写进台账（差 1 万倍，比留空更难发现）。
        # 同一标准列多列命中时取首个（与 `_map_columns` 的取舍一致）。
        _col_units: dict[str, str] = {}
        for _uidx, _ustd in cols:
            _u = _header_unit(_cell(header_row, _uidx))
            if _u and _ustd not in _col_units:
                _col_units[_ustd] = _u
        # 🚨 2026-10-23 用户口径（逐字）：「表格池里面的列全都删了不要有保留！一切以我导入的为主！」
        # 写盘表头 = 内部主键 `contract_id` + **本次/历史导入映射到的标准列** + 动态列。
        # 原来用 `merge_ledger_header(L.CONTRACT_COLS, ...)` 会把 30 个标准列全补回去，
        # 于是用户表里没有的列（项目类型/片区/责任人/两个回款率/开票笔数…）也凭空出现，
        # 台账列数永远对不上他自己的表。现在只保留真正被映射到的列。
        _hist_std = set(_load_header_map(d).keys())
        _keep_std = ["contract_id"] + [
            c for c in L.CONTRACT_COLS
            if c != "contract_id" and (c in stds or c in _hist_std)
        ]
        write_header = _keep_std + list(ext_keys)

        # 项目名称（去空白归一化）→ 台账行下标。匹配真源是「名字」而不是编号，理由见函数 docstring。
        def _nname(s: str) -> str:
            return re.sub(r"\s+", "", str(s or ""))

        # 纯追加导入（2026-10-20 用户口径）：不查同名、不整行刷新、不拦截歧义、不跳过 ——
        # 每一行都新建一条；重新导入相同数据会再建一条（编号冲突自动顺延）。
        parsed: list[tuple[int, dict]] = []
        # 动态列：源表列序 idx → 台账动态列 key（供逐行取值，值原样、未填即空）
        ext_idx2key = {sp["idx"]: sp["key"] for sp in ext_specs}
        for i, raw in enumerate(rows[hidx + 1:], start=hidx + 2):     # 行号与源文件一致
            row = {std: _nullblank(_cell(raw, idx), std) for idx, std in cols}
            for idx, key in ext_idx2key.items():       # 动态列原样取（含空白 → 空串）
                row[key] = _nullblank(_cell(raw, idx), key)
            # 2026-10-22 用户口径：「我数据都是有的瞎跳过」——**判空必须看源行原文**，
            # 不能只看"映射后的行"。原实现用 `any(row.values())`，一旦某些列没映射到台账
            # 字段（多工作表表头不一致 / 序号是公式 / 合并单元格），整行就被判成"整行全空"
            # 静默丢掉（实测「監理 197-200 行」「庫 40/48/49/50 行」全部被这样跳过）。
            raw_has = any(str(c).strip() for c in (raw or []) if c is not None)
            if not raw_has:
                _skip(res, i, row, "整行全空（源表该行所有单元格都是空的）")
                continue
            # 2026-10-26：重复表头行（多页拼接/分段导出）不是数据，跳过并说明。
            if _is_repeated_header(raw):
                _skip(res, i, row, "这一行是重复出现的表头（整行都是列名），不是数据")
                continue
            if not any(row.values()):
                # 源行有内容、但一个字段都没映射上 → **照常导入**（留空待补），绝不静默丢弃
                res["errors"].append(
                    f"第{i}行：源行有内容但没有任何列映射到台账字段，已按空行导入，请核对表头")
            # 跳过汇总行（小计/合计/总计）与无身份填充行 —— 它们是源表分类汇总/凑行高，
            # 不是项目（2026-10-20 事故：`小计` 汇总行被误导入成 CY-R0020）。
            why = _summary_reason(row)
            if why:
                _skip(res, i, row, why)
                continue
            if _is_filler_row(row):
                _skip(res, i, row,
                      "项目名称与合同编号都为空、金额全为 0"
                      "（序号只是行号，不算身份），判定为空白填充行")
                continue
            # 2026-10-23：片区占位写法（`/` 等）归一成空；不在固定 8 项里的**原样保留 + 提示**
            # （不静默改写用户数据，但要让他知道权限判断会因此失效）。
            # 2026-10-26：挪到**所有"跳过"判断之后** —— 否则重复表头行会先刷一条
            # 「片区「所属片区」不在固定选项」的误导性错误（实测：C5 用例）。
            # 2026-11-21：company_id 归属**无条件写**（原来包在 `if "zone" in row` 里，
            # 源表不带片区列的行 company_id 落空 → 空归属行对所有企业可见）。
            row["company_id"] = _imp_cid       # 企业归属
            if "zone" in row:
                # 2026-11-23：片区改为动态字典，导入的每个非空值都自动成为一个片区
                # （设置页的片区列表就是从这里算出来的），所以**不再有"不在固定选项"告警**。
                # 长度超限仍然拦：超过 32 字基本是选错列（把整段文字塞进片区栏）。
                _z0 = row["zone"]
                row["zone"] = L.normalize_zone(_z0)
                if len(row["zone"]) > 32:
                    res["errors"].append(
                        f"第{i}行：片区「{_z0}」超过 32 字，已置为无片区，请核对是否选错列")
                    row["zone"] = ""
            parsed.append((i, row))

        # 本表带「已回款金额」时视为「合同 + 收款」一体表：逐行顺带建/同步一个应收节点
        # 2026-10-23 用户口径：「手动导入的时候不是和表格一样默认一个节点？」
        # → **每行都建一个「合同款」节点**，不再要求源表必须带「已回款金额」列。
        #   金额取合同金额 amount；已收取取 paid_amount（源表没这列 → 0）。
        #   原来 `make_nodes = "paid_amount" in stds` 导致不带已回款列的表导入后「无节点」。
        make_nodes = True
        nodes = _read_csv_dicts(d / "receivables.csv") if make_nodes else []
        exist_node_ids = {r.get("node_id", "") for r in nodes}
        nodes_added = 0

        for i, row in parsed:
            pname = row.get("name", "")
            nn = _nname(pname)
            if not pname:
                # 2026-10-20 用户口径：项目名称为空也照常导入，name 留空（一律新建）。
                res["errors"].append(f"第{i}行：项目名称为空，已导入（项目名留空，请后续人工补齐）")

            # ---------------- 纯追加：每一行都新建（2026-10-20 用户口径） ----------------
            # 不再做「同名整行刷新 / 歧义跳过 / 编号已存在跳过」——重复导入就再建一条。
            if not row.get("counterparty") and "counterparty" in stds:
                res["errors"].append(f"第{i}行：{pname[:20]} 甲方全称为空（源表有该列但本行未填），已留空导入")
            cid, _raw_cid = _imp_alloc_contract_cid(row, db, exist_ids, res, i)
            amt, _amt_raw = _imp_parse_amount(row, _col_units, res, i, cid)
            # 签订日期：按可得精度记录（完整→YYYY-MM-DD、到月→YYYY-MM、到年→YYYY）。
            # 源表写「无」/留空 → 留空且不提示；写了个非日期文本 → 留空并提示（不再拦截）。
            # 2026-11-21：这类文字按「提示」而不是「错误」算（与其余日期列同口径），
            # 原文进 sign_date_raw —— 界面显示「待定」，不再是一片空白。
            sign_raw = str(row.get("sign_date", "") or "").strip()
            sign_s = _date_norm(sign_raw)
            if sign_raw and not sign_s:
                res["warns"].append(
                    f"第{i}行：{cid} 的「签订日期」源表写的是「{sign_raw}」，"
                    f"系统留空（原样显示，不参与联动）")
            new_row = {k: "" for k in L.CONTRACT_COLS}
            new_row.update({k: v for k, v in row.items() if k in L.CONTRACT_COLS and v})
            # 动态列（2026-10-20）：未填即空、原样写入（值不进标准列归一化）。
            for k in ext_keys:
                new_row[k] = str(row.get(k, "") or "")
            new_row["contract_id"] = cid
            # 2026-11-12 用户死律「表什么样导入就什么样」：内部键可能带 -2 后缀，
            # 但界面显示的编号必须与源表一致 → 原编号单独存一列。
            new_row["contract_no"] = _raw_cid or cid
            new_row["amount"] = f"{amt:.2f}" if amt is not None else ""
            # 2026-11-21：金额格是文字时，数值列留空、原文进 amount_raw →
            # 读出来走「数值 or 原文」回落，界面显示「待定」并标黄（不参与合计）。
            new_row["amount_raw"] = _amt_raw
            new_row["sign_date"] = sign_s
            if sign_raw and not sign_s:
                new_row["sign_date_raw"] = sign_raw
            _imp_normalize_contract_row(new_row, res, i, cid, _col_units)
            # 空列补默认值（setdefault 对已存在的空串无效，须显式回填）
            new_row["cp_type"] = new_row["cp_type"] or "ORGAN"
            new_row["dispute_clause"] = new_row["dispute_clause"] or "LITIGATION"
            new_row["status"] = new_row["status"] or "ACTIVE"
            db.append(new_row)
            exist_ids.add(cid)
            res["imported"] += 1
            # 一体表：合同金额 = 应收节点金额，已回款金额 = 节点已付 → 未收款自动可算
            if make_nodes:
                # 2026-11-16：节点编号统一为 `{合同编号}-01`，**不再按全局判重顺延**。
                # 唯一键是 (contract_ref, node_id) —— 同编号的两份合同各自有 `-01` 互不冲突；
                # 写入后由 `_normalize_node_ids()` 补上 `#{合同id}` 变成 `009#12-01`，
                # 保证全局可辨（旧逻辑在这里顺延成 -02，纯属按全局判重导致的假冲突）。
                nid = f"{cid}-01"
                if nid not in exist_node_ids:
                    nodes.append(_imp_make_contract_node(
                        row, new_row, cid, nid, amt, _col_units, today, res, i,
                        len(db) - 1))
                    exist_node_ids.add(nid)
                    nodes_added += 1
        repo.write_csv(path, write_header, db)
        # 2026-11-13：把刚写出的合同自增 id 回填到对应节点（对应上面 `_owner_idx`）。
        # 存储层 `_write_nodes` 有 contract_ref 就按它精确定位，没有才退回按编号取第一条。
        # 旧节点行没有 `_owner_idx`，pop 得到 None，原样跳过。
        # 2026-11-14：顺手把 `_opening`（源表已回款）摘出来 —— 它是"待落成期初明细"的金额，
        # 必须 pop 掉，否则会被当成动态列写进 node.extra。
        openings: list[dict] = []
        for node_row in nodes:
            owner_index = node_row.pop("_owner_idx", None)
            opening_amount = node_row.pop("_opening", "")
            contract_ref = ""
            if owner_index is not None and 0 <= owner_index < len(db):
                contract_ref = str(db[owner_index].get("id") or "").strip()
                if contract_ref:
                    node_row["contract_ref"] = contract_ref
            if opening_amount and contract_ref:
                openings.append({"contract_ref": contract_ref,
                                 "node_id": node_row.get("node_id", ""),
                                 "amount": opening_amount})
        # 表头快照：记下本次实际映射到的表头 → 「新增登记 / 台账修改」卡按它决定露哪几栏
        # （用户口径「导入多少表头露多少表头」）。多工作表导入会反复调，内容一致即跳过写盘。
        # 2026-10-23：快照**按池各存一份**（`d` 就是本次导入的目标池目录），
        # 原来全局一份，两池导入不同表会互相覆盖。
        # 2026-11-23：本函数返回的告警（同名列 / 历史列序重复 / 写库失败）必须往上传，
        # 否则用户只会看到"列名莫名其妙不对"而没有任何线索。
        for _w in _save_header_map(cols, rows[hidx] if 0 <= hidx < len(rows) else [],
                                   source, d=d):
            res["warns"].append(_w)
        if make_nodes:                                # 写回应收节点（节点表可能本来为空）
            repo.write_csv(d / "receivables.csv",
                               L.merge_ledger_header(L.RECEIVABLE_COLS,
                                                     d / "receivables.csv"), nodes)
            res["nodes"] = nodes_added
            # 2026-11-14：源表的「已回款金额」→ 期初收款明细（走统一收款入口，不是直插 SQL）。
            if openings:
                opening_count = _record_opening_payments(openings)
                if opening_count:
                    res["opening_payments"] = opening_count
            # 合同级已收改为**由节点推导**（同一套 `_recalc_contract_money`），
            # 不再停留在"抄源表那个数"。没有期初明细的合同数值不变。
            _sync_contract_money_bulk(d)
            # 2026-11-16：合同已落库、id 已生成 → 把节点编号补成 `{编号}#{id}-{序号}`，
            # 同编号的两份合同不再同名（收款明细里的 node_id 一并同步）。
            _normalize_node_ids()
    else:                                                              # receivables
        path = d / "receivables.csv"
        db = _read_csv_dicts(path)
        exist_ids = {r.get("node_id", "") for r in db}
        known_contracts = {c.contract_id for c in L.load_ledger(d).contracts}
        # 动态列（2026-10-20）：表头未映射列注册为真实列（只增不减），逐行原样取、未填即空。
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        mapped_idxs = {idx for idx, _std in cols}
        ext_specs = _ext_cols_from_header("receivables", header_row, mapped_idxs, d)
        _register_ext_cols("receivables", ext_specs, d)
        ext_keys = _ext_col_keys("receivables", d)
        write_header = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        ext_idx2key = {sp["idx"]: sp["key"] for sp in ext_specs}
        # 同 contracts 分支：抓表头声明的金额单位，供取值时换算。
        _col_units: dict[str, str] = {}
        for _uidx, _ustd in cols:
            _u = _header_unit(_cell(header_row, _uidx))
            if _u and _ustd not in _col_units:
                _col_units[_ustd] = _u
        for i, raw in enumerate(rows[hidx + 1:], start=hidx + 2):
            row = {std: _nullblank(_cell(raw, idx), std) for idx, std in cols}
            for idx, key in ext_idx2key.items():
                row[key] = _nullblank(_cell(raw, idx), key)
            if not any(row.values()):
                _skip(res, i, row, "整行全空")
                continue
            if _is_repeated_header(raw):
                _skip(res, i, row, "这一行是重复出现的表头（整行都是列名），不是数据")
                continue
            why = _summary_reason(row, ("node_id", "desc", "contract_id"))
            if why:                              # 节点表里的「合计」行同样不是节点
                _skip(res, i, row, why)
                continue
            nid = row.get("node_id", "")
            cid = row.get("contract_id", "")
            # 2026-10-20 纯追加口径：编号为空不再跳过，兜底生成；撞号顺延；合同未登记照常进。
            if not cid:
                res["errors"].append(f"第{i}行：合同编号为空，节点已导入（合同编号留空，请后续人工补齐）")
            if not nid:
                nid = _next_node_id(cid or "无合同", db)
                res["errors"].append(f"第{i}行：节点编号为空，已自动分配 {nid}")
            if nid in exist_ids:                     # 节点撞号 → 顺延，绝不跳过
                new_nid = _dedup_node_id(nid, exist_ids)
                res["errors"].append(f"第{i}行：节点编号 {nid} 已存在 → 改用 {new_nid}")
                nid = new_nid
            if cid and cid not in known_contracts:
                res["errors"].append(f"第{i}行：{nid} 所属合同 {cid} 未登记，已照常导入（请后续先补合同）")
            # 金额/日期异常不再拦截：解析失败按 0 / 留空进入。
            try:
                amt = Decimal(_num_norm(row.get("amount"),
                                        _col_units.get("amount", "")) or "0")
            except Exception:
                res["errors"].append(f"第{i}行：{nid} 金额格式错误，按 0 导入")
                amt = Decimal("0")
            # 负数与超长留空（口径同 contracts 分支）。
            if amt is not None and amt < 0:
                res["errors"].append(f"第{i}行：{nid} 金额为负数（{amt}），已留空，请回源表核对")
                amt = None
            elif amt is not None and abs(amt) > _AMOUNT_MAX_ABS:
                res["errors"].append(f"第{i}行：{nid} 金额超出可表示范围（{amt}），已留空，请回源表核对")
                amt = None
            due_raw = str(row.get("due_date", "") or "").strip()
            due_s = _date_norm(due_raw)
            due = L.parse_date(due_s) if due_s else None
            if due_raw and not due:
                res["errors"].append(
                    f"第{i}行：{nid} 的「应付日」无法识别为日期（原值「{due_raw}」），已留空，请回源表核对")
            try:
                paid = Decimal(_num_norm(row.get("paid_amount"),
                                         _col_units.get("paid_amount", "")) or "0")
            except Exception:
                res["errors"].append(f"第{i}行：{nid} 已付金额格式错误，按 0 导入")
                paid = Decimal("0")
            # 金额被留空（负数/超长）时，状态推导仍要一个数字 → 按 0 参与计算，但落库留空。
            status = L.derive_node_status(due, (amt if amt is not None else Decimal("0")),
                                          paid, today)
            new_node = {"node_id": nid, "contract_id": cid,
                        "desc": row.get("desc", ""),
                        "amount": (f"{amt:.2f}" if amt is not None else ""),
                        "due_date": due.isoformat() if due else "",
                        "invoice_no": row.get("invoice_no", ""),
                        "request_date": "", "status": status,
                        "paid_amount": f"{paid:.2f}"}
            for k in ext_keys:                     # 动态列：未填即空
                new_node[k] = str(row.get(k, "") or "")
            db.append(new_node)
            exist_ids.add(nid)
            res["imported"] += 1
        repo.write_csv(path, write_header, db)
    res["errors"] = res["errors"][:_MAX_ERRORS]
    res["ok"] = True
    return res


def _decode_upload(data: dict) -> tuple[list[tuple[str, list[list[str]]]], str, list[tuple[str, int]]]:
    """把上传内容（base64 文件 或 粘贴文本）解析成 [(表名, rows), ...] + 来源说明。

    仅本机解析：文件内容不写入磁盘、不发往任何外部服务。
    """
    from table_io import decode_text, html_table_rows, sniff_format, text_rows, xlsx_sheets
    b64 = str(data.get("file_b64") or "").strip()
    fname = str(data.get("file_name") or "").strip()
    if not b64:
        text = str(data.get("csv", "") or "").lstrip("\ufeff")
        if not text.strip():
            raise ValueError("内容为空：请选择文件或粘贴含表头的文本")
        return [("粘贴文本", text_rows(text))], "粘贴文本", []
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        raise ValueError(f"文件内容解码失败：{e}") from e
    fmt = sniff_format(raw, fname)
    if fmt == "empty":
        raise ValueError("文件内容为空")
    if fmt == "xls":
        raise ValueError("旧版 .xls 二进制格式不受支持：请在 Excel 中「另存为」.xlsx 或 CSV(UTF-8) 后重试")
    if fmt == "xlsb":
        raise ValueError(".xlsb 格式不受支持：请另存为 .xlsx 或 CSV 后重试")
    if fmt == "ooxml":
        try:
            from table_io import xlsx_hidden_sheets
            sheets = xlsx_sheets(raw)              # 默认只读可见页
            hidden = xlsx_hidden_sheets(raw)
        except Exception as e:
            raise ValueError(f"Excel 解析失败（{type(e).__name__}: {e}）") from e
        note = f"Excel 工作簿（导入 {len(sheets)} 个可见工作表）"
        if hidden:
            note += ("；另有 " + str(len(hidden)) + " 个隐藏工作表未导入："
                     + "、".join(n for n, _ in hidden))
        return [(nm, rws) for nm, rws in sheets], note, hidden
    if fmt == "html":
        return [(fname or "网页表格", html_table_rows(raw))], "HTML 表格（伪 xls）", []
    if fmt == "text":
        text, enc = decode_text(raw)
        return [(fname or "文本表格", text_rows(text))], f"文本表格（{enc} 编码）", []
    raise ValueError("无法识别的文件格式：支持 .xlsx/.xlsm/.csv/.txt/.tsv；"
                     ".xls 请在 Excel 中另存为 .xlsx 或 CSV 后重试")


def api_import(data: dict) -> dict:
    """一键导入本地表格数据（v1.1.1 多格式）。

    输入（二选一）：
      {file_b64, file_name, kind}：前端读取的文件（base64），服务端本机解析 ——
        支持 .xlsx/.xlsm（多工作表逐表自动识别类型）、.csv/.txt/.tsv
        （UTF-8/GBK 自动解码 + 分隔符嗅探）、HTML 伪 .xls；
      {csv, kind}：直接粘贴的文本（含表头行）。
      {pool}：可选，`ledger`（润达池，默认）/ `main`（晨越池）—— 两个池对等，导入时选择进哪个。
    规则：
      - 表头支持中文别名与单位后缀（如「合同金额（元）」）自动映射到台账标准列；
      - 表头行自动定位（容忍 Excel 顶部标题行/空行）；
      - **纯追加导入**（不覆盖、不拦截、不跳过）：每一行都新建一条；重新导入相同数据会再建一条
        （编号冲突自动顺延）；字段异常（金额/日期格式错、编号/名称空）一律照常进入，
        异常字段按 0 / 留空处理；仅整行全空才跳过；
      - 日期兼容 Excel 日期序列号与 yyyy-mm-dd 文本；
      - 新合同直接写入台账主档（**不建证据专卷目录**：2026-10-15 用户口径，原件现实管理）。
    """
    # 2026-10-23：导入会批量新建合同/节点，等于越权插入他人数据 → 仅超管/经营部可用
    _me = auth.get_request_user()
    if _me and _me.get("role") not in U.SEE_ALL_ROLES:
        return {"ok": False, "error": "只有超级管理员或经营部可以导入数据"}
    _ensure_ledger_files()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if pool == "main":
        _ensure_pool_files()
    kind = str(data.get("kind") or "auto")
    try:
        tables, source, hidden_sheets = _decode_upload(data)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"导入失败（{type(e).__name__}: {e}）"}

    result = {"ok": True, "kind": kind, "imported": 0, "updated": 0, "skipped": 0, "nodes": 0,
              "errors": [], "warns": [], "source": source, "sheets": [], "skips": [],
              # 2026-11-02：被隐藏、因此**没有导入**的工作表 —— 前端要显式提示，
              # 否则用户以为"整份文件都导了"，实际只导了可见页（或反之）。
              "skipped_hidden": [{"name": n, "rows": c} for n, c in hidden_sheets]}
    if hidden_sheets:
        result["errors"].append(
            "已跳过 " + str(len(hidden_sheets)) + " 个隐藏工作表："
            + "、".join(f"{n}（{c} 行）" for n, c in hidden_sheets)
            + "。它们在你文件里是隐藏状态，Excel 底部看不到；如果确实要导，请先在 Excel 里取消隐藏再导入。")
    # 快照里记的「来源」优先用文件名（`source` 只是格式描述，如「Excel 工作簿（9 个工作表）」）
    map_source = str(data.get("file_name") or source or "")
    # 2026-11-20：确认页传回的列映射（按工作表名索引）。没传 = 走自动识别（老行为不变）。
    _mapping = data.get("mapping")
    if not isinstance(_mapping, dict):
        _mapping = {}
    _imp_cid = str(data.get("company_id") or "").strip() or _current_company_id()
    kinds: list[str] = []
    multi = len(tables) > 1
    for label, rows in tables:
        if not rows or not any(any(str(c or "").strip() for c in r) for r in rows):
            result["sheets"].append({"name": label, "kind": "", "imported": 0, "updated": 0,
                                     "skipped": 0, "nodes": 0, "error": "空工作表，已跳过"})
            continue
        # 2026-11-19 用户口径：「池就池，不用分库了，一个表一个池」。
        # 2026-11-27：库彻底下线，`_import_table` 的 lib 参数保留但不起作用，直接传空串。
        one = _import_table(rows, kind, map_source, pool, "",
                            company_id=_imp_cid,
                            override=(_mapping.get(label) if isinstance(_mapping.get(label), dict) else None))
        item = {"name": label, "kind": one.get("kind", ""),
                "imported": one["imported"], "updated": one.get("updated", 0),
                "skipped": one["skipped"], "nodes": one.get("nodes", 0),
                "error": one.get("error", ""), "skips": one.get("skips", []),
                # ⚠️ 不要在这里再放 errors/warns —— 下面循环已把它们并入总表，
                # 前端会同时读总表和工作表，两份都带就重复显示（2026-11-17 实测 8 条变 16 条）。
                }
        result["sheets"].append(item)
        if one.get("error"):
            result["errors"].append(f"[{label}] {one['error']}")
            continue
        result["imported"] += one["imported"]
        result["updated"] += one.get("updated", 0)
        result["skipped"] += one["skipped"]
        result["nodes"] += one.get("nodes", 0)
        for s in item["skips"]:                  # 跳过明细：带上工作表名，便于回源表核对
            result["skips"].append(dict(s, sheet=label if multi else ""))
        if one.get("kind"):
            kinds.append(one["kind"])
        for e in one["errors"]:
            result["errors"].append(f"[{label}] {e}" if multi else e)
        # 2026-11-17：warns（导入值与源表不一致，如金额是文字）要与 errors 一起往上传，
        # 否则前端永远收不到 —— 之前只合并了 errors，黄色提醒整批丢失。
        for w in one.get("warns", []):
            result["warns"].append(f"[{label}] {w}" if multi else w)
        # 2026-11-13：列长截断警告（写库时由 repo_db 收集）。不提示的话，用户会以为
        # 导进去的就是源表原样，而实际上某列被按表宽截短了。
        try:
            import repo_db as _rdb
            for _w in _rdb.CLIP_WARNINGS:
                result["errors"].append(f"[{label}] {_w}" if multi else _w)
        except Exception:
            pass

    done = [s for s in result["sheets"] if not s.get("error")]
    if not done:
        return {"ok": False, "error": result["errors"][0] if result["errors"]
                else "未导入任何数据（文件为空或表头无法识别）", "sheets": result["sheets"]}
    uniq = sorted(set(kinds))
    result["kind"] = uniq[0] if len(uniq) == 1 else "mixed"
    # ⚠️ 判据：纯追加模式下只要 import 了行就算成功；只有「没有任何表导入行」才判失败。
    if result["imported"] == 0 and result["skipped"] == 0 and result["updated"] == 0:
        result["ok"] = False
        result["error"] = "未导入任何数据：请检查表头与必填字段"
    # 2026-11-20：记住这次确认的列映射（用户勾了「记住」才写）。写记忆失败不影响导入结果，
    # 但要在 warns 里说一声 —— 静默失败会让用户以为下次能自动识别，实际每次都要手点。
    if data.get("remember"):
        try:
            _n = _remember_mapping(data, pool, _imp_cid)
            result["remembered"] = _n
        except Exception as _e:
            result["warns"].append(f"列映射没能记住（不影响本次导入）：{type(_e).__name__}: {_e}")
    result["errors"] = result["errors"][:_MAX_ERRORS]
    return result
