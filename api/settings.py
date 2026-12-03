# -*- coding: utf-8 -*-
"""池 / 企业 / 账号（2026-12-03 从 server.py 第 1 步拆出）

池的增删、企业列表与删除申请、账号的新增删除。全部走 `_companies_for` 之类的企业口径，不直接碰台账数据。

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

from api_base import (_current_company_id, _default_company_id, _pools_for)
def _zone_values(company_id: str = "", limit: int = 2000) -> list[str]:
    """本企业合同里**实际出现过**的片区值（去重，按使用次数降序）。

    2026-11-23 用户口径：片区不再是固定 8 项 ——
      · 清空按导入生成：没有合同用到的片区就不存在；
      · 各企业一套，互不相干；
      · 设置页**只读展示**，不提供改名/合并；
      · 手动改某条合同的片区 → 设置页自动就有（因为列表就是从这里算的）。

    这就是单一事实源：片区集合 = 合同数据的投影，**不另建表、不另存一份**。
    任何"同步"动作都不需要，改一次到处生效是结构保证。
    """
    cid = str(company_id or "").strip() or _current_company_id()
    try:
        import repo_db
        if cid:
            rows = repo_db.db.rows(
                "SELECT zone, COUNT(*) AS n FROM contract "
                "WHERE company_id=%s AND zone IS NOT NULL AND zone<>'' "
                "GROUP BY zone ORDER BY n DESC, zone LIMIT %s", (cid, limit))
        else:
            # 超管 / 未登录上下文：跨企业汇总（仅用于下拉候选，不参与权限判断）
            rows = repo_db.db.rows(
                "SELECT zone, COUNT(*) AS n FROM contract "
                "WHERE zone IS NOT NULL AND zone<>'' "
                "GROUP BY zone ORDER BY n DESC, zone LIMIT %s", (limit,))
        return [str(r["zone"]) for r in rows if str(r.get("zone") or "").strip()]
    except Exception:
        return []


def api_users() -> dict:
    """GET /api/users —— 权限分配列表（**不含口令散列**）。"""
    me = auth.get_request_user()
    if not me or me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理账号", "users": [],
                "roles": [{"key": r, "label": U.ROLE_CN[r]} for r in U.ROLES],
                "zones": _zone_values(), "status_cn": {}, "companies": []}
    rows = U.load_users()
    my_cid = str(me.get("company_id") or "")
    is_super = me.get("role") == U.ROLE_SUPER
    # 2026-11-10：企业管理员只看得到本企业账号；超管看全部
    if not is_super:
        rows = [u for u in rows if str(u.get("company_id") or "") == my_cid]
    items = [U.public_view(u) for u in rows]
    items.sort(key=lambda x: (x["role"] != U.ROLE_ADMIN_ENT,
                              x["role"] != U.ROLE_HQ, x["name"]))
    return {"ok": True, "users": items,
            "roles": [{"key": r, "label": U.ROLE_CN[r]} for r in U.ROLES],
            "zones": _zone_values(),
            "company_id": my_cid,
            "is_super": is_super,
            "companies": _companies_for(me),
            "status_cn": {U.ST_ACTIVE: "正常", U.ST_PENDING: "待分配", U.ST_DISABLED: "已停用"}}


LAST_SUPER_ERR = ("系统里至少要保留一个**启用状态**的超级管理员。"
                  "这次改动会让最后一个超管失效（停用/降级/删除），已拒绝。"
                  "请先新建或启用另一个超管账号，再来改这个。")


def _active_super_count(exclude_uid: str = "") -> int:
    return sum(1 for u in U.load_users()
               if u.get("role") == U.ROLE_SUPER
               and u.get("status") != U.ST_DISABLED
               and str(u.get("user_id", "")) != str(exclude_uid))


def _guard_last_super(uid: str, new_role: str | None = None,
                      new_status: str | None = None) -> dict | None:
    """拦住「把最后一个超管弄没了」的操作（2026-10-23 用户要求）。

    两种情况会让人再也进不去系统与设置：
      ① 把这个超管降级/改成别的身份；② 停用或删除他。
    判定：**除他之外**还有没有别的启用超管；没有就拒绝。
    """
    target = next((u for u in U.load_users()
                   if str(u.get("user_id", "")) == str(uid)), None)
    if target is None or target.get("role") != U.ROLE_SUPER:
        return None                                  # 目标不是超管，不涉及
    will_still_be_super = (new_role in (None, U.ROLE_SUPER)
                           and (new_status or target.get("status")) != U.ST_DISABLED)
    if will_still_be_super:
        return None                                  # 改完还是启用的超管，放行
    if _active_super_count(exclude_uid=uid) > 0:
        return None                                  # 还有别的超管兜底
    return {"ok": False, "error": LAST_SUPER_ERR}


def _company_counts() -> dict[str, dict]:
    """每个企业下挂了多少数据（合同 / 账号 / 库）—— 决定能不能删（2026-11-10）。"""
    import repo_db
    out: dict[str, dict] = {}

    def _bump(sql: str, key: str) -> None:
        try:
            for r in repo_db.db.rows(sql):
                cid = str(r.get("company_id") or "")
                if not cid:
                    continue
                out.setdefault(cid, {"contracts": 0, "users": 0, "pools": 0})[key] = int(r.get("n") or 0)
        except Exception:
            pass

    _bump("SELECT company_id, COUNT(*) n FROM contract GROUP BY company_id", "contracts")
    _bump("SELECT company_id, COUNT(*) n FROM app_user GROUP BY company_id", "users")
    _bump("SELECT company_id, COUNT(DISTINCT pool_key) n FROM pool GROUP BY company_id", "pools")
    return out


def _companies_for(me: dict | None = None) -> list[dict]:
    """企业列表：超管看全部，其他只看本企业（2026-11-10）。"""
    me = me or auth.get_request_user() or {}
    out: list[dict] = []
    try:
        import repo_db
        counts = _company_counts()
        for r in repo_db.db.rows("SELECT id, name, status FROM company ORDER BY id"):
            cid = str(r.get("id") or "")
            c = counts.get(cid) or {"contracts": 0, "users": 0, "pools": 0}
            out.append({"id": cid, "name": str(r.get("name") or ""),
                        "status": str(r.get("status") or "active"),
                        "contracts": c["contracts"], "users": c["users"], "pools": c["pools"]})
    except Exception:
        out = []
    if me.get("role") != U.ROLE_SUPER:
        cid = str(me.get("company_id") or "")
        out = [x for x in out if x["id"] == cid]
    return out


def api_companies() -> dict:
    """GET /api/companies —— 企业列表（超管全部，其他只有本企业）。"""
    me = auth.get_request_user() or {}
    return {"ok": True, "companies": _companies_for(me),
            "my_company_id": str(me.get("company_id") or ""),
            "is_super": me.get("role") == U.ROLE_SUPER}


def api_company_save(data: dict) -> dict:
    """POST /api/company_save —— 建企业 / 改名 / 停用。**只有超管**（2026-11-10 用户口径）。

    超管建企业后，再建一个「企业管理员」账号并分配到该企业；企业管理员自己
    只能建本企业账号，不能建企业、不能跨企业。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以建企业"}
    import repo_db
    name = str(data.get("name", "") or "").strip()
    cid = str(data.get("id", "") or "").strip()
    status = str(data.get("status", "") or "active").strip() or "active"
    if not name:
        return {"ok": False, "error": "企业名称不能为空"}
    if not cid:
        import secrets as _sec
        cid = "c" + _sec.token_hex(6)
    try:
        with repo_db.db.tx() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO company (id, name, status) VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE name=VALUES(name), status=VALUES(status)",
                    (cid, name, status))
    except Exception as e:
        return {"ok": False, "error": f"保存企业失败：{e}"}
    _ensure_default_pools(cid)          # 新企业默认两池：池1 / 池2
    return {"ok": True, "company": {"id": cid, "name": name, "status": status},
            "companies": _companies_for(me)}


def _ensure_default_pools(cid: str) -> None:
    """给企业补默认两池（幂等）。新建企业、启动自检都调这一个。"""
    cid = str(cid or "").strip()
    if not cid:
        return
    import repo_db
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 新企业的池**初始名**。这是写进库的数据（建完就能在「池设置」里改），
                # 不是界面文案，所以这里允许出现具体名字。
                for key, nm, sort in (("ledger", "池1", 1), ("main", "池2", 2)):   # noqa: POOLNAME
                    cur.execute(
                        "INSERT INTO pool (pool_key, company_id, name, sort_no, status, created_at) "
                        "VALUES (%s, %s, %s, %s, 'active', %s) "
                        "ON DUPLICATE KEY UPDATE pool_key=pool_key",
                        (key, cid, nm, sort, CQ._now()))
    except Exception:
        pass


def api_pools() -> dict:
    """GET /api/pools —— 本企业的池（key + 显示名 + 顺序）。"""
    me = auth.get_request_user() or {}
    cid = str(me.get("company_id") or "") or _default_company_id()
    return {"ok": True, "pools": _pools_for(cid), "company_id": cid,
            "is_super": me.get("role") == U.ROLE_SUPER,
            "can_manage": me.get("role") in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT)}


def api_company_requests(q: dict | None = None) -> dict:
    """GET /api/company_requests —— 删企业申请列表（只有超管看得到，其他返回空）。"""
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": True, "requests": [], "pending": 0, "can_review": False}
    rows = CQ.load()[-100:]
    return {"ok": True, "requests": list(reversed(rows)),
            "pending": sum(1 for r in rows if r.get("status") == CQ.ST_PENDING),
            "can_review": True}


def _require_hq() -> dict | None:
    """账号管理：超管（任意企业）+ 企业管理员（仅本企业）—— 2026-11-10 用户口径。"""
    me = auth.get_request_user()
    if not me or me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理账号"}
    return None


def api_users_delete(data: dict) -> dict:
    deny = _require_hq()
    if deny:
        return deny
    uid = str(data.get("user_id", "") or "").strip()
    if not uid:
        return {"ok": False, "error": "缺少 user_id"}
    # 2026-10-23：不许删掉最后一个启用的超管
    guard = _guard_last_super(uid, new_status=U.ST_DISABLED)
    if guard:
        return guard
    return {"ok": True, "deleted": U.delete(uid)}


def api_libraries(q: dict | None = None) -> dict:
    """GET /api/libraries —— **已下线，恒返回空列表**。

    2026-11-19 前端库下拉就撤了，2026-11-27 后端库概念整体删除。
    保留这个路由只为让极老的缓存页面不 404（返回空列表即可让它正常降级）。"""
    return {"ok": True, "pool": str((q or {}).get("pool") or "ledger"),
            "libs": [], "total": 0,
            "note": "库概念已下线，一个池就是一个数据容器"}
