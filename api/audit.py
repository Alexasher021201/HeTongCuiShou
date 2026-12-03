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

from api_base import (ROOT, _visible_cids)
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
        # 2026-10-23：按身份过滤（合同号为空的系统级告警保留）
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
    # 2026-11-10：巡检是**系统级**动作（备份全库 + 扫全部合同 + 重建驾驶舱），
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
    p = ROOT / "备份" / "router_audit.jsonl"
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
            # 2026-11-25：老记录没有 ok 字段 → 一律当成功（当时根本不写失败记录）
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
