# -*- coding: utf-8 -*-
"""账号管理（2026-12-03 第 2 步·第十一批）

    api_users_save          新建 / 修改账号（身份、片区、责任人对应名）
    _ensure_builtin_admin   账号表为空时补一个内置超管（清库后不用手工初始化）

⚠️ 两条硬约束，别绕过：
   · **登录账号唯一**（不是姓名唯一）—— uk_account + 先查一遍给明确提示；
   · **不能把最后一个超管降级/停用**（_guard_last_super，否则没人能再进系统）。

「谁能管账号」由 api/settings.py 的 _require_hq 判定，不在本模块。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import access_log as ACL
import auth
import repo_db
import users as U
from api.settings import (_guard_last_super, _require_hq)
from api_base import (L, _default_company_id)

def api_users_save(data: dict) -> dict:
    """POST /api/users_save —— 创建账号 / 调整「身份 / 片区 / 责任人对应名」。"""
    deny = _require_hq()
    if deny:
        return deny
    name = str(data.get("name", "") or "").strip()
    if not name:
        return {"ok": False, "error": "姓名不能为空"}
    role = str(data.get("role", "") or "").strip()
    if role not in U.ROLES:
        return {"ok": False, "error": f"身份只能是：{'、'.join(U.ROLES)}"}
    zones = data.get("zones") or []
    if isinstance(zones, str):
        zones = [z for z in zones.split("|") if z.strip()]
    # 2026-11-23：片区改为动态字典，**任何非空值都合法**（不再是固定 8 项）。
    # 这里只做归一、去重和长度保护；合法值的清单由 `_zone_values()` 从合同数据算出来，
    # 前端下拉就是用它，账号绑定的值即使暂时没有合同在用也原样保留（不清配置）。
    zones = [z for z in dict.fromkeys(L.normalize_zone(z) for z in zones) if z]
    _long = [z for z in zones if len(z) > 32]
    if _long:
        return {"ok": False, "error": f"片区名太长（最多 32 字）：{'、'.join(_long)}"}
    if role == U.ROLE_ZONE and not zones:
        return {"ok": False, "error": "片区经理必须至少选一个片区"}
    if role in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT, U.ROLE_HQ) and zones:
        return {"ok": False, "error": "超级管理员/企业管理员/经营部看全部数据，请清空片区"}
    if role == U.ROLE_CLERK and len(zones) > 1:
        return {"ok": False, "error": "项目负责人只能归属一个片区（新建数据时作为默认片区）"}

    uid = str(data.get("user_id", "") or "").strip()
    before = None
    if uid:
        raw = next((u for u in U.load_users() if u.get("user_id") == uid), None)
        before = U.public_view(raw) if raw else None

    # 2026-11-10 多企业：超管可指定企业；企业管理员只能管本企业、且不能造超管。
    _me = auth.get_request_user() or {}
    _is_super = _me.get("role") == U.ROLE_SUPER
    _my_cid = str(_me.get("company_id") or "")
    if _is_super:
        company_id = str(data.get("company_id") or "").strip() or             str((before or {}).get("company_id") or "") or _default_company_id()
        if role == U.ROLE_SUPER:
            company_id = ""            # 超管跨企业，不归属任何一家
    else:
        if role == U.ROLE_SUPER:
            return {"ok": False, "error": "企业管理员不能创建超级管理员"}
        if before is not None and str(before.get("company_id") or "") != _my_cid:
            return {"ok": False, "error": "只能管理本企业的账号"}
        company_id = _my_cid

    # 2026-11-13 用户口径（第二版）：**登录账号不能重复** —— 不是姓名。
    # 数据库虽然有 uk_account 唯一索引，但真撞车时抛的是底层异常，前端只能看到"保存失败"，
    # 不知道是账号重了。这里先查一遍，给明确提示；比对忽略大小写与首尾空格。
    _acc = str(data.get("account", "") or "").strip()
    if _acc:
        for _u in U.load_users():
            if uid and str(_u.get("user_id") or "") == uid:
                continue                      # 编辑自己不算冲突
            if str(_u.get("account") or "").strip().lower() == _acc.lower():
                return {"ok": False,
                        "error": f"登录账号「{_acc}」已被占用（{_u.get('name') or ''}），请换一个"}

    # 2026-10-23：别把最后一个超管降级/停用掉（否则没人能再进系统与设置）
    guard = _guard_last_super(uid, new_role=role, new_status=str(data.get("status", "") or "") or None)
    if guard:
        return guard

    payload = {"user_id": uid, "name": name, "role": role, "zones": list(zones),
               "company_id": company_id,
               "owner_key": str(data.get("owner_key", "") or "").strip(),
               "account": str(data.get("account", "") or "").strip(),
               "email": str(data.get("email", "") or "").strip(),
               "phone": str(data.get("phone", "") or "").strip(),
               "status": str(data.get("status", "") or U.ST_ACTIVE)}
    # 2026-10-23：账号由经营部创建 —— 传了 password 就设/重置口令（PBKDF2 存散列，不存明文）
    pwd = str(data.get("password", "") or "")
    if pwd:
        if len(pwd) < 6:
            return {"ok": False, "error": "口令至少 6 位"}
        h, s = U.hash_password(pwd)
        payload["pass_hash"] = h
        payload["salt"] = s
        payload.setdefault("status", U.ST_ACTIVE)
        if payload.get("status") == U.ST_PENDING:
            payload["status"] = U.ST_ACTIVE      # 建了账号就等于已启用
    saved = U.upsert(payload)
    try:
        N.notify_perm_change(saved, before)
    except Exception as e:                     # 通知失败不该挡住权限保存
        return {"ok": True, "user": saved, "notice_error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "user": saved}


def _ensure_builtin_admin() -> None:
    """启动时兜底：账号表为空就建内置超管（清空数据后不用再手动初始化）。"""
    try:
        import users as _U
        if _U.ensure_builtin_admin():
            print("  已创建内置超管账号：", _U.BUILTIN_ADMIN["account"])
    except Exception as e:          # 不让账号问题挡住服务启动
        print("  ⚠ 内置超管创建失败：", e)
