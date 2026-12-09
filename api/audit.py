# -*- coding: utf-8 -*-
"""审计 / 巡检 / 泄露（2026-12-03 从 server.py 第 1 步拆出）

操作日志、出口泄露记录、手工巡检。巡检是系统级动作，只给超管。

搬迁原则：原语句逐字搬，未改口径。调用点仍叫原来的函数名（server.py 里 import 回来），
所以行为和拆分前完全一致。
"""
from __future__ import annotations

import json
import os
import re
import subprocess          # 2026-12-09：巡检子进程要用（拆分时漏了这两个 import，
import sys                 #   点「立即巡检」直接报 name 'subprocess' is not defined）
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import attach_store
import audit_log as AL
import auth
import company_requests as CQ
import notices as N
import ledger as L
import repo
import repo_db
import users as U
from compute import disp_contract_no, disp_node_no

from api.settings import (_companies_for)

from api_base import (ROOT, _default_company_id, _visible_cids)
def _alerts() -> list[dict]:
    """读 `台账/alerts_pending.json` —— **巡检审计产物，禁止再对外出数字**（2026-11-27 铁律 25）。

    这个函数现在只允许两处调用：
      ① `api_patrol_run`（「立即巡检」跑完 patrol 后回读自己刚写下的结果）；
      ② 审计 / 排查脚本。
    任何页面、接口、AI 问答要告警数，一律走 `alerts_live()` —— 否则立刻退回到
    「快照 188 vs 实时 225」那套两源分叉（改代码时务必自己盯住这一点）。
    """
    p = L.LEDGER_DIR / "alerts_pending.json"
    if p.exists():
        try:
            al = json.loads(p.read_text(encoding="utf-8"))["alerts"]
        except Exception:
            return []
        # 按身份过滤（合同号为空的系统级告警保留）
        vis = _visible_cids()
        if vis is not None:
            al = [a for a in al
                  if not str(a.get("contract_id") or "").strip()
                  or str(a.get("contract_id")) in vis]
        return al
    return []


def api_patrol() -> dict:
    """跑巡检子进程（独立解释器，与命令行行为完全一致）。默认全量（all 合算两池）。

    🚨 2026-11-10 隔离补漏：巡检输出是**全量**告警流水（合同号 + 未付金额 + 逾期天数），
    而 `/api/patrol` 又在只读白名单里 —— 片区经理点一下就能拿到全公司 71 条。
    现在只给管理侧（超管/企管/经营部/领导）；片区/项目负责人一律拒绝。
    """
    _me = auth.get_request_user() or {}
    _role = str(_me.get("role") or "")
    # 巡检是**系统级**动作（备份全库 + 扫全部合同 + 重建驾驶舱），
    # 输出里带所有企业、所有片区的合同号与未付金额，只能给超管。
    # 原来还给经营部/企管/领导（SEE_ALL_ROLES 是本企业口径，巡检却是全库），实测企业B能拿到金泽 71 条。
    if _role and _role != U.ROLE_SUPER:
        return {"ok": False, "output": "", "alerts": [],
                "error": "巡检是系统运维动作，只对超级管理员开放"}
    script = ROOT / "core" / "patrol.py"
    try:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        r = subprocess.run([sys.executable, str(script), "--scope", "all"], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=180,
                           encoding="utf-8", errors="replace", env=env)
        # 这里读快照是**唯一允许**的例外：上面 subprocess 刚跑完 patrol 并重写了
        # alerts_pending.json，读回来就是本次结果；再调 alerts_live 等于把巡检跑第二遍。
        # 前端拿到这份只用于「巡检结果面板」，页面上任何 KPI 数字仍走 alerts_live。
        return {"ok": r.returncode == 0, "output": r.stdout[-4000:], "error": r.stderr[-2000:],
                "alerts": _alerts()}
    except Exception as e:
        return {"ok": False, "error": str(e), "alerts": _alerts()}


def api_leak_audit() -> dict:
    """GET /api/leak_audit —— 统一出口检测的拦截记录（只有超管能看）。

    这是「只查一个口」的观测面：所有响应都过 `_leak_check`，
    命中就写这里 + `备份/leak_guard.log`。正常情况下 hits 应该永远是空的。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以查看"}
    import leak_guard as LG
    return {"ok": True, **LG.recent()}


def api_audit() -> dict:
    """模型调用审计统计（运维用）。

    「历史累计」= **全文件**逐行累加（早期只取最后 200 行，长日志下合计会被截断，口径偏小）；
    另按每条记录的 ts 日期前缀单独累加「今日」，供设置页显示当天调用次数与 token 用量。
    ⚠️ 2026-10-16：脱敏 / 分级 / S3 拦截相关的统计项已整体删除；老记录里那些字段不再参与统计。
    """
    # 2026-12-03：从 `备份/` 迁到 `runtime/` —— 备份目录混放代码备份和运行数据，
    # 清理时误删过一次（历史统计丢了）。运行数据只该待在 runtime。
    p = ROOT / "runtime" / "router_audit.jsonl"
    stats = {"calls": 0, "failed": 0, "tokens_in": 0, "tokens_out": 0,
             "today": {"calls": 0, "failed": 0, "tokens_in": 0, "tokens_out": 0}}
    today_iso = date.today().isoformat()
    rows = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            stats["calls"] += 1
            stats["tokens_in"] += r.get("tokens_in", 0)
            stats["tokens_out"] += r.get("tokens_out", 0)
            # 老记录没有 ok 字段 → 一律当成功（当时根本不写失败记录）
            bad = r.get("ok") is False
            if bad:
                stats["failed"] += 1
            # ts 形如 "2026-10-13T14:40:44"（本机本地时间、无时区）→ 按日期前缀归入「今日」
            if str(r.get("ts", "")).startswith(today_iso):
                stats["today"]["calls"] += 1
                stats["today"]["tokens_in"] += r.get("tokens_in", 0)
                stats["today"]["tokens_out"] += r.get("tokens_out", 0)
                if bad:
                    stats["today"]["failed"] += 1
            rows.append(r)
    return {"stats": stats, "rows": rows[-20:]}


# ---------------------------------------------------------------- 操作日志查询（2026-12-03 第九批）
# 与上面的「审计统计 / 泄露记录 / 巡检」同属"看系统发生了什么"，所以归在这个模块。
def _audit_company(me: dict, path: str, body, result) -> str:
    """这条日志算在哪家企业名下。

    超管跨企业 → 记到**目标企业**（新建企业记新企业、删企业记被删的那家），
    这样"按公司分类"才有意义；其他身份记自己企业。
    """
    role = str(me.get("role") or "")
    cid = str(me.get("company_id") or "")
    if role != U.ROLE_SUPER:
        return cid
    b = body if isinstance(body, dict) else {}
    r = result if isinstance(result, dict) else {}
    for k in ("company_id",):
        if b.get(k):
            return str(b[k])
    if path.startswith("/api/company"):
        if isinstance(r.get("company"), dict) and r["company"].get("id"):
            return str(r["company"]["id"])
        if r.get("deleted"):
            return str(r["deleted"])
        if b.get("id"):
            return str(b["id"])
    if isinstance(r.get("company"), dict) and r["company"].get("id"):
        return str(r["company"]["id"])
    return cid or _default_company_id()


def _audit_days(v) -> int:
    """表头「时间」筛选：只接受 1 / 7 / 30 三档，其余当「不限」。"""
    try:
        n = int(str(v or "0").strip())
    except Exception:
        return 0
    return n if n in (1, 7, 30) else 0


def api_audit_events(q: dict | None = None) -> dict:
    """GET /api/audit_events?company=&limit=&q= —— 操作日志（2026-11-10 用户口径）。

    · 企业管理员：只能看**本企业**，切不了公司；
    · 超级管理员：可看**所有企业**，按公司分组，默认只显示一家（有合同的第一家）。
    """
    me = auth.get_request_user() or {}
    role = str(me.get("role") or "")
    if role not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有企业管理员或超级管理员可以查看操作日志",
                "events": [], "companies": [], "company_id": ""}
    q = q or {}
    # 只看我自己（超管可跨企业，企管仍限本企业）
    mine = str(q.get("mine") or "").strip() in ("1", "true", "on")
    my_cid = str(me.get("company_id") or "")
    if role == U.ROLE_ADMIN_ENT:
        cid = my_cid
        if not cid:
            return {"ok": True, "events": [], "companies": [], "company_id": "",
                    "can_switch": False, "limit": 100, "mine": mine}
    elif mine:
        # 超管勾「只看我自己」→ 不限企业，看自己在所有企业做过的操作
        cid = ""
    else:
        cid = str(q.get("company") or "").strip() or _default_company_id()
        known = {c["id"] for c in _companies_for(me)}
        if cid and cid not in known:
            cid = _default_company_id()
    try:
        limit = int(q.get("limit") or 100)
    except Exception:
        limit = 100
    limit = max(1, min(limit, 500))
    qs = str(q.get("q") or "").strip()
    # 用户口径（两次确认后的最终版）：
    #   · 企管能看到**本企业名下的所有操作** —— 包括超管对本企业做的
    #     （超管不属于任何企业，但他的操作落在被操作企业名下，这对企管是有效信息）；
    #   · 企管看不到**别家企业**的任何记录。
    # 所以按「业务归属企业」过滤，不按操作人企业。`user_company_id` 字段保留备用。
    _mine_uid = str(me.get("user_id") or "") if mine else ""
    events = AL.query(cid, limit=limit, q=qs,
                      mine_user_id=_mine_uid,
                      result=str(q.get("result") or "").strip(),
                      role=str(q.get("role") or "").strip(),
                      action=str(q.get("action") or "").strip(),
                      target_type=str(q.get("target_type") or "").strip(),
                      user_id=str(q.get("user_id") or "").strip(),
                      days=_audit_days(q.get("days")))
    # 历史行里 action 存的是接口路径（补映射之前写的），渲染成「/api/pool_del」
    # 这种给业务人看不懂的东西。这里按 ACTIONS 再翻一次，翻不到才原样保留。
    for _e in events:
        _a = str(_e.get("action") or "")
        if _a.startswith("/api/"):
            _e["action"] = AL.ACTIONS.get(_a, (_a,))[0]
    counts = AL.count_by_company()
    comps = []
    for c in _companies_for(me):
        info = counts.get(c["id"]) or {}
        comps.append({"id": c["id"], "name": c["name"],
                      "count": int(info.get("count") or 0), "deleted": False})
    # 企业被删了，但日志要留痕 —— 用快照名字补一项「已删除企业」，**只有超管**能看到。
    # ⚠️ 不能补给企管：那等于把别家企业的名字和日志条数透给他（实测踩过）。
    # 用户口径：下拉里出现「out_company（已删除）」这种残留项，删干净。
    # 企业下拉只列**当前真实存在**的企业；历史日志里指向已不存在企业的记录，
    # 让它随企业一起沉底，不再单独造一项（info["name"] 为空时还会把内部 id 露出来）。
    total = len(events) if mine else int((counts.get(cid) or {}).get("count") or 0)
    # 表头筛选的可选值（2026-11-28）。动作按「中文名」聚合 —— 历史行存的是接口路径，
    # 同一个动作会同时出现「删除池」和「/api/pool_del」两个值，必须合并。
    try:
        fv = AL.facets(cid, _mine_uid)
    except Exception:
        fv = {"actions": [], "roles": [], "targets": [], "users": []}
    _am = {}
    for _it in fv.get("actions") or []:
        _v = str(_it.get("v") or "")
        _cn = AL.ACTIONS.get(_v, (_v,))[0] if _v.startswith("/api/") else _v
        _am[_cn] = int(_am.get(_cn) or 0) + int(_it.get("n") or 0)
    fv["actions"] = [{"v": k, "n": v} for k, v in
                     sorted(_am.items(), key=lambda kv: -kv[1])]
    return {"ok": True, "company_id": cid, "events": events, "companies": comps,
            "can_switch": role == U.ROLE_SUPER, "limit": limit, "total": total,
            "mine": mine, "query": qs, "facets": fv}
