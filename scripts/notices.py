# -*- coding: utf-8 -*-
"""站内通知（2026-10-23，顶栏小喇叭的数据源）。

存放：`台账/notices.csv`（跟着台账走，备份/迁移时一起带走）。
字段：
  notice_id  唯一 id
  to_user    收件人 user_id；空串 = 全员公告
  kind       perm（权限变更）| biz（业务提醒）
  title      一行标题（列表里显示）
  body       正文（点开看）
  link       可选，前端跳转用的锚点（如 view-ledger）
  created_at / read_at  ISO 时间；read_at 空 = 未读

⚠️ 未读数按收件人算：`to_user == 我` 或 `to_user == ""`（公告）。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

NOTICE_FILE = "notices.csv"
NOTICE_COLS = ["notice_id", "to_user", "kind", "title", "body", "link",
               "created_at", "read_at"]

KIND_PERM = "perm"
KIND_BIZ = "biz"
KIND_CN = {KIND_PERM: "权限", KIND_BIZ: "业务"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def path_of(ledger_dir: Path | str | None = None) -> Path:
    from ledger import LEDGER_DIR
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    return d / NOTICE_FILE


def load(ledger_dir: Path | str | None = None) -> list[dict]:
    """读全部通知。

    ⚠️ 2026-11-10 修复：原来写成 `read_table(p) if p.exists() else []`。
    数据库模式下来台账目录已经**没有任何 CSV**（用户 11-06 决定下线 CSV），
    于是 p.exists() 恒 False → **铃铛永远 0 条**，通知写了也读不出来。
    repo.read_table 自己会按表名走库，文件在不在都无所谓。
    """
    import repo
    return repo.read_table(path_of(ledger_dir))


def _save(rows: list[dict], ledger_dir: Path | str | None = None) -> None:
    import repo
    p = path_of(ledger_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    repo.write_csv(p, NOTICE_COLS, rows)


def _new_id(to_user: str, title: str, created_at: str) -> str:
    """稳定 id：同一人 + 同一标题 + 同一秒 → 同一条（防重复插入）。"""
    return hashlib.sha1(f"{to_user}|{title}|{created_at}".encode("utf-8")).hexdigest()[:12]


def add(to_user: str, title: str, body: str = "", kind: str = KIND_BIZ,
        link: str = "", ledger_dir: Path | str | None = None) -> dict:
    rows = load(ledger_dir)
    ts = _now()
    nid = _new_id(str(to_user or ""), title, ts)
    if any(r.get("notice_id") == nid for r in rows):
        return {"ok": True, "duplicate": True, "notice_id": nid}
    row = {"notice_id": nid, "to_user": str(to_user or ""), "kind": kind,
           "title": title, "body": body, "link": link, "created_at": ts, "read_at": ""}
    rows.append(row)
    _save(rows, ledger_dir)
    return {"ok": True, "notice_id": nid}


def list_for(user_id: str, ledger_dir: Path | str | None = None,
             limit: int = 50) -> list[dict]:
    """某人的通知（含全员公告），**新的在前**。"""
    uid = str(user_id or "")
    rows = [r for r in load(ledger_dir)
            if str(r.get("to_user", "")) in (uid, "")]
    rows.sort(key=lambda r: (str(r.get("created_at", "")), str(r.get("notice_id", ""))),
              reverse=True)
    return rows[:limit]


def unread_count(user_id: str, ledger_dir: Path | str | None = None) -> int:
    return sum(1 for r in list_for(user_id, ledger_dir, limit=10_000) if not r.get("read_at"))


def mark_read(user_id: str, notice_id: str = "",
              ledger_dir: Path | str | None = None) -> int:
    """标记已读：给了 notice_id 就只标那一条，否则把该人所有未读都标掉。返回条数。"""
    uid = str(user_id or "")
    rows = load(ledger_dir)
    n = 0
    ts = _now()
    for r in rows:
        if str(r.get("to_user", "")) not in (uid, ""):
            continue
        if r.get("read_at"):
            continue
        if notice_id and str(r.get("notice_id", "")) != str(notice_id):
            continue
        r["read_at"] = ts
        n += 1
    if n:
        _save(rows, ledger_dir)
    return n


def notify_perm_change(user: dict, before: dict | None,
                       ledger_dir: Path | str | None = None) -> None:
    """权限被改动时给当事人发一条通知（含降级说明）。

    `before` 为空表示首次分配。降级判定：原身份比新身份看得少 → 降级。
    """
    uid = str((user or {}).get("user_id", ""))
    if not uid:
        return
    role_rank = {"hq": 3, "zone": 2, "clerk": 1}
    role_cn = {"hq": "经营部", "zone": "片区经理", "clerk": "项目负责人"}
    new_role = str(user.get("role", "clerk"))
    old_role = str((before or {}).get("role", "") or "")
    name = user.get("name") or user.get("account") or "你"
    zones = user.get("zones") or []
    zone_txt = "、".join(zones) if isinstance(zones, (list, tuple)) else str(zones or "")

    if before is None:
        title = "你已被分配权限"
        body = (f"身份：{user.get('role_cn') or new_role}"
                + (f"；片区：{zone_txt}" if zone_txt else "；可见范围：仅自己录入的数据"))
        kind = KIND_PERM
    elif old_role != new_role:
        if role_rank.get(new_role, 0) < role_rank.get(old_role, 0):
            title = f"权限已下调：{role_cn.get(old_role, old_role)} → {role_cn.get(new_role, new_role)}"
            body = ("你的权限被下调。现在**只能查看自己录入的数据**"
                    "（原片区授权已收回）。如有疑问请联系经营部管理员。")
        else:
            title = f"权限已提升：{role_cn.get(old_role, old_role)} → {role_cn.get(new_role, new_role)}"
            body = (f"身份：{user.get('role_cn') or new_role}"
                    + (f"；片区：{zone_txt}" if zone_txt else ""))
        kind = KIND_PERM
    else:
        title = "片区授权已更新"
        body = (f"可见片区：{zone_txt}" if zone_txt else "片区授权已清空，仅可见自己录入的数据")
        kind = KIND_PERM
    # 2026-11-28 用户口径：权限通知不做跳转 —— 没有「系统与设置」权限的账号
    # （片区经理/业务员）点过去只会跳空，所以 link 留空，铃铛里只标已读。
    # 只有项目类通知（link="contract:<合同编号>"）才跳，且直接落到那份合同。
    add(uid, title, body, kind=kind, link="", ledger_dir=ledger_dir)
