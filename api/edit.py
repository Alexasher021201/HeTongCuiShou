# -*- coding: utf-8 -*-
"""台账编辑（2026-12-03 第 2 步·第五批）

    api_edit_row / api_rm_edit_row        台账「改一行」（润达 / 晨越各一套）
    api_edit_field_set / api_rm_edit_field_set  记下「哪些字段可编辑」
    _apply_edit_row / _norm_edit_value    写库唯一入口 + 值归一化
    _apply_paid_edit                      改「已回款」走期初明细（禁 paid_override）

⚠️ 改金额 → 后端重算 4 列；改已收 → 走 `_plan_paid_edit` / `_apply_paid_edit`；
4 个派生列只读。这些口径一个字都没改，只是换了文件。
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
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.contracts import (_AMOUNT_NEW_COLS, _DATE_FIELDS, _INT_NEW_COLS, _cell_show,
                           contract_brief)
from api.imports import (EDITABLE_COLS, EDIT_COL_CN, EDIT_PRESET_VALUES, _DERIVED_MONEY_COLS,
                         _RATE_COLS, _edit_all_fields_for_contract, _edit_code, _edit_display,
                         _load_header_map, _rate_norm)
from api.nodes import (_load_pool, _node_rows_for, _recompute_node_paid, _rows_of_contract,
                       _sync_contract_money)
from api_base import (ROOT, _alias_hit, _contract_ref_of, _date_norm, _ensure_contract_visible,
                      _ensure_pool_files, _ext_col_keys, _guard_contract_write, _ledger_denied,
                      _load_all, _load_pool, _norm_pool, _num_norm, _pool_dir, _read_csv_dicts)





# 用户原话：「台账修改是直接修改原数据的，不是搞节点」「重新算除了改动的其他都是正常的」。
#
# 导入时的真实链路：源表「已回款金额」→ 一条**期初回款明细**（`_record_opening_payments`，
# created_by='import'）→ 节点已收（`_recompute_node_paid` 按明细求和）→ 合同四列
# （`_sync_contract_money_bulk` 按节点求和）。所以「改源数据」的正确做法是**改那条期初明细**
# —— 等于把这一份的回款数重新导一遍；而不是追加一笔"调整流水"（那看起来像业务上又收了钱），
# 更不是只改 `contract.paid_amount`（那只是缓存列，界面/AI 一律按节点现算，改了没人认）。
# ⚠️ 只动三样：这一份合同的期初明细、这个节点的已收/状态、这一份合同的四列。
#    其余节点（预付款/进度款/质保金…）、其余合同、其余明细一律不碰。
_OPENING_PAY_BY = "import"
_OPENING_PAY_NOTE = "期初：导入时源表回款汇总（无逐笔日期）"
_OPENING_COND = "(created_by=%s OR note LIKE '期初%%')"


def _opening_node_of(cid: str, pool: str, ref=0):
    """找承载源表期初回款的那个节点 = 导入自动生成的「合同款」汇总节点。

    没有导入节点（这份合同只有手工节点）→ None：那种合同的已收就是各笔真实收款，
    不存在"源表那一份"，不该在台账修改里改。
    """
    try:
        rows, _ = _node_rows_for(cid, pool)
    except Exception:
        return None
    rows = _rows_of_contract(rows, ref, cid)
    imp = [r for r in rows if str(r.get("source") or "") != "manual"]
    if not imp:
        return None
    for r in imp:
        if str(r.get("desc") or "").strip() == SUMMARY_NODE_DESC:
            return r
    # 没有「合同款」汇总节点：只有唯一一条导入节点时，它就是这份合同的期初载体；
    # 多于一条（说明导入时被拆成了明细）→ 不敢猜，交给调用方报错，别把钱写到某个明细节点上。
    return imp[0] if len(imp) == 1 else None


def _plan_paid_edit(cid: str, pool: str, ref, target):
    """预检：把「已回款金额」改成 `target` 落不落得下去。返回 (方案, 错误)。

    期初应改成 = 目标已收 − 期间真实收款合计。算成负数说明用户填的数比真实流水还少，
    改期初救不了（只能去冲正那些收款）—— 直接拒绝并说清楚，不硬写。
    """
    try:
        tgt = Decimal(_num_norm(str(target)))
    except Exception:
        return None, f"回款金额格式不对：{target}"
    node = _opening_node_of(cid, pool, ref)
    if node is None:
        return None, ("这份合同没有唯一的导入期初节点（找不到「合同款」汇总节点），"
                      "已收请用节点里的收款维护")
    creg = _contract_ref_of(cid, ref)
    if creg is None:
        return None, f"找不到合同：{cid}"
    nid = str(node.get("node_id") or "")
    try:
        import repo_db as _rb
        rows = _rb.db.rows(
            "SELECT COALESCE(SUM(amount),0) AS s FROM node_payment "
            "WHERE contract_ref=%s AND node_id=%s AND NOT " + _OPENING_COND,
            (creg, nid, _OPENING_PAY_BY))
        real = Decimal(str(((rows[0] or {}).get("s") if rows else 0) or 0))
    except Exception as e:
        return None, f"读回款明细失败：{e}"
    opening_new = tgt - real
    if opening_new < 0:
        return None, (f"该节点已有真实收款 {real:.2f}，你填的 {tgt:.2f} 比它还少；"
                      f"要减少已收请到节点里冲正对应收款，台账修改只能改期初那一笔")
    return {"cid": cid, "pool": pool, "creg": creg, "nid": nid, "target": tgt,
            "real": real, "opening_new": opening_new}, None


def _apply_paid_edit(plan: dict) -> dict:
    """按 `_plan_paid_edit` 的方案落库：重写期初明细 → 重算该节点已收 → 重算合同四列。"""
    creg = int(plan["creg"])
    nid = str(plan["nid"])
    opening_new = Decimal(str(plan["opening_new"]))
    new_paid = "0.00"
    try:
        import repo_db as _rb
        with _rb.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("SELECT id FROM node_payment WHERE contract_ref=%s AND node_id=%s "
                            "AND " + _OPENING_COND + " ORDER BY id",
                            (creg, nid, _OPENING_PAY_BY))
                _rows = cur.fetchall() or []
                ids = [int((r["id"] if isinstance(r, dict) else r[0])) for r in _rows]
                if opening_new <= 0:
                    # 期初归零 → 不留下一条 0.00 的假流水
                    if ids:
                        cur.execute("DELETE FROM node_payment WHERE id IN ("
                                    + ",".join(["%s"] * len(ids)) + ")", tuple(ids))
                elif ids:
                    cur.execute("UPDATE node_payment SET amount=%s WHERE id=%s",
                                (f"{opening_new:.2f}", ids[0]))
                    rest = ids[1:]
                    if rest:      # 历史上若有多条期初，合并进第一条，避免合计虚高
                        cur.execute("DELETE FROM node_payment WHERE id IN ("
                                    + ",".join(["%s"] * len(rest)) + ")", tuple(rest))
                else:
                    cur.execute("INSERT INTO node_payment (contract_ref, node_id, amount, "
                                "paid_date, note, created_by) VALUES (%s,%s,%s,%s,%s,%s)",
                                (creg, nid, f"{opening_new:.2f}", None,
                                 _OPENING_PAY_NOTE, _OPENING_PAY_BY))
                new_paid, _st = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"写期初回款失败：{e}"}
    # 节点已收变了 → 该合同四列按节点重算（只这一份合同）
    try:
        _sync_contract_money(str(plan["cid"]), str(plan["pool"]), nid, new_paid, creg)
    except Exception as e:
        ACL.exc("_apply_paid_edit", e)
    return {"ok": True, "node_id": nid, "paid": new_paid,
            "opening": f"{opening_new:.2f}", "real": f"{Decimal(str(plan['real'])):.2f}"}


# 导入时每份合同自动生成的汇总节点名。若该合同又被手动拆成明细节点，这条汇总节点
# 就是重复口径（见 contract_brief 的未付合计与前端 visibleNodes）。
SUMMARY_NODE_DESC = L.SUMMARY_NODE_DESC


def _ext_keys_set(table: str, ledger_dir: Path | None = None) -> set[str]:
    """某张表已注册的动态列 key 集合（供「写回白名单」判定）。"""
    return set(_ext_col_keys(table, ledger_dir))


# 主键与「程序自己维护的列」不开放修改：contract_id 是主键；
# source 是导入/手动的来源标记（改了会污染「手」标与统计口径）。
_EDIT_READONLY_COLS = ("contract_id", "source")


def _edit_resolve(cid: str, path: Path, pool: bool = False) -> str | None:
    """输入编号 → 台账里的**真实主键**（别名归一）。

    `39` / `001` / 旧键 `CY-0039` 都归一到同一条合同（自动编号现在就是纯数字 039）。
    解析不出 → `None`。露栏与回显**共用**这一条解析，保证两处看到的是同一行。
    """
    try:
        db = _read_csv_dicts(path)
    except Exception:
        return None
    hit_func = _alias_hit      # 两池编号体系统一，别名反推共用一套
    return hit_func(cid, (r.get("contract_id", "") for r in db))


def _edit_fields_for_contract(cid: str, path: Path, pool: bool = False) -> tuple[list[str], dict]:
    """这个合同能改哪些栏 —— **导入多少表头就露多少表头**（用户 2026-10-16 逐字口径）。

    露栏 = `EDITABLE_COLS` ∩ 导入表头快照（`台账/_header_map.json` 的键）。
    全局一条规则，**不按行来源区分**（主档 + 手动登记行 + 重名池同一口径）。

    兜底：快照缺失（从没导入过）或交集为空 → 退化为全量 `EDITABLE_COLS`
    （宁可多露不可少露，绝不因附属文件缺失把人锁死）。
    `name` 是「自动填入」的触发栏，无论快照如何都必须在。

    `pool=True` → 键按重名池规则匹配（`re1` / `re-1` / `RE1`）。
    """
    try:
        db = _read_csv_dicts(path)
    except Exception:
        return list(EDITABLE_COLS), {}
    hmap = _load_header_map(Path(path).parent)   # 快照按本池读
    # 用户口径：「无需兜底……我要的是纯净式映射栏」。
    # 纯映射：映射到过的标准列才露，没导入就是空；不退化全量、不强制塞 name。
    fields = [c for c in EDITABLE_COLS if c in hmap]
    hit_func = _alias_hit      # 两池编号体系统一，别名反推共用一套
    hit = hit_func(cid, (r.get("contract_id", "") for r in db))
    row = next((r for r in db if str(r.get("contract_id", "")) == hit), None) if hit else None
    if row is None:
        return fields, {}
    return fields, {k: _edit_display(k, row.get(k, "")) for k in fields}


def _edit_resolve_soft(cid: str, path: Path, pool: bool = False) -> str:
    """解析失败 → 回原输入（让上游能原样报「合同不存在」）。"""
    return _edit_resolve(cid, path, pool) or str(cid or "").strip()


def _edit_options(ledger_dir: Path, fields: list[str]) -> dict:
    """每栏的候选值 = **主档里该栏已有的去重值**（去空白、忽略大小写、保序）。"""
    out: dict[str, list[str]] = {}
    try:
        db = _read_csv_dicts(Path(ledger_dir) / "contracts.csv")
    except Exception:
        db = []
    for f in fields:
        seen: dict[str, str] = {}
        for r in db:
            v = str(r.get(f, "") or "").strip()
            if v and v.lower() not in seen:
                seen[v.lower()] = v
        vals = list(seen.values())
        if f == "name":
            # 项目名称按用户号序排（CY 顺延），方便顺着名单找
            order = {str(r.get("contract_id", "")): i for i, r in enumerate(db)}
            vals.sort(key=lambda n: order.get(
                next((str(r.get("contract_id", "")) for r in db
                      if str(r.get("name", "")) == n), ""), 10**9))
        elif f not in ("name", "counterparty", "arbitrator", "interest_clause"):
            vals.sort()
        for p in EDIT_PRESET_VALUES.get(f, []):
            if p not in vals:
                vals.append(p)
        out[f] = vals
    return out


def _text_ok(field: str) -> bool:
    """这一列允许放文字吗（「待定」「按实际结算」…）。

    判据只有一个源：`repo_db.CONTRACT_RAW` —— 登记了原文列的列才允许，
    因为文字得有地方存、显示才有东西回落。系统算出来的列（未收款 / 回款率）
    没登记原文列，硬塞文字就真的丢了，所以仍然拒写。
    """
    import repo_db as _rdb
    return field in _rdb.TEXT_OK_COLS


def _norm_edit_value(field: str, raw: str) -> tuple[str, str | None, str | None, str | None]:
    """按栏目归一化用户选中的值 → (数值列值, 原文列值, 提示, 错误)。

    ⚠️ 日期列与 `_date_norm` 同口径，**只认最高可得精度、绝不补位**（用户铁律）。
    2026-10-17：新增 12 栏全部可填 —— 金额类补 2 位小数、整数类取整、
       比率类（回款率）原样保留字符串（0.4537 这种小数），其余按文本落盘。

    2026-11-21（用户：「一格里也能填文字，比如手改成『待定』」）：
       金额 / 日期 / 付款期限解析不出来时**不再报错拒写**，改为
           数值列值 = ""（库里 NULL，不参与合计与联动）
           原文列值 = 用户敲的那串字（进 `*_raw`，界面照原样显示、筛选能筛出来）
       并返回一句提示，让界面明确告诉用户「这几栏没进统计」。
       只对 `_text_ok()` 登记的列生效；其余列（系统算出来的）维持原来的拒写。
    """
    v = str(raw or "").strip()
    # 片区改为动态字典。占位写法（`/`、`-`、`无`…）归一成「无片区」，
    # 其余**原样接受** —— 合法值就是合同数据里出现过的值，没有固定清单可对照。
    # 界面是可填下拉（候选来自 `_zone_values()`），手输新值就等于新建一个片区。
    if field == "zone":
        z = L.normalize_zone(v)
        if len(z) > 32:
            return "", None, None, f"「所属片区」最多 32 字，收到的是「{v}」"
        return z, None, None, None
    if field == "amount" or field in _AMOUNT_NEW_COLS:
        if not v:
            return "", "", None, None
        try:
            return f"{Decimal(_num_norm(v) or '0'):.2f}", v, None, None
        except Exception:
            if _text_ok(field):
                return "", v, f"「{EDIT_COL_CN.get(field, field)}」记成文字「{v}」，不参与合计", None
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」无法解析为数字：{v}"
    if field in _INT_NEW_COLS:
        if not v:
            return "", "", None, None
        try:
            return str(int(Decimal(_num_norm(v) or "0"))), v, None, None
        except Exception:
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」必须为整数：{v}"
    # 比率列走 `_rate_norm`（与导入同一入口），界面填 85 / 85% / 0.85 都收敛成 0.85。
    if field in _RATE_COLS:
        if not v:
            return "", "", None, None
        _rv, _rnote = _rate_norm(v)
        if _rnote:
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」{_rnote}"
        return _rv, v, None, None
    if field in _DATE_FIELDS:
        if not v:
            return "", "", None, None
        norm = _date_norm(v)
        if not norm:
            if _text_ok(field):
                return "", v, f"「{EDIT_COL_CN.get(field, field)}」记成文字「{v}」，不参与联动", None
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」无法识别为日期：{v}"
        return norm, v, None, None
    if field == "pay_term_days":
        if not v:
            return "", "", None, None
        try:
            return str(int(Decimal(_num_norm(v) or "0"))), v, None, None
        except Exception:
            if _text_ok(field):
                return "", v, f"「约定付款期限」记成文字「{v}」，不参与计算", None
            return "", None, None, f"「约定付款期限」必须为天数（数字）：{v}"
    cn = _edit_code(v)
    return cn, None, None, None


def _apply_edit_row(data: dict, ledger_dir: Path, pool: bool = False) -> dict:
    """按合同只更新**本次传上来的栏**；没传的栏一律保留台账原值（用户口径）。

    `pool=True` → 写第二池的目录。2026-11-28 起两池编号体系统一（纯数字 001/002），
    别名反推共用 `_alias_hit` 一套，不再按池分两个命中函数。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    changes = data.get("changes") or {}
    if not isinstance(changes, dict):
        return {"ok": False, "error": "changes 必须是 {栏名: 值} 对象"}
    # 写之前先判权限（读已过滤，但写必须显式拦 —— 否则能改看不见的行）
    deny = _guard_contract_write(cid, Path(ledger_dir), "修改")
    if deny:
        return deny
    path = Path(ledger_dir) / "contracts.csv"
    # 同上 —— 库模式下没有 CSV，这个判断会让「改字段」整条功能不可用。
    hit_func = _alias_hit      # 两池编号体系统一，别名反推共用一套
    applied: dict[str, str] = {}
    # 顺手把**改动前的值**也带回去（用于操作日志的「原值 → 新值」）。
    # 这里本来就要逐字段比对 `tgt.get(k)`，旧值现成的，不额外查库、不改任何业务逻辑。
    before: dict[str, str] = {}
    notes: list[str] = []
    ext_ok = _ext_keys_set("contracts", Path(ledger_dir))
    with L.ledger_write_lock(Path(ledger_dir)):
        rows = repo.read_table(path)
        hit = hit_func(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在: {cid}"}
        tgt = next(r for r in rows if str(r.get("contract_id", "")) == hit)
        for k, raw in changes.items():
            # 动态列也纳入可写回范围（原样文本落盘，不做金额/日期归一化）
            if k in ext_ok:
                val = str(raw or "").strip()
                old = str(tgt.get(k, "") or "")
                if old == val:
                    continue
                tgt[k] = val
                applied[k] = val
                before[k] = old
                continue
            if k in _DERIVED_MONEY_COLS:
                return {"ok": False,
                        "error": (f"「{EDIT_COL_CN.get(k, k)}」是系统按合同额与节点已收自动算的，"
                                  f"不能手填；要改请改合同额，或在节点里登记收款")}
            if k not in EDITABLE_COLS:
                return {"ok": False,
                        "error": f"栏「{k}」不在可修改范围（主键与来源列不开放修改）"}
            val, rawv, note, err = _norm_edit_value(k, raw)
            if err:
                return {"ok": False, "error": err}
            # 文字格要把原文一起落盘（`amount_raw` 这类列），
            # 否则数值列留空之后，界面上就只剩一片空白 —— 用户敲的字等于白敲。
            import repo_db as _rdb
            raw_key = _rdb.CONTRACT_RAW.get(k, "")
            old = str(tgt.get(k, "") or "")
            old_raw = str(tgt.get(raw_key, "") or "") if raw_key else ""
            # 比较要连原文一起比：把「待定」改成「暂定」时数值列都是空，
            # 只比数值会当成"没改"直接跳过，用户会以为保存无效。
            if old == val and old_raw == (rawv or ""):
                continue                       # 值没变 → 不写、不记
            tgt[k] = val
            if raw_key:
                tgt[raw_key] = rawv or ""
            applied[k] = val
            before[k] = old or old_raw          # 文字格的原值在 raw 里，日志要显示它
            if note:
                notes.append(note)
        if applied:
            repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path, list(ext_ok)), rows)
    return {"ok": True, "contract_id": hit, "applied": applied, "before": before,
            # 中文栏名一并带回：操作日志要用它显示「客户名称: A → B」而不是「counterparty: …」
            "labels": {k: (EDIT_COL_CN.get(k) or k) for k in applied},
            "notes": notes}


def _edit_field_set(data: dict, ledger_dir: Path, pool: bool = False) -> dict:
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    path = Path(ledger_dir) / "contracts.csv"
    fields, values = _edit_fields_for_contract(cid, path, pool)
    # 回显**归一化后的真实主键**（输入 `39` / `39` 与 `039` 归一，旧键 `CY-0039` 也认），否则下游 extras 找不到行
    real_cid = _edit_resolve_soft(cid, path, pool)
    # 2026-12-04 用户口径：手动登记的合同改「回款金额」会直接被拒（没有导入的「合同款」
    # 汇总节点，见 _plan_paid_edit）。与其让用户填完再挨一句报错，不如在这一栏就说明白：
    # 这里把"能不能在这一栏改"一起回给前端，前端据此置灰 + 给一句去哪儿改的提示。
    _pk = "main" if pool else _norm_pool(str(data.get("pool") or "") or "ledger")
    try:
        _paid_locked = _opening_node_of(str(real_cid or cid), _pk, data.get("ref")) is None
    except Exception:
        _paid_locked = False
    _paid_hint = ("这份合同没有导入的「合同款」汇总节点（手动登记，或导入时已拆成明细），"
                  "「回款金额」不能在这一栏改 —— 请点开「开票节点」，用「新增收款」逐笔记账。"
                  if _paid_locked else "")
    return {"ok": True, "contract_id": real_cid, "fields": fields,
            "paid_locked": _paid_locked, "paid_lock_hint": _paid_hint,
            "labels": {f: EDIT_COL_CN.get(f, f) for f in fields},
            "values": values,
            # 用户口径：**只有「项目名称」栏**带搜索 + ▾ 二级菜单（选项目 → 其余栏自动同步）；
            #   其余 17 栏一律纯手动输入 → 候选只给 name，省带宽也避免误用。
            "options": _edit_options(ledger_dir, ["name"]),
            # 卡片全量渲染（2026-10-17）：按导入表全量表头给出栏位规格 + 当前值。
            "all_fields": _edit_all_fields_for_contract(cid, path, pool),
            "readonly": {k: "" for k in _EDIT_READONLY_COLS}}


def _edit_extras(led, cfg, cid: str, zone_files: list[Path]) -> dict:
    """同步「合同主档表里的展示列」：甲方、已付、未付、逾期、时效、片区。

    ⚠️ 这些列**不是**可编辑栏，是只读回显 —— 让用户改完立刻看到「未付 / 逾期 / 时效」
    有没有跟着变（改进度会改逾期判定，所以必须一起回显）。
    计算口径完全复用 `contract_brief` / `ledger`，不自建一套。

    `zone_files`：片区来源（催收队列快照）候选文件，按顺序取第一个命中的
    —— 重名池传空列表（池内不进催收队列 → 片区恒 `—`）。
    """
    c = next((x for x in led.contracts if x.contract_id == cid), None)
    if c is None:
        return {"error": f"合同不存在: {cid}"}
    today = date.today()
    b = contract_brief(led, cfg, c, today)
    zone = ""
    for zf in zone_files:
        try:
            for r in _read_csv_dicts(zf):
                if str(r.get("项目名称", "") or "").strip() == str(c.name).strip():
                    # ⚠️ 催收队列快照的实际列名是「所属片区」（2026-10-17 修正；
                    #    原写死「片区」导致该列永远取空）。
                    zone = str(r.get("所属片区", r.get("片区", "")) or "").strip()
                    if zone:
                        break
        except Exception:
            pass
        if zone:
            break
    nodes = led.nodes_of(cid)
    paid = sum((n.paid_amount for n in nodes), Decimal("0"))
    return {"counterparty": c.counterparty,
            "amount": _cell_show(getattr(c, "amount_raw", ""), f"{c.amount:.2f}"),
            "paid": f"{paid:.2f}", "unpaid": b.get("unpaid", ""),
            "overdue_count": b.get("overdue_count", 0),
            "interest": b.get("interest", ""),
            "statute_remaining": b.get("statute_remaining"),
            "progress_label": b.get("progress_label", ""),
            "progress_color": b.get("progress_color", ""), "zone": zone}


def _edit_extras_main(cid: str) -> dict:
    """主档回显：片区取自催收队列快照（`催收队列.csv` 是项目级汇总的投影）。"""
    try:
        cfg, led = _load_all()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return _edit_extras(led, cfg, cid, [L.LEDGER_DIR / "催收队列.csv"])


def _edit_extras_pool(cid: str) -> dict:
    """重名池回显：池内**不进催收队列**（仅独立存档）→ 片区恒空。"""
    try:
        cfg, led = config_loader.load_config(ROOT), _load_pool()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return _edit_extras(led, cfg, cid, [])


def api_edit_field_set(data: dict) -> dict:
    """主档「台账修改」入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 库已下线，直接按池定位（旧注释说的"按合同反查所在库"不存在了）
    r = _edit_field_set(data, _pool_dir(_norm_pool(data.get("pool"))))
    if r.get("ok"):
        r["extras"] = _edit_extras_main(r["contract_id"])
    return r


def api_edit_row(data: dict) -> dict:
    """主档「台账修改」保存入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _pool_now = _norm_pool(data.get("pool"))
    _cid_in = str(data.get("contract_id") or "").strip()
    # 改「已回款金额」＝改源数据 → 先预检能不能落地（会写期初明细），
    # 落不了就直接拒，别先把 contract.paid_amount 写成脏值。
    _plan_paid = None
    _chg = data.get("changes") or {}
    if isinstance(_chg, dict) and str(_chg.get("paid_amount") or "").strip():
        _plan_paid, _perr = _plan_paid_edit(_cid_in, _pool_now, data.get("ref"),
                                            _chg.get("paid_amount"))
        if _perr:
            return {"ok": False, "error": _perr}
    r = _apply_edit_row(data, _pool_dir(_pool_now))
    if r.get("ok"):
        # 改了金额基数（实际合同额 / 晨越合同额 / 合同额）→ 立刻重算合同 4 个金额列。
        # 原来只写合同列、不重算：台账页是**现算**的所以看着对，但库里 unpaid_* / collect_rate
        # 还是旧值，驾驶舱、导出、AI 读列就跟台账对不上（用户口径「金额修改要同步成功」）。
        # ⚠️ 只动合同级派生值，**节点金额一行不动** —— 已收仍等于各节点已收之和。
        _ap = r.get("applied") or {}
        _cid_now = str(r.get("contract_id") or _cid_in or "")
        _did_paid = False
        if "paid_amount" in _ap and _plan_paid:
            _pr = _apply_paid_edit(_plan_paid)
            if not _pr.get("ok"):
                return {"ok": False, "error": _pr.get("error") or "回款金额落地失败"}
            _did_paid = True
            r["paid_sync"] = _pr
        if not _did_paid and {"amount", "amount_cy", "amount_all"} & set(_ap.keys()):
            try:
                _sync_contract_money(_cid_now, _pool_now, "", "",
                                     _contract_ref_of(_cid_now, data.get("ref")))
            except Exception:
                pass
        r["extras"] = _edit_extras_main(r["contract_id"])
    return r


def api_rm_edit_field_set(data: dict) -> dict:
    """重名池「台账修改」入口（2026-10-16 开放）。

    ✅ 用户口径：候选**只读池内自身**，不并入主档 → `_edit_options` 原样传 `POOL_DIR`。
    露栏口径与主档一致（同一份导入表头快照取交集）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    r = _edit_field_set(data, _pool_dir("main"), pool=True)
    if r.get("ok"):
        r["extras"] = _edit_extras_pool(r["contract_id"])
    return r


def api_rm_edit_row(data: dict) -> dict:
    """重名池「台账修改」保存入口。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    _cid_in = str(data.get("contract_id") or "").strip()
    _plan_paid = None
    _chg = data.get("changes") or {}
    if isinstance(_chg, dict) and str(_chg.get("paid_amount") or "").strip():
        _plan_paid, _perr = _plan_paid_edit(_cid_in, "main", data.get("ref"),
                                            _chg.get("paid_amount"))
        if _perr:
            return {"ok": False, "error": _perr}
    r = _apply_edit_row(data, _pool_dir("main"), pool=True)
    if r.get("ok"):
        # 口径同 api_edit_row（金额基数变了 → 重算 4 列；改了已回款 → 改期初明细）
        _ap = r.get("applied") or {}
        _cid_now = str(r.get("contract_id") or _cid_in or "")
        _did_paid = False
        if "paid_amount" in _ap and _plan_paid:
            _pr = _apply_paid_edit(_plan_paid)
            if not _pr.get("ok"):
                return {"ok": False, "error": _pr.get("error") or "回款金额落地失败"}
            _did_paid = True
            r["paid_sync"] = _pr
        if not _did_paid and {"amount", "amount_cy", "amount_all"} & set(_ap.keys()):
            try:
                _sync_contract_money(_cid_now, "main", "", "",
                                     _contract_ref_of(_cid_now, data.get("ref")))
            except Exception:
                pass
        r["extras"] = _edit_extras_pool(r["contract_id"])
    return r
