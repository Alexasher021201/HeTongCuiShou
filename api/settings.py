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

from api.drafts import (CFG_FILE, _companies_of, app_of, load_cfg)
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
    # 企业管理员只看得到本企业账号；超管看全部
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
    # 删之前先把目标记下来 —— 删完就查不到了，操作日志的「对象」列会永远空白。
    # 2026-11-27 那条「删除账号」记录就是这样：target_name 是空的，事后没人知道删了谁。
    # 返回值里带 name，分发层的 audit_log._target() 会把它写进 target_name。
    target = next((u for u in U.load_users() if str(u.get("user_id") or "") == uid), None)
    if target is None:
        return {"ok": False, "error": "账号不存在（可能已被删除）"}
    # 不许删掉最后一个启用的超管
    guard = _guard_last_super(uid, new_status=U.ST_DISABLED)
    if guard:
        return guard
    ok = U.delete(uid)
    return {"ok": bool(ok), "deleted": bool(ok),
            "name": str(target.get("name") or ""),
            "account": str(target.get("account") or ""),
            "role": str(target.get("role") or "")}


def api_libraries(q: dict | None = None) -> dict:
    """GET /api/libraries —— **已下线，恒返回空列表**。

    2026-11-19 前端库下拉就撤了，2026-11-27 后端库概念整体删除。
    保留这个路由只为让极老的缓存页面不 404（返回空列表即可让它正常降级）。"""
    return {"ok": True, "pool": str((q or {}).get("pool") or "ledger"),
            "libs": [], "total": 0,
            "note": "库概念已下线，一个池就是一个数据容器"}


# ---------------------------------------------------------------- 企业删除 / 配置保存（2026-12-03 第十一批）
def del_company(name: str, uid: str) -> dict:
    """从该账号的下拉栏里删掉一条（右边那个叉）。只删记录，不动已生成的草稿。

    允许删到空 —— 那是用户的明确选择，别自作聪明把预置名单又塞回来。
    为了区分「删空了」和「从没用过」，这里写 `[]` 而不是 del 键。
    """
    nm = str(name or "").strip()
    cur = load_cfg()
    box = cur.setdefault("app", {}).setdefault("companies", {})
    lst = [x for x in _companies_of(cur, uid) if str(x.get("name") or "").strip() != nm]
    box[uid or ""] = lst
    L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return app_of(uid)


def _company_delete_guard(cid: str) -> tuple[str, str]:
    """能不能删这个企业 → (企业名, 拒绝原因)。原因空串 = 可以删。

    三闸：存在 / 至少留一个企业 / 名下无合同无账号无库。**绝不级联删数据**。
    """
    import repo_db
    row = repo_db.db.rows("SELECT id, name FROM company WHERE id=%s", (cid,))
    if not row:
        return "", "企业不存在（可能已被删除）"
    name = str(row[0].get("name") or cid)
    if len(repo_db.db.rows("SELECT id FROM company")) <= 1:
        return name, "系统至少要保留一个企业，不能删最后一个"
    c = (_company_counts().get(cid) or {"contracts": 0, "users": 0, "pools": 0})
    parts = []
    if c["contracts"]:
        parts.append(f"{c['contracts']} 条合同")
    if c["users"]:
        parts.append(f"{c['users']} 个账号")
    if c["pools"]:
        parts.append(f"{c['pools']} 个池")
    if parts:
        return name, (f"「{name}」下还有 {'、'.join(parts)}，不能删除。"
                      f"请先迁走/清空这些数据，或改为「停用」。")
    return name, ""


def _company_snapshot(cid: str) -> str:
    """发起申请那一刻的数据量快照，写进留痕（"0 合同 / 0 账号 / 0 库"）。"""
    c = (_company_counts().get(cid) or {"contracts": 0, "users": 0, "pools": 0})
    return f"{c['contracts']} 合同 / {c['users']} 账号 / {c['pools']} 个池"


def _company_delete_now(cid: str) -> dict:
    """真正执行删除（只被审批通过那条路调用）。"""
    import repo_db
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 池配置跟着企业走：企业删了要一并清掉，否则 pool 表留孤儿行
                cur.execute("DELETE FROM pool WHERE company_id=%s", (cid,))
                # lib 表下线后，表头字典/扩展列的级联清理由这里接管。
                # 删企业有「必须空企业」闸门（无合同），所以这三张表只会有字典类残留。
                cur.execute("DELETE FROM header_map WHERE company_id=%s", (cid,))
                cur.execute("DELETE FROM ext_col WHERE company_id=%s", (cid,))
                cur.execute("DELETE FROM company WHERE id=%s", (cid,))
    except Exception as e:
        return {"ok": False, "error": f"删除企业失败：{e}"}
    return {"ok": True, "deleted": cid}


def _supers() -> list[dict]:
    """当前所有启用中的超管（按角色实时查，新建账号自动包含）。"""
    return [u for u in U.load_users()
            if u.get("role") == U.ROLE_SUPER and u.get("status") != U.ST_DISABLED]


def api_company_del_request(data: dict) -> dict:
    """POST /api/company_del_request —— 发起「删企业」申请（2026-11-10 用户口径）。

    只给超管；要求**二次输入企业名**完全一致；空企业才让发起。
    发起后不删任何东西，只写一条 company_request + 给所有超管发一条站内通知，
    必须有人在铃铛里点「确认删除」才真删 —— 这就是用户要的「二次输入 + 通知确认留痕」。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以删除企业"}
    cid = str(data.get("id", "") or "").strip()
    confirm = str(data.get("confirm_name", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "缺少企业 id（请刷新页面重试）"}
    name, deny = _company_delete_guard(cid)
    if deny:
        return {"ok": False, "error": deny}
    if confirm != name:
        return {"ok": False, "error": f"企业名对不上：请输入「{name}」四个字原样确认"}
    old = CQ.pending_for(cid)
    if old:
        return {"ok": False, "error": f"「{name}」已经有一条待确认的删除申请，请到铃铛里处理"}
    me_name = str(me.get("name") or me.get("owner_key") or "")
    req = CQ.add(company_id=cid, company_name=name, confirm_text=confirm,
                 snapshot=_company_snapshot(cid),
                 requester_id=str(me.get("user_id") or ""), requester_name=me_name)
    # 通知所有超管（含发起人自己 —— 铃铛里点确认才是真正的"最后一下"）
    for u in _supers():
        try:
            N.add(str(u.get("user_id") or ""),
                  f"待确认：删除企业「{name}」",
                  f"{me_name} 申请删除企业「{name}」（当前 {req.get('snapshot')}）。"
                  f"确认无误请点「确认删除」，点「取消」则作废。此操作不可恢复。",
                  kind="co_del_req", link="coreq:" + str(req.get("request_id") or ""))
        except Exception:
            pass
    return {"ok": True, "request": req,
            "message": f"已提交，请到右上角铃铛里点「确认删除」才会真正删除「{name}」"}


def api_company_del_review(data: dict) -> dict:
    """POST /api/company_del_review {request_id, approve} —— 铃铛里点确认/取消。

    只有超管能批；批准那一刻**重新**跑一遍三闸（申请是空的、批准前被塞了数据 → 拒绝）。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以确认删除企业"}
    rid = str(data.get("request_id") or "").strip()
    approve = bool(data.get("approve"))
    req = CQ.get(rid)
    if not req:
        return {"ok": False, "error": "申请不存在"}
    if req.get("status") != CQ.ST_PENDING:
        return {"ok": False, "error": "这条申请已经处理过了"}
    cid = str(req.get("company_id") or "")
    name = str(req.get("company_name") or cid)
    if approve:
        _nm, deny = _company_delete_guard(cid)
        if deny:
            return {"ok": False, "error": deny}
        res = _company_delete_now(cid)
        if not res.get("ok"):
            return res
    reviewer = str(me.get("name") or me.get("owner_key") or "")
    row = CQ.update(rid, status=(CQ.ST_APPROVED if approve else CQ.ST_REJECTED),
                    reviewer_id=str(me.get("user_id") or ""),
                    reviewer_name=reviewer, reviewed_at=CQ._now(),
                    note=str(data.get("note") or ""))
    try:
        N.add(str(req.get("requester_id") or ""),
              (f"企业「{name}」已删除" if approve else f"删除「{name}」已取消"),
              f"{reviewer} {'确认删除' if approve else '取消了'}企业「{name}」。",
              kind="co_del_res", link="settings")
    except Exception:
        pass
    return {"ok": True, "status": row.get("status"), "deleted": cid if approve else "",
            "reviewer_name": reviewer, "companies": _companies_for(me)}


_CO_NAME_CACHE: dict[str, str] = {}


def _company_name_of(cid: str) -> str:
    """企业名（给日志做快照；企业被删后日志里仍有名字）。"""
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if cid in _CO_NAME_CACHE:
        return _CO_NAME_CACHE[cid]
    name = ""
    try:
        import repo_db
        r = repo_db.db.rows("SELECT name FROM company WHERE id=%s", (cid,))
        if r:
            name = str(r[0].get("name") or "")
    except Exception:
        name = ""
    if name:                       # 空名不缓存：企业可能是刚建的，下次再查
        _CO_NAME_CACHE[cid] = name
    return name


def save_cfg(user: dict) -> dict:
    """通用设置保存。空串会被跳过（刻意如此：保护密钥，避免前端空提交把 API Key 抹掉）。
    我方信息不走这里 —— 见 save_app()。"""
    cur = load_cfg()
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            for kk, vv in v.items():
                if vv not in (None, ""):
                    cur[k][kk] = vv
        else:
            cur[k] = v
    L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return cur


def save_app(patch: dict, uid: str) -> dict:
    """保存我方信息（文书工作台那一行），只动 `uid` 这个账号自己的名单。

    语义 = 「把这一组（公司全称 / 联系人 / 电话）存进我的下拉栏，并设为当前」：
      · 同名（去首尾空白后完全相同）→ 覆盖联系人电话，提到最前；
      · 没见过 → 新增一条放最前；
      · 公司全称留空 → 不写（没名字的条目在下拉栏里是一行空白，删都点不准）。

    不复用 save_cfg 的原因：save_cfg 跳过空串（「联系人清不掉」），而这里联系人/电话
    必须能显式写空 —— 换一家公司、对方对接人不同，就是要把旧的清掉。
    """
    name = str(patch.get("company_name") or "").strip()
    contact = str(patch.get("contact") or "").strip()
    phone = str(patch.get("phone") or "").strip()
    cur = load_cfg()
    box = cur.setdefault("app", {}).setdefault("companies", {})
    lst = _companies_of(cur, uid)
    if name:
        lst = [x for x in lst if str(x.get("name") or "").strip() != name]
        lst.insert(0, {"name": name, "contact": contact, "phone": phone,
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
        box[uid or ""] = lst
        L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return app_of(uid)
