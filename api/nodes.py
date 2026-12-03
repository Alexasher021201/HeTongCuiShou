# -*- coding: utf-8 -*-
"""应收节点 / 收款明细（2026-12-03 第 2 步·第二批）

从 `server.py` 搬来的这一簇：

    api_add_receivable / api_add_pool_receivable   新增节点（两池各一套入口）
    api_update_receivable                          改节点（改已收走期初明细，禁 paid_override）
    api_delete_receivable                          删节点（删了已收要清零）
    api_add_nodes_batch                            批量加节点（251 行，本域最大）
    api_node_payment_add / edit / del              收款明细增改删
    api_node_payments                              收款明细列表（只读）
    _recalc_contract_money / _sync_contract_money  改金额/已收后的四列重算
    _node_auto_number                              节点自动编号

⚠️ 本域是**写操作最密**的地方，黄金快照覆盖不到（快照只跑只读接口）。
搬迁只保证「代码位置变了、逻辑没变」，写入正确性靠数据指纹 + 人工点。

铁律照旧：
  · 改金额 → 后端重算 4 列；改已收 → 走 `_plan_paid_edit` / `_apply_paid_edit`，禁 `paid_override`
  · 预付款、结算每合同唯一（前端置灰 + 后端三处兜底）
  · 「合同款」汇总节点数据留、展示滤（`visibleNodes`），删了已收清零
"""
from __future__ import annotations

import json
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
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api_base import (NODE_ATTACH_COL, POOL_DIR, ROOT, _POOL_KEY_RE, _UNIT_SCALES, _alias_hit,
                      _attach_safe_name, _contract_ref_of, _contract_row_for_write,
                      _current_company_id, _date_norm, _db_pool_rows, _dec_or_zero,
                      _default_company_id, _ensure_contract_visible, _ensure_ledger_files,
                      _ensure_pool_files, _ext_col_keys, _guard_contract_write, _is_retention,
                      _key_aliases, _ledger_denied, _load_all, _load_pool, _norm_pool,
                      _num_norm, _pool_dir, _pool_of_dir, _pools_for, _read_csv_dicts,
                      _ref_int, _strip_num_symbols, _vis_cache, _vis_pair, _visible_cids,
                      _visible_refs)

def _next_node_id(cid: str, rows: list[dict], ref: int | str | None = None) -> str:
    """节点编号自动顺延：`{合同编号}#{合同id}-01`、`-02`…

    2026-11-16 用户口径：编号要**既能唯一区分、又能看出归属**。
    - 归属：前缀就是合同编号（人一眼看出是哪份合同）
    - 区分：`#12` 是合同内部主键 —— 源表有同编号的两份合同（009），
      带上 id 后 `...#12-01` 与 `...#250-01` 不会混
    只在**该合同自己的节点**里找空位，不再做全局判重。
    """
    tag = f"{cid}#{ref}" if ref not in (None, "", 0) else cid
    used = {str(r.get("node_id", "")) for r in rows}
    n = 1
    while f"{tag}-{n:02d}" in used:
        n += 1
    return f"{tag}-{n:02d}"


def api_add_receivable(data: dict) -> dict:
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 2026-10-20 用户口径：只强制「合同编号」（节点归属），金额/其余栏没填就留空（amount 空 → 0）。
    required = ["contract_id"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if data["contract_id"] not in {c.contract_id for c in _load_all()[1].contracts}:
        return {"ok": False, "error": "合同编号不存在"}
    try:
        due = date.fromisoformat(str(data["due_date"])) if str(data.get("due_date", "")).strip() else None
        amt = Decimal(_num_norm(str(data["amount"]))) if str(data.get("amount", "")).strip() else Decimal("0")
    except Exception:
        # 2026-12-01 QA：原来这里直接把异常拼进提示，用户填「abc」会看到
        # 「格式错误: [<class 'decimal.ConversionSyntax'>]」—— 改成说人话。
        return {"ok": False, "error": "金额或日期格式不正确（金额只能填数字，日期用日期选择器）"}
    # 2026-11-30 用户口径：节点金额不许为负。`api_update_receivable` 早就拦了，
    # **新增这条路原来没拦** —— 图 6/7 那个 ¥-11,000 的进度款就是这么进来的。
    # 注意：收款明细（node_payment）的负数仍允许，那是红冲/退款，不是这里。
    if amt < 0:
        return {"ok": False, "error": "金额不能为负数"}
    import csv as _csv
    # 2026-10-30：写到合同所在的库目录（手动建的合同落在「手工登记」库），
    # 不写池根 —— 池根在库模式下没有对应容器。
    _base = _pool_dir(_norm_pool(data.get("pool")))
    path = _base / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", _base)
    # 同 api_add_contract：整段持锁 + 原子写（并发下「自动顺延编号」也必须串行，否则会撞号）
    # 2026-11-16：**锁外**先解析合同主键 —— _load_all() 会触发 _ensure_ledger_files()，
    # 后者内部可能再取一次台账写锁；在锁内调用就是自己等自己（实测 30 秒后报
    # 「台账写锁等待超时」，新增节点接口整个挂掉）。
    _cid_now = str(data["contract_id"])
    _ref_guess = next((getattr(c, "id", None) for c in _load_all()[1].contracts
                       if c.contract_id == _cid_now), None)
    with L.ledger_write_lock():
        rows = repo.read_table(path, unscope=True)
        typed = str(data.get("node_id", "") or "").strip()
        nid = typed or _next_node_id(_cid_now, rows, _ref_guess)
        # 查重同样认显示编号写法：手输「39-01」而台账已有 CY-0039-01 → 判重，不再并存两个节点
        dup_nid = _alias_hit(nid, (r.get("node_id", "") for r in rows))
        if dup_nid is not None:
            same = "" if dup_nid == nid else f"（台账键 {dup_nid}）"
            return {"ok": False, "error": f"节点编号已存在: {disp_node_no(nid)}{same}"}
        # 2026-11-25 用户口径：预付款 / 结算 一个合同各只能有一个
        _kind = _node_single_kind(data.get("desc"))
        if _kind:
            _ref_now = _ref_guess or _contract_ref_of(_cid_now)
            _dup = _node_kind_conflict(rows, _ref_now, _kind)
            if _dup is not None:
                return _node_kind_dup_error(_kind, _dup)
        # 2026-11-12 口径「保存节点不再自动记为已收」：新节点一律 paid=0，
        # 收款只能由 node_payment 明细产出。**忽略**入参 paid_amount ——
        # 旧前端会传 amount（表格上没有「已收」输入框），等于把每个新节点记成已收，
        # 而明细表里一条记录都没有（2026-11-13 清理时发现，润达池/晨越池两处都有）。
        paid = Decimal("0")
        status = L.derive_node_status(due, amt, paid)
        # 2026-11-30：进度款自动编号（进度款1 / 进度款2 …），其它类型原样返回
        _desc_final = _node_auto_number(rows, _ref_guess, str(data.get("desc", "")))
        new_row = {"node_id": nid, "contract_id": data["contract_id"],
                   "desc": _desc_final, "amount": f"{amt:.2f}",
                   # 2026-11-04：界面新增的节点标 manual —— 合同「开票笔数」按
                   # 「源表值 + manual 节点数」算，导入生成的「合同款」不算。
                   "source": "manual",
                   "due_date": due.isoformat() if due else "",
                   "invoice_no": str(data.get("invoice_no", "") or ""),
                   "request_date": "", "status": status, "paid_amount": f"{paid:.2f}"}
        for k in ext_keys:                     # 动态列：未填即空
            new_row[k] = str(data.get(k, "") or "")
        rows.append(new_row)
        repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys), rows)
    return {"ok": True, "node_id": nid, "auto_id": not typed}


# 2026-11-25 用户口径：「尾款」改叫「结算」；**一个项目（合同）里预付款、结算各只能有一个**。
NODE_SINGLE_KINDS = ("预付款", "结算")


# 2026-11-30 用户口径：进度款可以有多笔，自动编号「进度款1 / 进度款2 / 进度款3」。
# 只在**新增**时编号 —— 编辑/改名不重编，否则改一次金额就把编号改掉了。
_NODE_AUTO_NUM_KINDS = ("进度款",)


def _node_auto_number(rows, ref, desc) -> str:
    """新增节点时给可重复的类型自动加序号。其它类型原样返回。

    规则（2026-11-30 用户口径「从 1 开始叠加」）：
        下一个序号 = max(本合同该类节点**条数**, 已有最大编号) + 1
    · 两条都没编号的「进度款」→ 下一条是「进度款3」（按条数走，符合"第 3 笔"）
    · 已有「进度款1/2/5」→ 下一条是「进度款6」（按最大编号走，绝不复用）
    · 一条都没有 → 「进度款1」
    只认 contract_ref 归户的行（两池同编号，按编号数会串）。
    """
    s = str(desc or "").strip()
    if s not in _NODE_AUTO_NUM_KINDS:
        return s
    r0 = str(ref or "")
    cnt = 0
    top = 0
    for r in rows or []:
        if str(r.get("contract_ref") or "") != r0:
            continue
        d = str(r.get("desc") or "").strip()
        if d == s:
            cnt += 1
            continue
        m = re.fullmatch(re.escape(s) + r"(\d+)", d)
        if m:
            cnt += 1
            top = max(top, int(m.group(1)))
    return f"{s}{max(cnt, top) + 1}"


def _node_single_kind(desc) -> str:
    """节点名称 → 「只能有一个」的类型；不是这两类返回空串。

    只认严格同名：前端下拉写入的就是干净值；「其他-预付款」属于「其他」，不参与唯一性
    （用户主动选了「其他」，责任在录入侧，这里不猜）。
    """
    s = str(desc or "").strip()
    return s if s in NODE_SINGLE_KINDS else ""


def _node_kind_conflict(rows, ref, kind, skip_nid="") -> dict | None:
    """同一合同是否已有该类型节点（skip_nid＝编辑时排除自己）。返回命中的行或 None。"""
    r0 = str(ref or "")
    for r in rows or []:
        if str(r.get("contract_ref") or "") != r0:
            continue
        if skip_nid and str(r.get("node_id") or "") == str(skip_nid):
            continue
        if _node_single_kind(r.get("desc")) == kind:
            return r
    return None


def _node_kind_dup_error(kind: str, row: dict) -> dict:
    nid = disp_node_no(str(row.get("node_id") or ""))
    return {"ok": False,
            "error": f"该项目已有「{kind}」节点（{nid}），一个合同只能有一个{kind}"}


def _node_rows_for(cid: str, pool: str = "ledger") -> tuple[list[dict], Path]:
    """取某合同所在池的应收表全部行 + 文件路径（写回要用）。"""
    base = _pool_dir(pool)
    # 节点可能落在某个库里 —— 先按合同反查所在库，再取该库的 receivables.csv
    d = _pool_dir(pool)
    path = d / "receivables.csv"
    # 库模式下 path 是「虚拟路径」，文件并不存在 —— 不能靠 exists() 判断
    rows = repo.read_table(path, unscope=True)
    return rows, path


def api_update_receivable(data: dict) -> dict:
    """修改一个应收节点（2026-10-30 用户口径：节点要能增删改查）。

    可改：名称 / 金额 / 到账日 / 已收金额 / 发票号。
    状态（未到期/逾期/已付清…）不让人手填，按金额与日期**重算**。
    允许把已收节点改小/改大 —— 录错了要能改（用户明确要求），改了只重算，不留痕。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "修改节点")
    if deny:
        return deny

    rows, path = _node_rows_for(cid, pool)
    hit = next((r for r in rows if str(r.get("node_id", "")) == nid), None)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{nid}"}

    desc = str(data.get("desc") if data.get("desc") is not None else hit.get("desc", "")).strip()
    if not desc:
        return {"ok": False, "error": "节点名称不能为空"}
    # 2026-11-25：把节点改名为 预付款/结算 时，同一合同也不能有第二个。
    # 本来就叫这个名字（只改金额/日期）不拦 —— 否则线上历史重复节点连金额都改不了。
    _kind = _node_single_kind(desc)
    if _kind and str(hit.get("desc") or "").strip() != _kind:
        _dup = _node_kind_conflict(rows, hit.get("contract_ref"), _kind, skip_nid=nid)
        if _dup is not None:
            return _node_kind_dup_error(_kind, _dup)

    raw_amt = data.get("amount")
    raw_amt = hit.get("amount", "") if raw_amt is None else raw_amt
    try:
        amt = Decimal(_num_norm(str(raw_amt))) if str(raw_amt).strip() else Decimal("0")
    except Exception:
        return {"ok": False, "error": f"金额格式错误：{raw_amt}"}
    if amt < 0:
        return {"ok": False, "error": "金额不能为负"}

    raw_due = data.get("due_date")
    raw_due = hit.get("due_date", "") if raw_due is None else raw_due
    due_s = _date_norm(str(raw_due)) if str(raw_due).strip() else ""
    if str(raw_due).strip() and not due_s:
        return {"ok": False, "error": f"到账日无法识别：{raw_due}"}

    # 2026-11-12 口径：已收金额由收款明细（node_payment）汇总，这里**不再接受手写**。
    # 2026-11-13 清理：旧前端把 paid_amount 回填成 amount → 改一次金额就把已收记成全额，
    # 而明细里没有对应记录。现在一律沿用行内原值，只改开票侧（名称/金额/开票日）。
    _paid_s = str(hit.get("paid_amount", "") or "").strip()
    try:
        paid = Decimal(_num_norm(_paid_s)) if _paid_s else Decimal("0")
    except Exception:
        paid = Decimal("0")

    due = date.fromisoformat(due_s) if due_s else None
    new_row = dict(hit)
    new_row.update({
        "desc": desc,
        "amount": f"{amt:.2f}",
        "due_date": due_s,
        "paid_amount": f"{paid:.2f}",
        "status": L.derive_node_status(due, amt, paid),
    })
    if data.get("invoice_no") is not None:
        new_row["invoice_no"] = str(data.get("invoice_no") or "")

    # 2026-11-12：把改动前的值带回去，操作日志显示「节点名称: A → B」。
    # 老行 `hit` 本来就在手上，直接比，不额外查库。
    _NODE_CN = {"desc": "节点名称", "amount": "金额", "due_date": "到账日",
                "paid_amount": "已收金额", "invoice_no": "发票号"}
    before: dict[str, str] = {}
    for _k in _NODE_CN:
        _ov = str(hit.get(_k, "") or "")
        _nv = str(new_row.get(_k, "") or "")
        if _ov != _nv:
            before[_k] = _ov
    applied = {k: str(new_row.get(k, "") or "") for k in before}

    with (L.ledger_write_lock(_pool_dir(pool)) if pool == "main" else L.ledger_write_lock()):
        cur = repo.read_table(path, unscope=True)
        out, found = [], False
        for r in cur:
            if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid:
                out.append({**r, **{k: new_row.get(k, r.get(k, "")) for k in r}})
                found = True
            else:
                out.append(r)
        if not found:
            return {"ok": False, "error": f"节点不存在：{nid}"}
        ext_keys = _ext_col_keys("receivables", path.parent)
        cols = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        repo.write_csv(path, cols, out)
    return {"ok": True, "node_id": nid, "status": new_row["status"],
            "before": before, "applied": applied,
            "labels": {k: _NODE_CN[k] for k in before}}


def _recompute_node_paid(cur, creg: int, nid: str, progress: str = "") -> tuple[str, str]:
    """按收款明细重算 node.paid_amount 并派生状态。**必须在事务内调用**。

    返回 (合计字符串, 状态)。节点不存在时返回 (合计, "")。
    """
    cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM node_payment "
                "WHERE contract_ref=%s AND node_id=%s", (creg, nid))
    _r = cur.fetchone()
    if _r is None:
        total = Decimal("0")
    else:
        _v = _r["s"] if isinstance(_r, dict) else _r[0]
        total = Decimal(str(_v if _v is not None else "0"))

    cur.execute("SELECT amount, due_date FROM node WHERE contract_ref=%s AND node_id=%s",
                (creg, nid))
    nrow = cur.fetchone()
    if nrow is None:
        return f"{total:.2f}", ""
    _amt, _due = (nrow["amount"], nrow["due_date"]) if isinstance(nrow, dict) else (nrow[0], nrow[1])
    amt = Decimal(str(_amt if _amt is not None else "0"))
    due = _due if isinstance(_due, date) else L.parse_date(_due)
    status = L.derive_node_status(due, amt, total, date.today(), progress or "")
    cur.execute("UPDATE node SET paid_amount=%s, status=%s "
                "WHERE contract_ref=%s AND node_id=%s",
                (f"{total:.2f}", status, creg, nid))
    return f"{total:.2f}", status


def _record_payment(cur, creg: int, nid: str, amount, paid_date=None,
                    note: str = "", created_by: str = "") -> tuple[str, str]:
    """**唯一**的「记一笔收款」入口：插明细 → 重算该节点已收/状态。

    必须在事务内调用（`cur` 必须是事务游标）。
    合同级金额**不在这里改** —— 调用方在事务提交后调 `_sync_contract_money`（单笔），
    或导入末尾调 `_sync_contract_money_bulk`（批量）。原因见 `_sync_contract_money`
    的 docstring：事务刚提交时读连接可能还在旧快照上，事务里重算会空转。

    为什么只留这一个入口（2026-11-14 用户口径，逐字）：
        「对，直接把这个期初改成登记收款，然后直接加到那个模块里面，
          不是有统一接口吗，把这个模块直接放到那里面就可以了」

    以前「已收」有**三个**写入口：导入直接写 `node.paid_amount`、旧接口
    `api_node_confirm` 直接写、新增收款写明细。三个入口＝三套口径，
    最终表现就是「已收自己消失」（11-14 实测 332.8 万）。
    现在：只有这里能插明细，只有 `_recompute_node_paid` 能改 `node.paid_amount`，
    所以节点的已收**结构上**必然等于它自己的明细合计 —— 不靠"记得同步"。
    """
    cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
    _p = cur.fetchone()
    progress = str((_p["progress"] if isinstance(_p, dict) else _p[0]) if _p else "") or ""
    cur.execute("INSERT INTO node_payment (contract_ref, node_id, amount, paid_date, "
                "note, created_by) VALUES (%s,%s,%s,%s,%s,%s)",
                (creg, nid, f"{Decimal(str(amount)):.2f}", paid_date or None,
                 note or None, created_by or None))
    return _recompute_node_paid(cur, creg, nid, progress)


def _payments_of(creg: int, nid: str) -> list[dict]:
    """某节点的收款明细（按到账日升序，同日按 id）。"""
    import repo_db
    rows = repo_db.db.rows(
        "SELECT id, amount, paid_date, note, created_by, created_at FROM node_payment "
        "WHERE contract_ref=%s AND node_id=%s ORDER BY paid_date, id", (creg, nid))
    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "amount": f"{Decimal(str(r['amount'] if r['amount'] is not None else '0')):.2f}",
            "paid_date": str(r["paid_date"] or ""),
            "note": str(r["note"] or ""),
            "created_by": str(r["created_by"] or ""),
            "created_at": str(r["created_at"] or ""),
        })
    return out


def _rows_of_contract(rows: list[dict], ref=0, cid: str = "") -> list[dict]:
    """从一批台账行里挑出属于**某一份**合同的节点（2026-11-13）。

    编号允许重复（源表就有两组），所以优先比 `contract_ref`；行里没有它
    （CSV 回退 / 未迁移的老行）时才退回比编号 —— 那种情况下编号本身就是唯一的，口径不变。
    """
    _r = _ref_int(ref)
    if _r:
        return [r for r in rows if _ref_int(r.get("contract_ref")) == _r]
    if not cid:
        return []
    return [r for r in rows if str(r.get("contract_id", "")) == str(cid)]


# 合同金额汇总字段：写接口统一回给前端，抽屉按这一份原子更新，不再自己拿节点估合同已收。
# 口径 = `_recalc_contract_money` 写回合同表的那四列 + 基数（paid = 非质保节点已收合计），
# 与台账列表同一套节点口径；只读，不回写。
_MONEY_SUMMARY_COLS = ("amount", "paid_amount", "unpaid_by_invest",
                       "unpaid_by_contract", "collect_rate", "collect_rate_actual")


def _money_summary(crow: dict) -> dict:
    out = {}
    for k in _MONEY_SUMMARY_COLS:
        v = crow.get(k, "")
        out[k] = "" if v is None else str(v)
    return out


def _sync_contract_money(cid: str, pool: str, nid: str = "", new_paid: str = "", ref=0) -> dict:
    """收款变动后重算合同 4 个金额列，并回传重算后的合同金额汇总。

    `nid` / `new_paid`：刚改过的那个节点及其新合计。
    **必须传**——事务刚提交时，`repo` 的读连接可能还停在旧快照上，
    读到旧 paid_amount 会让重算是空转（2026-11-12 实测踩过：节点已 5001，合同仍 475669）。

    `ref`：合同内部主键（2026-11-13）。编号重复时必须传，否则重算会落到第一条同编号合同上。

    返回 `{"changed": [列名], "summary": {金额列: 值}}`。
    原返回裸 list 时前端只能等下一次全量刷新；现在写接口直接带 summary，
    抽屉可在同一次响应里更新，不用先画旧值再纠正。
    """
    # 必须按合同反查它所在的库 —— 直接 _pool_dir(pool) 在"库"模式下读不到这份合同，
    # crow 会取到 None，重算静默空转（2026-11-12 实测：节点已 5001，合同纹丝不动）。
    d = _pool_dir(pool)
    rows, _ = _node_rows_for(cid, pool)
    rows = _rows_of_contract(rows, ref, cid)
    if nid and new_paid != "":
        for r in rows:
            if str(r.get("node_id", "")) == nid:
                r["paid_amount"] = new_paid
    craw = repo.read_table(d / "contracts.csv", unscope=True)
    _r = _ref_int(ref)
    crow = next((r for r in craw
                 if (_ref_int(r.get("id")) == _r if _r else str(r.get("contract_id", "")) == cid)),
                None)
    if crow is None:
        return {"changed": [], "summary": {}}
    info = _recalc_contract_money(crow, rows, _r)
    if info.get("changed"):
        repo.write_csv(d / "contracts.csv",
                       L.merge_ledger_header(L.CONTRACT_COLS, d / "contracts.csv",
                                             _ext_col_keys("contracts", d)), craw)
    return {"changed": info.get("changed") or [], "summary": _money_summary(crow)}


def api_node_payment_add(data: dict) -> dict:
    """POST /api/node_payment_add —— 新增一条收款记录（点一次「确认收款」＝记一笔）。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "登记收款")
    if deny:
        return deny

    # 空金额不允许；0 和负数允许（红冲/退款），前端已确认
    raw_amt = data.get("amount")
    if raw_amt is None or str(raw_amt).strip() == "":
        return {"ok": False, "error": "请填写到账金额"}
    try:
        amt = Decimal(_num_norm(str(raw_amt)))
    except Exception:
        return {"ok": False, "error": f"金额格式错误：{raw_amt}"}

    paid_date = _date_norm(str(data.get("paid_date") or "")) or date.today().isoformat()
    note = str(data.get("note") or "").strip()[:255]
    creg = _contract_ref_of(cid, data.get("ref"))
    if creg is None:
        return {"ok": False, "error": f"合同不存在：{cid}"}
    me = auth.get_request_user() or {}

    import repo_db
    # 2026-11-18 修数据漏洞：原来不校验节点是否存在就直接写 node_payment。
    # 实测给一个不存在的 node_id（S-1#1-02）记 120 元，接口回 ok、钱写进明细，
    # 但合同已收是按节点算的，节点查不到 → 这笔钱在界面上凭空消失，
    # 等哪天建了同编号的节点又会突然冒出来。这里先挡住。
    _node_hit = repo_db.db.rows(
        "SELECT 1 FROM node WHERE contract_ref=%s AND node_id=%s", (creg, nid))
    if not _node_hit:
        return {"ok": False, "error": f"节点不存在：{nid}（可能已被删除，请刷新页面后重试）"}
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 2026-11-14：改走唯一入口 `_record_payment`（插明细 + 重算节点已收）
                total, status = _record_payment(cur, creg, nid, amt, paid_date, note,
                                                str(me.get("name") or ""))
    except Exception as e:
        return {"ok": False, "error": f"登记收款失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payment_edit(data: dict) -> dict:
    """POST /api/node_payment_edit —— 修改某条收款（金额 / 日期 / 备注）。"""
    try:
        pid = int(data.get("payment_id") or 0)
    except Exception:
        pid = 0
    if not pid:
        return {"ok": False, "error": "缺少收款记录编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)

    import repo_db
    hit = repo_db.db.rows(
        "SELECT p.contract_ref, p.node_id, c.contract_id FROM node_payment p "
        "JOIN contract c ON c.id=p.contract_ref WHERE p.id=%s", (pid,))
    if not hit:
        return {"ok": False, "error": "收款记录不存在"}
    creg = int(hit[0]["contract_ref"])
    nid = str(hit[0]["node_id"])
    cid = str(hit[0]["contract_id"])
    deny = _guard_contract_write(cid, _pool_dir(pool), "修改收款")
    if deny:
        return deny

    sets, args = [], []
    if data.get("amount") is not None and str(data.get("amount")).strip() != "":
        try:
            amt = Decimal(_num_norm(str(data.get("amount"))))
        except Exception:
            return {"ok": False, "error": f"金额格式错误：{data.get('amount')}"}
        sets.append("amount=%s")
        args.append(f"{amt:.2f}")
    if data.get("paid_date") is not None:
        pd = _date_norm(str(data.get("paid_date") or ""))
        if not pd:
            return {"ok": False, "error": "到账日无法识别"}
        sets.append("paid_date=%s")
        args.append(pd)
    if data.get("note") is not None:
        sets.append("note=%s")
        args.append(str(data.get("note") or "").strip()[:255] or None)
    if not sets:
        return {"ok": False, "error": "没有要修改的内容"}

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("UPDATE node_payment SET " + ", ".join(sets) + " WHERE id=%s",
                            tuple(args + [pid]))
                total, status = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"修改失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payment_del(data: dict) -> dict:
    """POST /api/node_payment_del —— 删除某条收款，汇总随之回退。"""
    try:
        pid = int(data.get("payment_id") or 0)
    except Exception:
        pid = 0
    if not pid:
        return {"ok": False, "error": "缺少收款记录编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)

    import repo_db
    hit = repo_db.db.rows(
        "SELECT p.contract_ref, p.node_id, c.contract_id FROM node_payment p "
        "JOIN contract c ON c.id=p.contract_ref WHERE p.id=%s", (pid,))
    if not hit:
        return {"ok": False, "error": "收款记录不存在"}
    creg = int(hit[0]["contract_ref"])
    nid = str(hit[0]["node_id"])
    cid = str(hit[0]["contract_id"])
    deny = _guard_contract_write(cid, _pool_dir(pool), "删除收款")
    if deny:
        return deny

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("DELETE FROM node_payment WHERE id=%s", (pid,))
                total, status = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"删除失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payments(q: dict | None = None) -> dict:
    """GET /api/node_payments?contract=[&node=] —— 收款明细。

    不传 `node` → 返回该合同**全部节点**的明细（按 node_id 分组）。
    节点弹窗一次请求就能拿到整页数据，不必每个节点调一次。
    """
    q = q or {}
    cid = str(q.get("contract") or "").strip()
    nid = str(q.get("node") or "").strip()
    if not cid:
        return {"ok": False, "error": "缺少合同编号", "payments": [], "by_node": {}}
    if _ledger_denied():
        return {"ok": False, "error": "无权查看", "payments": [], "by_node": {}}
    # 🚨 2026-11-14 修：这里原来写的是 `data.get("ref")` —— 本函数没有 `data` 这个变量
    # （入参叫 `q`），NameError → 接口 500 → 前端 catch 后显示「还没有收款记录」。
    # 后果：收款明细**从来没显示过**（11-13 加 ref 时写错的），用户看到的是"已收金额有、
    # 但一条记录都没有"。改成 `q`。
    creg = _contract_ref_of(cid, q.get("ref"))
    if creg is None:
        return {"ok": False, "error": f"合同不存在：{cid}", "payments": [], "by_node": {}}

    if nid:
        items = _payments_of(creg, nid)
        total = sum((Decimal(p["amount"]) for p in items), Decimal("0"))
        return {"ok": True, "payments": items, "total": f"{total:.2f}",
                "count": len(items), "by_node": {nid: items}}

    import repo_db
    rows = repo_db.db.rows(
        "SELECT node_id, id, amount, paid_date, note, created_by, created_at "
        "FROM node_payment WHERE contract_ref=%s ORDER BY node_id, paid_date, id", (creg,))
    by_node: dict[str, list] = {}
    for r in rows:
        by_node.setdefault(str(r["node_id"]), []).append({
            "id": int(r["id"]),
            "amount": f"{Decimal(str(r['amount'] if r['amount'] is not None else '0')):.2f}",
            "paid_date": str(r["paid_date"] or ""),
            "note": str(r["note"] or ""),
            "created_by": str(r["created_by"] or ""),
            "created_at": str(r["created_at"] or ""),
        })
    return {"ok": True, "by_node": by_node, "payments": [], "total": "0.00",
            "count": len(rows)}


def api_delete_receivable(data: dict) -> dict:
    """删除一个应收节点（2026-10-30）。允许删已收款的节点 —— 录错要能纠正。

    ⚠️ 只删记录，**不删 COS 里的凭证文件**（密钥无删除权限）；
    留下的文件由 check_orphans.py 定期列出，人工清理。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "删除节点")
    if deny:
        return deny

    rows, path = _node_rows_for(cid, pool)
    target = next((r for r in rows if str(r.get("node_id", "")) == nid), None)
    if target is None:
        return {"ok": False, "error": f"节点不存在：{nid}"}
    paid = _dec_or_zero(target.get("paid_amount"))

    with (L.ledger_write_lock(_pool_dir(pool)) if pool == "main" else L.ledger_write_lock()):
        cur = repo.read_table(path, unscope=True)
        out = [r for r in cur
               if not (str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid)]
        if len(out) == len(cur):
            return {"ok": False, "error": f"节点不存在：{nid}"}
        ext_keys = _ext_col_keys("receivables", path.parent)
        cols = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        repo.write_csv(path, cols, out)

    # 🚨 2026-11-20 修复：`write_csv` 的差集删除现在有护栏（本次行数 ≥ 库内现有行数才删），
    # 删单条时 out 比库里少一行，护栏认为「这是局部写，别删别人」→ 节点根本没删掉，
    # 接口却回 ok（实测：删 CY-JL-2019-001#1-02 后库里还在，节点数 251 不变）。
    # 删除是明确意图，这里按 (合同, 节点) 精确删，不依赖差集逻辑。
    try:
        import repo_db as _rdb_del
        _creg_del = _contract_ref_of(cid, data.get("ref"))
        # 2026-11-25 修「假成功」：原来 `_contract_ref_of` 拿到错的 ref（或 None）时
        # DELETE 影响 0 行，接口照样回 ok:true —— 实测传 ref=303 删 ref=1 的节点，
        # 库里行还在，前端/脚本都以为删掉了。现在 0 行就是失败，明确报错。
        if _creg_del is None:
            return {"ok": False, "error": f"找不到合同：{cid}"}
        with _rdb_del.db.tx() as _c1:
            with _c1.cursor() as _cur1:
                _cur1.execute("DELETE FROM node WHERE contract_ref=%s AND node_id=%s",
                              (_creg_del, nid))
                if int(_cur1.rowcount or 0) <= 0:
                    raise RuntimeError(f"库里没有这条节点（{nid}，contract_ref={_creg_del}），未删除任何行")
    except Exception as e:
        return {"ok": False, "error": f"节点删除失败：{e}"}

    # 2026-11-18：节点删了，它的收款明细必须一起删 —— 否则 node_payment 里留着孤儿行，
    # 这笔钱既不在节点上（合同已收按节点算，会凭空变少），也不算丢，属于最难查的那种账。
    # 删了多少条如实回给前端，用户至少能看到"连带删掉了几笔收款"。
    _pay_deleted = 0
    try:
        import repo_db as _rdb
        _creg = _contract_ref_of(cid, data.get("ref"))
        if _creg is not None:
            with _rdb.db.tx() as _conn:
                with _conn.cursor() as _cur:
                    _cur.execute("DELETE FROM node_payment WHERE contract_ref=%s AND node_id=%s",
                                 (_creg, nid))
                    _pay_deleted = int(_cur.rowcount or 0)
    except Exception:
        _pay_deleted = 0
    # 2026-11-18 实测：删掉带收款的节点后，合同表里存着的 paid_amount 没重算
    # （接口是现算所以显示对，但库里那列还是旧值，驾驶舱/工作台读列就会多算）。
    # 这里补一次回写，与"记收款/改节点"走同一个函数。
    _sync = {"changed": [], "summary": {}}
    try:
        _creg2 = _contract_ref_of(cid, data.get("ref"))
        _sync = _sync_contract_money(cid, pool, "", "", _creg2 or 0)
    except Exception as e:
        ACL.exc("api_delete_receivable", e)
    return {"ok": True, "node_id": nid, "removed_paid": f"{paid:.2f}",
            "removed_payments": _pay_deleted,
            "had_attachment": bool(str(target.get("paid_attachment") or "").strip()),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_add_nodes_batch(data: dict) -> dict:
    """一次给一份合同登记 / **改写**多个应收节点（「新增应收节点」卡的保存入口）。

    校验（用户口径）：除质保金外各节点金额之和 **必须等于** 该合同的「实际合同额」($amount)，
    不等 → 整单不创建并回报差额。质保金不计入合计，也不参与校验。

    2026-10-22 用户口径：「已经添加过的节点再次选择就同步出来可以增删改查，增删改查以后
    数据状态也要更新」→ 节点项可带 `node_id`：
      · `node_id` 为空 → 新建（编号按 `{合同}-NN` 顺延）；
      · `node_id` 有值且命中该合同已有节点 → **就地改写** desc/amount/due_date，
        `status` 按新金额与新已收重算（`derive_node_status`），`paid_amount` 保留不清零；
      · 入参里没出现的已有节点（前端点 × 删掉的）→ **删除该行**，但**已收款节点拒绝删除**
        （钱已经收了，删节点会让合同金额对不上账）。
    ⚠️ 必须显式传 `sync=1` 才走「删除未出现节点」的差集逻辑 —— 老调用方（只新建）保持原行为。
    整段持池锁 + 原子落盘。
    """
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}       # 2026-11-10：支持企业自建池（p3、p4…）
    if pool == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    # 2026-10-24：按「这条合同实际所在的目录」定位 —— 只认池根会在「整个池」视图下报「合同不存在」
    cid_in = str(data.get("contract_id") or "").strip()
    d = _pool_dir(pool)
    items = data.get("nodes") or []
    sync = str(data.get("sync") or "").strip() in ("1", "true", "yes", "on")
    if not cid_in:
        return {"ok": False, "error": "合同编号为空"}
    if not isinstance(items, list):
        return {"ok": False, "error": "nodes 必须是数组"}
    # 2026-10-22 用户口径：「如果提交的是空白的就恢复到没有提交过节点的状态，
    # 就是默认一个节点的那个状态」→ 允许 nodes 为空（配合 sync=1 = 删光明细节点，
    # 让该合同退回导入时那条汇总「合同款」）。空提交时跳过合计校验。
    if not items and not sync:
        return {"ok": False, "error": "至少要有 1 个应收节点"}
    # 2026-10-23：先判权限再动节点
    deny = _guard_contract_write(cid_in, d, "修改")
    if deny:
        return deny
    # 2026-11-19：节点审核分支已删除。原因：能走到这里的角色（超管/企管/经营部）
    # 全都在 SEE_ALL_ROLES 里，永远不会触发；只读身份（领导/片区/负责人）在
    # SCOPE_WRITE 就被 403 挡住，也到不了这里。留着只是死代码，容易误以为还有审批环节。
    if pool == "main":
        _ensure_pool_files()
    cpath = d / "contracts.csv"
    # ⚠️ 这里在写锁之外读、后面要整表写回 → 必须 unscope，否则会把不可见的合同行删掉
    crow_list = _read_csv_dicts(cpath, unscope=True)
    # 2026-11-13：优先按**内部主键**定位。编号允许重复（源表就有两组），
    # 只按编号找会命中第一条，导致「改 A 的节点、写到 B 身上」。
    ref_in = _ref_int(data.get("ref"))
    if ref_in:
        crow = next((r for r in crow_list if _ref_int(r.get("id")) == ref_in), None)
        if crow is None:
            return {"ok": False, "error": f"所选池里没有编号为 {ref_in} 的合同（可能已被删除，请刷新）"}
        hit = str(crow.get("contract_id") or "")
    else:
        hit = _alias_hit(cid_in, (r.get("contract_id", "") for r in crow_list))
        if hit is None:
            return {"ok": False, "error": f"所选池里没有合同「{cid_in}」"}
        # 2026-11-13：编号重复时只按编号无法判断改的是哪一份 —— 宁可直接拒绝，
        # 也不能"取第一条"悄悄写到另一份合同上（那会改错金额、还能把别人的节点删掉）。
        _same = [r for r in crow_list if str(r.get("contract_id", "")) == hit]
        if len(_same) > 1:
            return {"ok": False,
                    "error": f"编号「{hit}」对应 {len(_same)} 份合同，无法确定改哪一份。"
                             f"请从台账表格点「节点」按钮进入后再保存（那里会带上内部编号）。"}
        crow = next(r for r in crow_list if str(r.get("contract_id", "")) == hit)
    _ref_now = _ref_int(crow.get("id"))
    total = _dec_or_zero(crow.get("amount"))
    if total <= 0:
        return {"ok": False,
                "error": "该合同的「实际合同额」为空或 0，无法校验节点合计（请先补实际合同额）"}

    parsed: list[dict] = []
    for n, it in enumerate(items, start=1):
        desc = str(it.get("desc") or "").strip()
        if not desc:
            return {"ok": False, "error": f"第 {n} 个节点没有名称"}
        raw_amt = str(it.get("amount") or "").strip()
        if not raw_amt:
            return {"ok": False, "error": f"节点「{desc}」没有填金额"}
        try:
            amt = Decimal(_num_norm(raw_amt))
        except Exception:
            return {"ok": False, "error": f"节点「{desc}」金额格式错误：{raw_amt}"}
        if amt < 0:
            return {"ok": False, "error": f"节点「{desc}」金额不能为负"}
        due_raw = str(it.get("due_date") or "").strip()
        due_s = _date_norm(due_raw) if due_raw else ""
        if due_raw and not due_s:
            return {"ok": False, "error": f"节点「{desc}」应付日无法识别：{due_raw}"}
        parsed.append({"node_id": str(it.get("node_id") or "").strip(),
                       "desc": desc, "amount": amt, "due": due_s,
                       "retention": _is_retention(desc)})

    s_non = sum((p["amount"] for p in parsed if not p["retention"]), Decimal("0"))
    # 2026-10-30 用户口径：节点是**实收记录**，合计与合同额不一致是常态
    # （工程款分批到账、金额还会变），所以不再拒绝保存，只在返回里带差额让前端提示。
    _mismatch = None
    if s_non != total and parsed:
        _mismatch = {"sum": f"{s_non:.2f}", "total": f"{total:.2f}",
                     "diff": f"{s_non - total:.2f}"}
    if False and s_non != total and parsed:
        # 先给更好懂的提示：如果这次要删掉的节点里有「已收款」的，说明失败根源是它删不掉
        # （用户会以为是自己金额填错，实际是钱已经收了不能删）。只在 sync 差集模式下判断。
        if sync:
            rp0 = d / "receivables.csv"
            old = [r for r in (_read_csv_dicts(rp0))
                   if str(r.get("contract_id", "")) == hit]
            kept = {str(p["node_id"]) for p in parsed if p["node_id"]}
            paid_left = [str(r.get("node_id", "")) for r in old
                         if str(r.get("node_id", "")) not in kept
                         and (_dec_or_zero(r.get("paid_amount")) > 0
                              or str(r.get("status", "")) == "PAID")]
            if paid_left:
                return {"ok": False,
                        "error": f"有已收款的节点不能删除（{', '.join(paid_left)}），"
                                 f"所以剩余合计 {s_non:,.2f} ≠ 实际合同额 {total:,.2f}"
                                 f"（差 {s_non - total:+,.2f}）。",
                        "blocked": paid_left,
                        "sum": f"{s_non:.2f}", "total": f"{total:.2f}"}
        diff = s_non - total
        return {"ok": False,
                "error": f"除质保金外各节点合计 {s_non:,.2f} ≠ 实际合同额 {total:,.2f}"
                         f"（差 {diff:+,.2f}），未创建任何节点",
                "sum": f"{s_non:.2f}", "total": f"{total:.2f}", "diff": f"{diff:.2f}"}

    rpath = d / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", d)
    lock = L.ledger_write_lock(d) if pool == "main" else L.ledger_write_lock()
    today = date.today()
    with lock:
        rows = _read_csv_dicts(rpath)
        # 2026-11-13：按内部主键圈定"本合同的节点"。只比编号会把另一条同编号合同的
        # 节点也算进来 —— 差集删除时会被当"未出现"删掉，改金额时会被合计进去。
        mine = _rows_of_contract(rows, _ref_now, hit)
        by_id = {str(r.get("node_id", "")): r for r in mine}
        # 入参里要保留的已有节点（差集删除用）
        keep_ids: set[str] = set()
        created, updated = [], []
        for p in parsed:
            nid_in = p["node_id"]
            real = None
            if nid_in:
                real = nid_in if nid_in in by_id else _alias_hit(nid_in, by_id.keys())
                if real is None:
                    return {"ok": False,
                            "error": f"节点「{p['desc']}」的编号 {nid_in} 不属于本合同，"
                                     f"可能是别处已删除，请刷新后重试"}
            due = L.parse_date(p["due"]) if p["due"] else None
            if real is not None:
                # ---- 改写已有节点：保留 paid_amount，状态按新金额重算 ----
                r = by_id[real]
                paid = _dec_or_zero(r.get("paid_amount"))
                r["desc"] = p["desc"]
                r["amount"] = f"{p['amount']:.2f}"
                r["due_date"] = due.isoformat() if due else ""
                r["status"] = L.derive_node_status(due, p["amount"], paid, today,
                                                  str(crow.get("progress", "") or ""))
                keep_ids.add(real)
                updated.append(real)
                continue
            # ---- 新建节点 ----
            nid = _next_node_id(hit, rows, _ref_now)
            new_row = {"node_id": nid, "contract_id": hit, "contract_ref": _ref_now,
                       "desc": p["desc"],
                       "amount": f"{p['amount']:.2f}",
                       "due_date": due.isoformat() if due else "",
                       "invoice_no": "", "request_date": "",
                       "status": L.derive_node_status(due, p["amount"], Decimal("0"), today,
                                                      str(crow.get("progress", "") or "")),
                       "paid_amount": "0.00"}
            for k in ext_keys:
                new_row.setdefault(k, "")
            rows.append(new_row)
            keep_ids.add(nid)
            created.append(nid)

        removed: list[str] = []
        blocked: list[str] = []
        if sync:
            # 差集删除：本合同下、入参没保留的节点。已收款的一律不动（钱已经收了）。
            # ⚠️ 2026-10-22 用户口径：「提交空白的就恢复到没有提交过节点的状态，就是默认
            #    一个节点的那个状态」→ 允许删光明细后**重新生成**导入时那条汇总「合同款」
            #    （只在明细全删完、且该合同本来有汇总节点的场景）。
            drop = [r for r in mine if str(r.get("node_id", "")) not in keep_ids]
            # 2026-10-27 用户口径：「原有的 PDF 在节点变化以后存入第一个节点里面而不是丢弃」
            # → 先把被删节点上的凭证名收集起来，稍后挂到本合同第一个节点。
            _orphan_atts: list[str] = []
            for _r in drop:
                for _nm in str(_r.get(NODE_ATTACH_COL) or "").split(ATTACH_SEP):
                    _nm = _nm.strip()
                    if _nm and _nm not in _orphan_atts:
                        _orphan_atts.append(_nm)
            for r in drop:
                nid = str(r.get("node_id", ""))
                if _dec_or_zero(r.get("paid_amount")) > 0 or str(r.get("status", "")) == "PAID":
                    blocked.append(nid)
                    continue
                removed.append(nid)
            if removed:
                dead = set(removed)
                rows = [r for r in rows if str(r.get("node_id", "")) not in dead]
            # 2026-11-12 定稿（T1）：删光就是删光，**不再自动补回**「合同款」汇总节点。
            # 新模型里"这个合同还没开票"本身就是有效状态；凭空补一条会让人以为删不掉，
            # 而且那条节点没有对应的真实开票。

        # 2026-10-27：被删节点的收款凭证统一挂到本合同**第一个**节点，文件本身不删
        if sync and _orphan_atts:
            _alive = _rows_of_contract(rows, _ref_now, hit)
            if _alive:
                _first = _alive[0]
                _cur = [x.strip() for x in str(_first.get(NODE_ATTACH_COL) or "").split(ATTACH_SEP) if x.strip()]
                for _nm in _orphan_atts:
                    if _nm not in _cur:
                        _cur.append(_nm)
                _first[NODE_ATTACH_COL] = ATTACH_SEP.join(_cur)
                if NODE_ATTACH_COL not in ext_keys:
                    ext_keys.append(NODE_ATTACH_COL)

        # sync=1 时声明「本合同的节点由本次集合决定」——
        # 若该合同的行被删空，rows 里就没有它的行，存储层无法从行推断出要删谁（2026-11-13 实测）。
        repo.write_csv(rpath, L.merge_ledger_header(L.RECEIVABLE_COLS, rpath, ext_keys), rows,
                       replace_scope={"contract_refs": [_ref_now]}
                       if (sync and _ref_now) else None)

        # 合同侧 4 个金额列同步（2026-10-22）：节点增删改后统一重算，见 _recalc_contract_money
        info = _recalc_contract_money(crow, rows, _ref_now)
        if info["changed"]:
            repo.write_csv(cpath, L.merge_ledger_header(L.CONTRACT_COLS, cpath,
                                                           _ext_col_keys("contracts", d)),
                               crow_list)
            money_synced = info["changed"]
        else:
            money_synced = []
    msg = ""
    if sync and not parsed and blocked:
        msg = (f"已收款的节点不能删除（{', '.join(disp_node_no(x) for x in blocked)}），"
               f"其余已清空。要退回到默认汇总节点，需先处理这些已收款节点。")
    return {"ok": True, "pool": pool, "contract_id": hit,
            "nodes": created, "count": len(created),
            "updated": updated, "removed": removed,
            # 字段保留只为兼容前端旧判断，恒 False（2026-11-13 起不再自动补回汇总节点）
            "summary_restored": False,
            # 合计与合同额的差额（2026-10-30）：不一致不再拦，改成带回去让前端提示
            "mismatch": _mismatch,
            "blocked": blocked, "sync": sync, "message": msg,
            "money_synced": money_synced}


def _recalc_contract_money(crow: dict, nodes: list[dict], ref=0) -> dict:
    """节点状态变化后，**统一重算**合同那 4 个金额列（2026-10-22 用户口径）。

    用户原话：「节点状态变化后已回款/未回款/回款率/回款率实际，这四列数据对应的项目是要变化的」。

    ⚠️ 旧实现是**增量减法**（`旧未收 - 本次delta`，且负值按 0 截断），有两个硬伤：
      · 已收金额会被"节点合计"覆盖，而源表「已回款金额」口径可能与节点合计不同 →
        越确认越偏离（曾出现已回款 58,098,405.53 / 回款率 245.37% 这种不可能的数）；
      · `unpaid_by_*` 一旦被截到 0 就再也回不去，后续重算全是错的。
    现在改成**以节点为唯一依据的幂等重算**，反复确认/改金额结果都一样：

      · `paid_amount`    = 该合同**非质保**节点 `paid_amount` 之和；
      · `unpaid_by_contract` / `unpaid_by_invest` = 对应基数 − paid_amount，**不小于 0**；
        基数为空或 0 时留空（不编造）；原值为空表示源表没这列 → 保持空。
      · `collect_rate` / `collect_rate_actual` = paid_amount / 基数（保留 6 位小数）。
        基数取值（2026-11-09 口径，与 `contract_brief` 一致）：
        `collect_rate` 用 `amount`（实际合同额），缺失才回落 `amount_cy` / `amount_all`；
        `collect_rate_actual` 只用 `amount`，没有就不算（叫「实际」就不拿晨越金额兜底）。
      · **质保金节点不参与以上任何计算**（用户口径「质保金缴纳不影响金额」）。
    返回改动了哪些列，供调用方回报。"""
    mine = _rows_of_contract(nodes, ref, crow.get("contract_id", ""))
    paid_total = sum((_dec_or_zero(r.get("paid_amount")) for r in mine
                      if not _is_retention(r.get("desc", ""))), Decimal("0"))
    changed: list[str] = []

    def putv(col, val):
        old = str(crow.get(col, "") or "").strip()
        # 2026-11-21：原值是文字（「待定」「按实际结算」）→ **不覆盖**。
        # 用户口径是「有文字就不联动」：系统悄悄把人家写的话换成数字，等于把备注吃了，
        # 而且用户再也看不出这格曾经是"还没定"。要联动请自己把值改回数字。
        if old:
            try:
                Decimal(old.replace(",", ""))
            except (ValueError, ArithmeticError):
                return
        new = "" if val is None else str(val)
        if old != new:
            crow[col] = new
            changed.append(col)

    putv("paid_amount", f"{paid_total:.2f}")

    # 未收款两列：基数 − 已收（原值为空 → 源表没这列，保持空；不凭空补数）
    for col, base_cols in (("unpaid_by_invest", ("amount",)),
                           ("unpaid_by_contract", ("amount_cy", "amount_all", "amount"))):
        # 2026-11-16：去掉「原值为空就不动」——那本是防"源表没这列时凭空补数"，
        # 但实际导致导入后这两列永远为空（源表未映射），库里查不到未收款。
        # 现在只要基数算得出就写回；基数无值时才留空（不编造）。
        base = Decimal("0")
        for bc in base_cols:
            base = _dec_or_zero(crow.get(bc))
            if base > 0:
                break
        if base <= 0:
            continue                       # 基数为 0/空 → 算不出，保留原值（不编造）
        left = base - paid_total
        if left < 0:
            left = Decimal("0")
        putv(col, f"{left:.2f}")

    # 回款率：分母取值口径同上；原值为空 → 保持空
    # 2026-11-09：回款率分母改为实际合同额优先（与 contract_brief 的 collect_rate 一致）
    for col, base_cols in (("collect_rate", ("amount", "amount_cy", "amount_all")),
                           ("collect_rate_actual", ("amount",))):
        # 同上：能算就写回，不再因"原值为空"跳过
        base = Decimal("0")
        for bc in base_cols:
            base = _dec_or_zero(crow.get(bc))
            if base > 0:
                break
        if base <= 0:
            continue
        putv(col, f"{(paid_total / base):.6f}")
    return {"paid_total": paid_total, "changed": changed}


# 2026-10-19 用户口径：动作日志「备注」二级菜单内提供「上传PDF文件」；文件存到
# **项目附件目录（按合同）**——`附件/<合同编号>/<原文件名>`，文件名记回该条动作
# （`actions.csv` 的 `attachment` 列）。仅本机落盘，不上传任何外部服务。
#
# 2026-10-19 第三十五轮用户口径：「允许上传多个pdf，已上传的也能再上传」→
# `attachment` 列由**单个文件名**升级为 **`;` 分隔的文件名列表**：
#   · 旧数据（一个文件名）解析出来就是单元素列表，天然兼容，无需迁移；
#   · 同名文件再传 = 覆盖该文件内容，列表里不重复占位；
#   · 不同名文件再传 = 追加到列表尾部（一个动作用于挂多份 PDF）。
ATTACH_SEP = ";"




def api_add_pool_receivable(data: dict) -> dict:
    """重名池新增应收节点：与主档同字段；合同必须存在于池内（键空间不跨池）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    # 2026-10-20：只强制 contract_id，金额留空 → 0（与主档同口径）。
    required = ["contract_id"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if data["contract_id"] not in {c.contract_id for c in _load_pool().contracts}:
        return {"ok": False, "error": "合同编号不存在（重名池）"}
    try:
        due = date.fromisoformat(str(data["due_date"])) if str(data.get("due_date", "")).strip() else None
        amt = Decimal(_num_norm(str(data["amount"]))) if str(data.get("amount", "")).strip() else Decimal("0")
    except Exception:
        # 2026-12-01 QA：原来这里直接把异常拼进提示，用户填「abc」会看到
        # 「格式错误: [<class 'decimal.ConversionSyntax'>]」—— 改成说人话。
        return {"ok": False, "error": "金额或日期格式不正确（金额只能填数字，日期用日期选择器）"}
    import csv as _csv
    path = POOL_DIR / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", POOL_DIR)
    _ensure_pool_files()
    # 同润达池：主键解析放在锁外（锁内调 _load_all 会二次取锁，自己等自己）
    _cid_now = str(data["contract_id"])
    _ref_guess = next((getattr(c, "id", None) for c in _load_all()[1].contracts
                       if c.contract_id == _cid_now), None)
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        typed = str(data.get("node_id", "") or "").strip()
        nid = typed or _next_node_id(_cid_now, rows, _ref_guess)
        dup_nid = _alias_hit(nid, (r.get("node_id", "") for r in rows))
        if dup_nid is not None:
            same = "" if dup_nid == nid else f"（池内键 {dup_nid}）"
            return {"ok": False, "error": f"节点编号已存在: {nid}{same}"}
        # 2026-11-25 同一口径：预付款 / 结算 一个合同各只能有一个
        _kind = _node_single_kind(data.get("desc"))
        if _kind:
            _ref_now = _ref_guess or _contract_ref_of(_cid_now)
            _dup = _node_kind_conflict(rows, _ref_now, _kind)
            if _dup is not None:
                return _node_kind_dup_error(_kind, _dup)
        # 2026-11-12 口径「保存节点不再自动记为已收」：新节点一律 paid=0，
        # 收款只能由 node_payment 明细产出。**忽略**入参 paid_amount ——
        # 旧前端会传 amount（表格上没有「已收」输入框），等于把每个新节点记成已收，
        # 而明细表里一条记录都没有（2026-11-13 清理时发现，润达池/晨越池两处都有）。
        paid = Decimal("0")
        status = L.derive_node_status(due, amt, paid)
        new_row = {"node_id": nid, "contract_id": data["contract_id"],
                   "desc": str(data.get("desc", "")), "amount": f"{amt:.2f}",
                   "due_date": due.isoformat() if due else "",
                   "invoice_no": str(data.get("invoice_no", "") or ""),
                   "request_date": "", "status": status, "paid_amount": f"{paid:.2f}"}
        for k in ext_keys:                     # 动态列：未填即空
            new_row[k] = str(data.get(k, "") or "")
        rows.append(new_row)
        repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys), rows)
    return {"ok": True, "node_id": nid, "auto_id": not typed}
