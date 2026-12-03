# -*- coding: utf-8 -*-
"""合同查询（轻）（2026-12-03 从 server.py 第 1 步拆出）

合同下拉选项与搜索。合同的增删改仍在 `server.py`，第 2 步再一起搬进这个文件。

搬迁原则：原语句逐字搬，未改口径。调用点仍叫原来的函数名（server.py 里 import 回来），
所以行为和拆分前完全一致。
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

import attach_store
import auth
import company_requests as CQ
import notices as N
import ledger as L
import repo
import repo_db
import users as U
from compute import disp_contract_no, disp_node_no

from api_base import (_visible_cids)
def _contract_choices(q: str) -> list[dict]:
    """按关键字搜「我可见的」合同（项目），最多 20 条。

    铁律：**只能搜到自己有权限的项目** —— 走 `_visible_cids()`（与台账同一套片区/企业判据），
    不是自己片区的、别家企业的，一条都出不来。这是 2026-11-10 用户特别要求核实的点。
    """
    kw = str(q or "").strip().lower()
    vis = _visible_cids()          # None=全可见（超管/管理侧）；否则是可见主键集合
    out: list[dict] = []
    for d in (L.LEDGER_DIR, L.MAIN_POOL_DIR):
        try:
            led = L.load_ledger(d)
        except Exception:
            continue
        for c in led.contracts:
            cid = str(getattr(c, "contract_id", "") or "")
            if vis is not None and cid not in vis:
                continue
            name = str(getattr(c, "name", "") or "")
            label = cid
            hay = (cid + " " + name).lower()
            if kw and kw not in hay:
                continue
            out.append({"contract_id": cid, "name": name, "label": label,
                        "zone": str(getattr(c, "zone", "") or "")})
            if len(out) >= 20:
                return out
    return out


def api_contract_search(q: dict | None = None) -> dict:
    """GET /api/contract_search?q= —— 发通知时的「我的项目」搜索。"""
    kw = str((q or {}).get("q") or "").strip()
    rows = _contract_choices(kw)
    return {"ok": True, "items": rows, "count": len(rows)}


def api_contract_nos() -> dict:
    """GET /api/contract_nos —— 内部键 → 源表原编号的映射（界面显示用）。

    2026-11-12：导入时重复编号会在内部键加 -2 后缀，但用户口径「表什么样导入就什么样」，
    界面必须显示原编号。前端加载合同后拉一次这个映射即可。
    """
    try:
        import repo_db
        rows = repo_db.db.rows("SELECT contract_id, contract_no FROM contract")
        # 2026-11-20：原来**不做权限过滤** —— 片区/项目负责人请求时，整份映射里含别片区、
        # 别企业的合同编号，被 leak_guard 在出口拦成 500，台账「档案编号」列拿不到映射。
        # 这里本来就是「按编号比对」的场景，用 _visible_cids()（与出口判据同源，不会互相打架）。
        _vis = _visible_cids()
        if _vis is not None:
            rows = [r for r in rows if str(r.get("contract_id") or "") in _vis]
        return {"ok": True,
                # 2026-11-27：没有源表原编号（手动登记）时，map 值原来直接回内部键
                # 内部键 `CY-0001` → 界面一律显示成 CY-0001，用户报「应该是 001 而不是 cy001」。
                # 这里改成回**显示编号**；有源表原编号的一律原样（源表什么样就什么样）。
                "map": {str(r["contract_id"]): (r.get("contract_no") or disp_contract_no(r["contract_id"]))
                        for r in rows}}
    except Exception as e:
        return {"ok": False, "error": str(e), "map": {}}
