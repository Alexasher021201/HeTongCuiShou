# -*- coding: utf-8 -*-
"""通知（2026-12-03 从 server.py 第 1 步拆出）

铃铛卡片流的读取与「标记已读」。跳转路由只认 `notice.link`。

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

def _current_user_id() -> tuple[str, bool]:
    """(当前用户 id, 是否已登录)。2026-10-23 接登录后从请求上下文取。"""
    info = auth.get_request_user()
    if not info:
        return "", False
    return str(info.get("user_id", "")), True


def _attach_notice_targets(items: list) -> None:
    """给「项目类」通知补跳转目标：进哪个池、哪一份合同（内部 id）。

    2026-11-28 用户口径：**只有项目类通知才跳转**，而且要直接落到那份合同；
    权限/系统类通知一律不跳（没有设置权限的账号点过去只会跳空）。
    `link` 仍是唯一路由字段，这里只把 `contract:<编号>` 解析成 `pool`/`ref`，
    解析不到就留空 —— 前端退回「台账 + 搜索词」，不硬造目标。
    """
    cids: list[str] = []
    for it in items:
        link = str(it.get("link") or "").strip()
        if link.startswith("contract:"):
            c = link[9:].strip()
            if c and c not in cids:
                cids.append(c)
    if not cids:
        return
    try:
        import db as _db
        if not _db.enabled():
            return
        ph = ",".join(["%s"] * len(cids))
        rs = _db.rows(
            "SELECT id, pool_key, contract_id, contract_no, name FROM contract "
            f"WHERE contract_id IN ({ph}) OR contract_no IN ({ph}) ORDER BY id",
            list(cids) + list(cids)) or []
    except Exception:
        return
    by_key: dict = {}
    for r in rs:
        _tg = {"pool": str(r.get("pool_key") or ""), "ref": int(r.get("id") or 0),
               "cid": str(r.get("contract_id") or ""), "name": str(r.get("name") or "")}
        for k in (str(r.get("contract_id") or ""), str(r.get("contract_no") or "")):
            if k and k not in by_key:
                by_key[k] = _tg
    for it in items:
        link = str(it.get("link") or "").strip()
        if link.startswith("contract:"):
            it["target"] = by_key.get(link[9:].strip())


def api_notices(q: dict | None = None) -> dict:
    """GET /api/notices —— 顶栏小喇叭的数据源（含未读数）。"""
    q = q or {}
    uid, authed = _current_user_id()
    if authed:
        items = N.list_for(uid)
        unread = N.unread_count(uid)
    else:
        # 未接登录：按「全部通知」返回，便于先把界面调通
        items = sorted(N.load(), key=lambda r: str(r.get("created_at", "")), reverse=True)[:50]
        unread = sum(1 for r in N.load() if not r.get("read_at"))
    # 只读副本：补 target 不能污染通知存储（mark_read 会整表回写）
    items = [dict(x) for x in items]
    _attach_notice_targets(items)
    return {"ok": True, "items": items, "unread": unread,
            "scoped": authed, "kind_cn": N.KIND_CN}


def api_notices_read(data: dict) -> dict:
    uid, authed = _current_user_id()
    nid = str(data.get("notice_id", "") or "").strip()
    if authed:
        return {"ok": True, "marked": N.mark_read(uid, nid)}
    # 未登录：直接把指定条目标已读（或全部），只为把界面跑通
    rows = N.load()
    ts = N._now()
    marked = 0
    for r in rows:
        if nid and r.get("notice_id") != nid:
            continue
        if not r.get("read_at"):
            r["read_at"] = ts
            marked += 1
    if marked:
        N._save(rows)
    return {"ok": True, "marked": marked}
