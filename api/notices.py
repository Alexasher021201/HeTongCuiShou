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
from api_base import (_contract_row_for_write, _current_company_id, _ensure_contract_visible, _norm_pool, _pool_dir, _visible_cids)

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


# ---------------------------------------------------------------- 通知发送 / 反馈（2026-12-03 第十一批）
def _reviewers(company_id: str = "") -> list[dict]:
    """当前能审核的人：**本企业**的经营部/领导/企业管理员 + 所有超管。

    2026-11-10：原来不收企业参数，A 企业的节点改动会通知到 B 企业的经营部
    （通知正文里带合同名，等于跨企业泄露）。现在按申请归属企业过滤，
    超管跨企业所以始终全收；申请没带企业（历史数据）→ 只发超管，宁可少发不串企。
    """
    cid = str(company_id or "")
    out = []
    for u in U.load_users():
        if u.get("status") == U.ST_DISABLED:
            continue
        role = u.get("role")
        if role == U.ROLE_SUPER:
            out.append(u)
        elif role in U.SEE_ALL_ROLES and cid and str(u.get("company_id") or "") == cid:
            out.append(u)
    return out


def _project_recipients(company_id: str, zone: str, me_id: str,
                        depts: set | None = None) -> list[dict]:
    """通知收件人：按前端勾选的「接收部门」筛选。

    2026-11-13 用户口径：
      · 发送时可选：经营部(hq) / 公司领导(leader) / 企业管理员(ent_admin) / 超管(super)；
      · **超管只有企管和公司领导能发** —— 服务端二次校验，不信任前端；
      · 只发**本公司**的对应部门（超管跨企业，不受此限）；
      · 片区经理不在勾选项里，仍按项目所属片区自动带上（他是项目相关人）。
    """
    depts = set(depts or ())
    _map = {"hq": U.ROLE_HQ, "leader": U.ROLE_LEADER,
            "ent_admin": U.ROLE_ADMIN_ENT, "super": U.ROLE_SUPER}
    want = {_map[d] for d in depts if d in _map}
    out: list[dict] = []
    for u in U.load_users():
        if u.get("status") == U.ST_DISABLED:
            continue
        uid = str(u.get("user_id") or "")
        if uid == me_id:
            continue
        role = u.get("role")
        ucid = str(u.get("company_id") or "")
        if role == U.ROLE_SUPER:
            # 超管跨企业，不判 company_id；但必须 depts 里勾了 super 才发
            if U.ROLE_SUPER in want:
                out.append(u)
            continue
        if company_id and ucid and ucid != company_id:
            continue
        if role in want:
            out.append(u)
        elif zone and role == U.ROLE_ZONE and zone in [str(z) for z in (u.get("zones") or [])]:
            out.append(u)
    # 去重
    seen, res = set(), []
    for u in out:
        uid = str(u.get("user_id") or "")
        if uid and uid not in seen:
            seen.add(uid)
            res.append(u)
    return res


def api_notice_send(data: dict) -> dict:
    """POST /api/notice_send {contract_id, text} —— 顶栏「发通知」。

    用户口径（2026-11-10）：选项目 + 填内容 → 发送；发送人和发送时间自动带上。
    · 项目必须是**自己看得到的**（否则拒绝，不给"存在但无权"的暗示）
    · 只写通知，不改任何业务数据；只读身份也能用
    """
    me = auth.get_request_user() or {}
    if not me:
        return {"ok": False, "error": "未登录"}
    cid = str(data.get("contract_id", "") or "").strip()
    text = str(data.get("text", "") or "").strip()
    if not text:
        return {"ok": False, "error": "请填写通知内容"}
    if len(text) > 2000:
        return {"ok": False, "error": "内容最多 2000 字"}
    if not cid:
        return {"ok": False, "error": "请选择项目"}
    vis = _visible_cids()
    if vis is not None and cid not in vis:
        return {"ok": False, "error": "项目不存在或不在你的范围内"}
    row = _contract_row_for_write(cid, _pool_dir("ledger")) or {}
    if not row:
        row = _contract_row_for_write(cid, L.MAIN_POOL_DIR) or {}
    name = str(row.get("name") or cid)
    zone = str(row.get("zone") or "")
    company_id = str(me.get("company_id") or "") or str(row.get("company_id") or "") or _current_company_id()
    sender = str(me.get("name") or me.get("owner_key") or "")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")     # 仍要用于返回给前端的 time 字段，勿删
    title = f"项目通知：{name[:30]}"
    # 2026-11-13 用户口径：正文里不要再带一遍时间 ——
    # 通知列表本身已经显示「发送时间」，正文再写一次会重复两行。
    # 只留发送人姓名 + 内容。
    body = f"{sender}：" + chr(10) + text
    # 2026-11-13 用户口径：接收部门由前端勾选（经营部/公司领导/企业管理员/超管）。
    # 服务端**再校验一次角色** —— 经营部就算伪造 depts:["super"] 也发不到超管。
    _depts = data.get("depts")
    if _depts is None:
        _depts = ["hq", "leader", "ent_admin"]          # 兼容旧版前端
    if isinstance(_depts, str):
        _depts = [_depts]
    _depts = {str(x).strip() for x in (_depts or []) if str(x).strip()}
    if "super" in _depts and str(me.get("role") or "") not in (U.ROLE_ADMIN_ENT, U.ROLE_LEADER):
        _depts.discard("super")
    if not _depts:
        return {"ok": False, "error": "请至少选择一个接收部门"}
    n = 0
    for u in _project_recipients(company_id, zone, str(me.get("user_id") or ""), _depts):
        try:
            N.add(str(u.get("user_id") or ""), title, body, kind="feedback", link="contract:" + cid)
            n += 1
        except Exception:
            pass
    return {"ok": True, "notified": n, "contract_name": name, "sender": sender, "time": ts,
            "message": f"已发送给 {n} 位相关同事"}


def api_feedback(data: dict) -> dict:
    """POST /api/feedback —— 只读身份（片区经理/项目负责人）反馈问题给有权限的人。

    用户口径（2026-11-10）：「直接写反馈发送到对应的权限账号」——
    不做审批写回、不改任何业务数据，只把小喇叭消息发给本企业经营部/领导/企管 + 超管。
    这样片区发现问题有系统内入口，但**依然碰不到数据**。
    """
    me = auth.get_request_user() or {}
    if not me:
        return {"ok": False, "error": "未登录"}
    cid = str(data.get("contract_id", "") or "").strip()
    text = str(data.get("text", "") or "").strip()
    if not text:
        return {"ok": False, "error": "请把要反馈的问题写清楚"}
    if len(text) > 1000:
        return {"ok": False, "error": "反馈内容最多 1000 字"}
    if cid:
        deny = _ensure_contract_visible(cid)      # 只能对本片区（自己看得到的）合同反馈
        if deny:
            return deny
        _row = _contract_row_for_write(cid, _pool_dir(_norm_pool(data.get("pool")))) or {}
        name = str(_row.get("name") or cid)[:30]
    else:
        name = ""
    sender = str(me.get("name") or me.get("owner_key") or "")
    title = f"节点反馈：{name}" if name else "节点反馈"
    body = f"{sender}：{text}"
    n = 0
    for u in _reviewers(str(me.get("company_id") or _current_company_id())):
        if str(u.get("user_id") or "") == str(me.get("user_id") or ""):
            continue                              # 不给自己发
        try:
            N.add(str(u.get("user_id") or ""), title, body, kind="feedback",
                  link=("contract:" + cid) if cid else "")
            n += 1
        except Exception:
            pass
    return {"ok": True, "notified": n,
            "message": f"已发送给 {n} 位有权限的同事，他们会在铃铛里看到"}
