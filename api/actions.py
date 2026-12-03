# -*- coding: utf-8 -*-
"""催收动作留痕（2026-12-03 第 2 步·第九批）

    api_append_action   记一条动作（电话/上门/函件…），可选带 PDF
    api_action_delete   删动作（同时删附件列）
    _api_actions        动作流水列表（按身份裁剪）

只碰 `actions` 表与对应的附件，不参与逾期判定、不改合同金额。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import access_log as ACL
import attach_store
import auth
import ledger as L
import repo
import repo_db
import users as U
from api.attachments import (_attach_names, _attach_unlink, _load_pool_ledger)
from api.dashboard import (_sub_visible)
from api_base import (_alias_hit, _current_company_id, _guard_contract_write, _ledger_denied,
                      _load_pool_ledger, _norm_pool, _pool_dir, _pools_for, _visible_cids,
                      _visible_refs)

from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

def api_append_action(data: dict) -> dict:
    """Web 入口的硬校验：合同必须存在；节点非空时必须属于该合同（空节点＝按合同整体登记）。

    校验顺序：合同非空 → 合同存在 → 节点归属 → 日期解析（日期后置，避免报错误导）。
    命令行入口 core/append_action.py 保持宽松（Agent 台账写入口，不受此处约束）。

    2026-10-22：加 `pool`（`main`/`ledger`，缺省 ledger）—— 「动作留痕」卡的合同下拉与
    落盘目标都跟着所选池走：校验用**该池**的合同/节点，写盘进**该池**的 `actions.csv`。
    """
    from append_action import append_action, DuplicateActionError
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if pool == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    atype = str(data.get("action_type", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同不能为空：请先在「合同」下拉里选择一个合同。"}
    if not atype:
        return {"ok": False, "error": "动作类型不能为空。"}
    # 2026-10-26 验收发现：这里用 `_pool_dir(pool)`，合同在库里就报「合同不存在: 1」。
    # 改为按合同反查所在目录（选了库用库，没选库就在池根+各库中找）。
    _act_dir = _pool_dir(pool)
    deny = _guard_contract_write(cid, _act_dir, "登记动作")
    if deny:
        return deny
    try:
        led = L.load_ledger(_act_dir)
        try:
            _contract = led.contract(cid)
        except L.LedgerError:
            return {"ok": False, "error": f"合同不存在：{cid}（请先在「台账与数据」登记该合同）。"}
        available = [n.node_id for n in led.nodes_of(cid)]
        if nid:
            # 认「显示编号」写法：屏幕上写 39-01，用户就该能填 39-01（反查回台账键再入参）
            real = _alias_hit(nid, available)
            if real is None:
                tip = "、".join(disp_node_no(n) for n in available) if available else "（该合同暂无应收节点）"
                return {"ok": False,
                        "error": f"节点「{disp_node_no(nid)}」不属于合同「{disp_contract_no(cid)}」。"
                                 f"该合同可用节点：{tip}。"
                                 f"若无需关联到具体节点，请把节点留空（留空＝按合同整体登记）。"}
            nid = real            # ⚠️ 落库必须用台账键，否则外键指向一个不存在的节点
        done = date.fromisoformat(str(data["done_date"])) if str(data.get("done_date", "")).strip() else None
        plan = date.fromisoformat(str(data["plan_date"])) if str(data.get("plan_date", "")).strip() else date.today()
        rec = L.ActionRecord(action_id="", contract_id=cid, node_id=nid,
                             action_type=atype, plan_date=plan,
                             done_date=done, executor=str(data.get("executor", "HUMAN")),
                             statute_interrupt=bool(data.get("interrupt")),
                             confirmed_by=data.get("confirmed_by") or None,
                             note=str(data.get("note", "")),
                             # 2026-11-20：带上内部主键 —— 存储层按编号找合同时，
                             # 同编号（两池各一份 / 跨企业撞号）会静默挂到另一份合同上。
                             contract_ref=int(getattr(_contract, "id", 0) or 0))
        # 2026-10-26：写进**合同所在目录**（池根写、库里读会导致动作日志看不见）
        aid = append_action(rec, _act_dir)
        return {"ok": True, "action_id": aid, "pool": pool}
    except DuplicateActionError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def api_action_delete(data: dict) -> dict:
    """删除**整条动作日志**（台账行 + 它挂的全部 PDF）。

    2026-10-19 第三十五轮用户口径：「点击以后会删除对应的日志数据和内容」。
    实现：先按 `action_id` 找到该行 → 删掉 `附件/<档案键>/` 下的全部附件文件 →
    再从 `actions.csv` 删掉这一行（持写锁 + 原子落盘）。
    ⚠️ 只删这一条，绝不动同合同的其它动作行。"""
    aid = str(data.get("action_id", "") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    pdir = _pool_dir(pool)
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        # 2026-11-20 修：库模式下池根恒 0 行，原来这里直接「动作不存在」——
        # 删除功能其实一直是坏的（下面按池根读 actions 也是 0 行，两道都错）。
        # 与登记动作同一个解法：整个池的视图要逐个库找，找到再按合同反查目录。
        for _ld in L.lib_dirs(pdir):
            if _ld == pdir:
                continue
            _l = L.load_ledger(_ld, unscoped=True)
            _h = next((a for a in _l.actions if a.action_id == aid), None)
            if _h is not None:
                hit = _h
                break
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    pdir = _pool_dir(pool)

    # 2026-10-23：删动作也要判权，否则项目负责人能删掉别人合同的催收留痕
    deny = _guard_contract_write(hit.contract_id, pdir, "删除动作")
    if deny:
        return deny

    names = _attach_names(getattr(hit, "attachment", ""))
    removed_n = 0
    for n in names:
        if _attach_unlink(hit.contract_id, n):
            removed_n += 1

    path = pdir / "actions.csv"
    hit_row = False
    # 差集删除必须声明范围：不声明就只 UPSERT 不删（删最后一条时会静默无效）。
    # 用合同维度而不是库维度 —— 库维度有「本次行数 ≥ 现有行数」的护栏，删一条永远过不去。
    _ref = int(getattr(hit, "contract_ref", 0) or 0)
    if not _ref:
        # 2026-11-21：老数据 contract_ref=0 的行走不了「按 contract_refs 差集」删除
        # （repo 层 _refs_scope 会过滤掉 0，差集不执行 → 删不掉）。
        # 这类行当前库里 0 条，纯隐患。这里用 action_id + contract_id 精确删单行兜底，
        # 绝不碰同合同其它动作（铁律：写路径不能整表写回可见行）。
        try:
            import db as _db
            _db.run("DELETE FROM action WHERE action_id=%s AND contract_ref=0 AND contract_id=%s",
                    (aid, hit.contract_id))
            hit_row = True
        except Exception:
            hit_row = False
    else:
        with L.ledger_write_lock(pdir):
            rows = repo.read_table(path)
            keep = [r for r in rows if str(r.get("action_id", "")).strip() != aid]
            hit_row = len(keep) != len(rows)
            if hit_row:
                repo.write_csv(path, L.ACTION_COLS, keep,
                               replace_scope={"contract_refs": [_ref]})
    if not hit_row:
        return {"ok": False, "error": f"未找到该条动作记录：{aid}"}
    return {"ok": True, "action_id": aid, "contract_id": hit.contract_id,
            "removed_attachments": removed_n, "removed_total": len(names)}


def _api_actions(q: dict) -> dict:
    led = _load_pool_ledger(q.get("pool"))
    cid = q.get("contract", "")
    acts = [a for a in led.actions if not cid or a.contract_id == cid]
    # 2026-10-23：动作流水按身份过滤 —— 否则项目负责人能看到别人合同的催收备注与金额
    # 2026-11-20：**按合同主键裁，不按编号**。原实现 `a.contract_id in _vis` 在两池/跨企业
    # 同编号时把别人的动作流水留了下来（实测 A 企业片区经理看到 B 企业 3 条）。
    _vis = _visible_cids()
    if _vis is not None:
        # 2026-11-20：**按合同主键裁，不按编号**。原实现 `a.contract_id in _vis` 在两池/跨企业
        # 同编号时把别人的动作流水留了下来（实测 A 企业片区经理看到 B 企业 3 条）。
        acts = [a for a in acts if _sub_visible(a, _vis, _visible_refs())]
    # ⚠️ 2026-10-19 第三十轮：「时效」列要显示**表单里选的那个是/否**（statute_interrupt 原值），
    #    而不是 interrupt_effective（后者要求 done_date + confirmed_by 都不空才为真，
    #    回执凭证没填时恒为 false → 界面整列全是「—」）。两个都给，各用各的。
    # 排序（2026-10-19 第三十二轮用户口径）：**降序** —— 新登记的排最上。
    # 主键 plan_date 降序；**同一日期内按登记顺序倒序**（CSV 行序＝登记序，用行号当次级键）。
    # ⚠️ 只改行序、不动任何字段：sort 稳定，若只按 plan_date 排，同一天的多条会保持文件原序
    #    （最早登记的在最上），用户看起来就是"升序"。加上行号次级键后，最新登记的在最上。
    _rows = sorted(enumerate(acts), key=lambda t: (t[1].plan_date, t[0]), reverse=True)
    return {"actions": [{"action_id": a.action_id, "contract_id": a.contract_id,
                         "contract_name": _action_contract_name(
                             led, a.contract_id, getattr(a, "contract_ref", 0)),
                         "node_id": a.node_id, "type": a.action_type,
                         "plan_date": a.plan_date.isoformat(),
                         "done_date": a.done_date.isoformat() if a.done_date else "",
                         "executor": a.executor, "interrupt": a.statute_interrupt,
                         "interrupt_effective": a.interrupt_effective,
                         "confirmed_by": a.confirmed_by or "", "note": a.note,
                         "attachment": getattr(a, "attachment", "") or ""}
                        for _i, a in _rows]}


def _action_contract_name(led, cid: str, ref=None) -> str:
    """动作「合同」列要显示**合同名称**（未编号合同的项目名即档案键，也用它）。查不到留空。

    2026-11-20：先按 `contract_ref`（主键）取 —— 同编号两份合同时按编号取会显示
    *另一份*的名字（`led.contract()` 同编号后者覆盖前者，实测动作流水显示的是同编号兄弟合同）。
    """
    try:
        if ref:
            _c = led.contract_by_id(ref)
            if _c is not None:
                return _c.name or ""
    except Exception:
        pass
    try:
        return led.contract(cid).name or ""
    except Exception:
        return ""
