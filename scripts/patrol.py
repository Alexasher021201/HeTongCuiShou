# -*- coding: utf-8 -*-
"""patrol.py —— 每日巡检引擎（0 LLM token，设计 §4.1）。

管线：四类扫描(Alert) → provider 健康探测 → ima 同步对账 → 驾驶舱快照 → 输出 Alert 队列。
**2026-11-27 起只读**：不再「状态推进」写回节点状态（派生值改由 ledger.node_status 现算），
也不再备份台账（2026-10-16 用户口径已关闭）。跑与不跑，只影响它自己的产物，不影响页面数字。
用法：python patrol.py [--today 2026-10-06]
"""
from __future__ import annotations
import argparse
import json
import sys
import zipfile
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config_loader import load_config, ROOT
from ledger import (Alert, Ledger, LEDGER_DIR, MAIN_POOL_DIR, load_ledger,
                    merge_ledgers,
                    sha1_key, write_pending_alerts,
                    node_is_overdue, node_overdue_days, resolve_due_date)
from compute import disp_contract_no, disp_node_no, next_refresh_due, statute_days_remaining

HEALTH_FILE = ROOT / "备份" / "provider_health.json"

# 台账备份开关（2026-10-16 用户口径：不留备份，直接现场改）。改 True 即恢复每日 zip。
ENABLE_LEDGER_BACKUP = False


# ---------------------------------------------------------------- 四类扫描
def run_daily_check(led: Ledger, today: date, cfg: dict) -> list[Alert]:
    alerts: list[Alert] = []
    gp = cfg.get("grace_periods", {})
    lvl = cfg.get("level_up_rules", {})
    comp = (lvl.get("complaint_rules", {}) or {})
    st = cfg.get("statute", {})
    years = int(st.get("years", 3))
    yellow = int(st.get("yellow_remaining_days", 365))
    red = int(st.get("red_remaining_days", 180))
    refresh_days = int(st.get("refresh_interval_days", 90))
    letter_days = int(gp.get("demand_letter_days", 10))

    def add(kind, sev, cid, nid, msg, sug):
        # alert_id 语义仍是「当天清单」的幂等键（同日同内容重复巡检 → 同 id，不会堆积），
        # 但**必须把 severity 与文案一起纳入哈希**：同合同同日可能同时触发多条不同告警
        # （律师函升级 / 工信部 / 国务院督查 / 时效 …），只哈希 (kind,cid,nid,today) 会撞号。
        # 2026-10-15 全量自检实测：146 条告警只剩 116 个唯一 id，20 个 id 被 50 条告警共用
        # —— 前端/Agent 若拿 alert_id 当 key 会串行。
        alerts.append(Alert(sha1_key(kind, cid, nid or "", today.isoformat(), str(sev), msg, sug),
                            kind, sev, cid, nid, msg, sug))

    for c in led.contracts:
        if c.status == "CLOSED":
            continue
        # 2026-11-16 修：原来一律 `nodes_of(c.contract_id)`（按**编号**取节点）。
        # 源表有 2 组重复编号（CY-JL-2020-009 / CY-QZ-2022-001），那两份合同会互相
        # 取到对方的节点 → 每条预警都算两遍（实测 009 出了 12 条，应为 6 条）。
        # 有内部主键就按 contract_ref 精确取；CSV 模式 id=0 时才退回编号。
        _ref = int(getattr(c, "id", 0) or 0)
        nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(c.contract_id)
        # actions 没有 contract_ref 字段，只能按编号取（两份同编号合同共用动作记录，
        # 影响仅限「是否已发过律师函」这类去重判断，比节点口径粗一档，已知并接受）。
        acts = led.actions_of(c.contract_id)
        done_types = {a.action_type for a in acts if a.done_date and a.confirmed_by}
        overdue_nodes = []

        for n in nodes:
            # 逾期判定统一走 ledger.node_is_overdue：有应付日按应付日，无则按项目现实进度兜底
            # 2026-11-27：这里原来还有 `n.status == "PAID"` 这个前置条件 —— 它读的是**库里的
            # 陈旧值**（唯一写入点是巡检自己，不跑就不更新），已删。`unpaid <= 0` 就是 PAID
            # 的定义（见 `ledger.node_status()`），同一个判断用现算的值，不依赖库状态。
            if n.unpaid <= 0:
                continue
            if not node_is_overdue(n, c, today):
                continue
            eff = resolve_due_date(n, c)
            overdue_days = node_overdue_days(n, c, today)
            overdue_nodes.append((n, overdue_days))

            # 2026-11-27：这里原来有 `n.status = "OVERDUE"` 并在巡检结束后整表写回库。
            # 已删除 —— 节点状态是**派生值**（读多少 + 过没过应付日就能算），
            # 落库只会让「不跑巡检 = 状态停在旧值」；改由 `ledger.node_status()` 请求时现算。
            # 顺带消掉一个真实风险：`save_receivables` 是整表覆写，与网页端同时写会互相吞行
            # （2026-10-15 全量自检复现过丢数据）。巡检从今天起**不再写任何业务数据**。

            # ⚠️ 告警口径＝「每日全量」（用户 2026-10-15 定）：
            #    凡「逾期未付」节点，**每轮巡检都进当日待办**，直到回款或人工处理。
            #    曾用「只在 status 翻转那一刻发一次」→ 首轮已把全部逾期节点翻成
            #    OVERDUE 并落库，之后每轮 status 都已是 OVERDUE，告警永久 0 条
            #    （用户反馈「根本巡不出来」）。且告警 id 本就含当日日期
            #    （sha1_key(kind,cid,nid,today)），语义即「当天清单」，同日重复
            #    巡检结果稳定、不会重复堆积。
            # 文案里的节点/合同编号一律用**显示编号**（CY-0039-01 → 39-01，用户 2026-10-15 口径）；
            # Alert 结构里的 cid/nid 字段仍是原始台账键（机器对账、幂等 id 都靠它）。
            if eff is not None:
                msg = f"节点 {disp_node_no(n.node_id)} 逾期 {overdue_days} 天，未付 {_q(n.unpaid)} 元"
            else:
                # 2026-10-16 用户口径：「没有竣工验收报告的时间但是已经竣工的就显示天数不详，
                # 有验收报告的就显示逾期天数」。此分支恰好只覆盖「进度已达已完工/已竣工、
                # 但台账未登记竣工验收日」的节点（非竣工类若逾期必然带 due_date → eff 非空），
                # 故一律显示「天数不详」，既不猜天数、也不再兜一句含糊的「按项目进度视为已到期」。
                msg = (f"节点 {disp_node_no(n.node_id)} 逾期（天数不详：未登记竣工验收报告时间），"
                       f"未付 {_q(n.unpaid)} 元")
            add("OVERDUE_NEW", 2, c.contract_id, n.node_id, msg,
                "SOP#第一层(一) 正式催款函 | 模板A")

        max_od = max((d for _, d in overdue_nodes), default=0)
        unpaid_total = sum(n.unpaid for n in nodes)

        # ---- LEVEL_UP：律师函三触发（确定性部分）
        if overdue_nodes and "LAWYER_LETTER" not in done_types:
            reasons = []
            if max_od >= int(lvl.get("lawyer_letter_overdue_days", 60)):
                reasons.append(f"节点逾期已超 {lvl.get('lawyer_letter_overdue_days', 60)} 日")
            letters = [a for a in acts if a.action_type == "DEMAND_LETTER" and a.done_date]
            if letters and any(today > (a.done_date + _td(letter_days)) for a in letters):
                reasons.append("催款函限期届满仍未付款")
            refusal = [a for a in acts if a.action_type == "DEBTOR_REFUSAL_STATED" and a.done_date and a.confirmed_by]
            if refusal:
                reasons.append("业主明示拒付（人工已确认）")
            if reasons:
                add("LEVEL_UP", 2, c.contract_id, None,
                    f"建议升级律师函：{'；'.join(reasons)}",
                    "SOP#第一层(三) 律师函 | 模板B")

        # ---- LEVEL_UP：行政监管并行启动
        if max_od >= int(comp.get("miit_overdue_days_min", 90)) and \
           c.amount >= _dec0(comp.get("miit_amount_min", 50000)) and \
           "COMPLAINT_MIIT" not in done_types:
            add("LEVEL_UP", 2, c.contract_id, None,
                f"逾期 {max_od} 天且金额达标，建议登记工信部投诉平台（并行）",
                "SOP#第二层(一) 工信部投诉平台 | 模板C")
        if max_od >= int(comp.get("dc_tousu_overdue_days_min", 180)) and \
           c.amount >= _dec0(comp.get("dc_tousu_amount_min", 1000000)) and \
           "DC_TOUSU" not in done_types:
            add("LEVEL_UP", 3, c.contract_id, None,
                "金额大且久拖不决，建议国务院互联网+督查平台反映线索",
                "SOP#第二层(五) 互联网+督查 | 模板C")

        # ---- STATUTE：时效守护
        base = min((d for d in (resolve_due_date(n, c) for n, _ in overdue_nodes)
                    if d is not None), default=None)
        li = led.last_interrupt(c.contract_id)
        rem = statute_days_remaining(li, base, today, years)
        if rem is not None:
            # ⚠️ rem<0 ＝ 时效期间**已过**，措辞必须与「还剩 N 天」区分（曾出现「仅剩 -1112 天」假信号）。
            if rem < 0:
                add("STATUTE", 3, c.contract_id, None,
                    f"诉讼时效已过 {abs(rem)} 天（已届满），须核实是否存在中断/中止事由，立即咨询律师",
                    "SOP#时效守护 | 模板A/D")
            elif rem <= red:
                add("STATUTE", 3, c.contract_id, None,
                    f"诉讼时效仅剩 {rem} 天（红色预警），立即执行中断动作或咨询律师",
                    "SOP#时效守护 | 模板A/D")
            elif rem <= yellow:
                add("STATUTE", 2, c.contract_id, None,
                    f"诉讼时效剩余 {rem} 天（黄色预警），安排中断动作",
                    "SOP#时效守护 | 模板A/D")
        nrd = next_refresh_due(acts, today, refresh_days)
        if nrd is not None and nrd <= today:
            add("STATUTE", 2, c.contract_id, None,
                f"距上次时效中断已满 {refresh_days} 天周期，建议再次催告留痕",
                "SOP#时效守护 | 模板A/D")

        # ---- INSTALLMENT_BREACH：分期违约加速到期
        for a in acts:
            if a.action_type == "INSTALLMENT_AGREEMENT" and a.done_date and a.confirmed_by:
                if unpaid_total > 0 and (today - a.done_date).days > 30:
                    add("INSTALLMENT_BREACH", 3, c.contract_id, None,
                        "分期承诺签订后仍有款项逾期超30日，触发加速到期条款，建议立即启动救济",
                        "SOP#附录E 加速到期 | 模板B/C")

    alerts.sort(key=lambda a: (-a.severity, a.contract_id, a.kind))
    return alerts


def _q(x) -> str:
    from decimal import Decimal
    return f"{Decimal(x).quantize(Decimal('0.01'))}"


def _dec0(v) -> "Decimal":
    from decimal import Decimal
    return Decimal(str(v))


def _td(days: int):
    from datetime import timedelta
    return timedelta(days=days)


# ---------------------------------------------------------------- 备份
def backup_ledger(today: date) -> Path | None:
    """台账备份 —— 2026-10-16 用户口径「不留备份，我们直接现场改即可」→ **默认关闭**。

    保留函数壳（供历史脚本/测试 import 不炸），但不再写任何 zip。若要恢复备份，
    把 ENABLE_LEDGER_BACKUP 改回 True 即可（实现体未删）。
    """
    if not ENABLE_LEDGER_BACKUP:
        return None
    bak = ROOT / "备份"
    bak.mkdir(exist_ok=True)
    out = bak / f"台账_{today.strftime('%Y%m%d')}.zip"
    if out.exists():
        return out
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("contracts.csv", "receivables.csv", "actions.csv"):
            p = LEDGER_DIR / name
            if p.exists():
                z.write(p, f"台账/{name}")
    return out


# 2026-11-16：合并规则收敛到 ledger.merge_ledgers（此处原有一份完全相同的实现）。
_merge_ledgers = merge_ledgers


def _load_scope_ledgers(scope: str) -> list[tuple[Ledger, "Path"]]:
    """按巡检口径取台账列表（每项 = (台账, 落盘目录)）：
    `ledger` → 台账池；`main` → 主表池；`all`（默认）→ 两池各一份。

    返回**列表**而非合并后的单份 —— 巡检要按池分别取台账（两池文件不同，
    合成一份后无法再区分来源）。2026-11-27 起巡检**不再写回状态**，
    列表只剩「取数 + 合并」用途。"""
    scope = str(scope or "").strip() or "all"

    def _ensure(p: "Path") -> Ledger:
        p.mkdir(parents=True, exist_ok=True)
        from ledger import CONTRACT_COLS, RECEIVABLE_COLS, ACTION_COLS, write_csv_atomic
        specs = {"contracts.csv": CONTRACT_COLS, "receivables.csv": RECEIVABLE_COLS,
                 "actions.csv": ACTION_COLS}
        for name, cols in specs.items():
            if not (p / name).exists():
                write_csv_atomic(p / name, cols, [])
        return load_ledger(p)

    if scope == "ledger":
        return [(load_ledger(), LEDGER_DIR)]
    if scope == "main":
        return [(_ensure(MAIN_POOL_DIR), MAIN_POOL_DIR)]
    # all：两池；润达池尚未建表时也一并建好（保证巡检不因第二池缺 actions.csv 报 missing_file）
    out = [(load_ledger(), LEDGER_DIR)]
    out.append((_ensure(MAIN_POOL_DIR), MAIN_POOL_DIR))
    return out


# ---------------------------------------------------------------- 主管线
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", type=date.fromisoformat, default=date.today())
    ap.add_argument("--scope", default="all", help="all | ledger | main（巡检统计口径，默认 all 合算）")
    args = ap.parse_args()
    today = args.today

    cfg = load_config()
    scoped = _load_scope_ledgers(args.scope)
    led = _merge_ledgers(*[sub for sub, _d in scoped]) if len(scoped) > 1 else scoped[0][0]

    backup_ledger(today)

    # 2026-11-27：**不再逐池写回状态**。原来这里是
    #     for sub, d in scoped: before=…; run_daily_check(sub,…); if changed: save_receivables(sub, d)
    # 删掉的理由有两条：① 节点 status 已是派生值（`ledger.node_status` 现算），写库等于造
    # 第二个事实源，且「不跑巡检就停在旧状态」（实测 51/500 个节点错）；② 那段是**整表覆写**，
    # 与网页端同时写会互相吞行（2026-10-15 复现过丢数据）。巡检现在只读不写业务数据。
    # 合算台账已含两池全部合同，跑一遍就够（原来逐池跑一遍只为逐池写回）。
    alerts = run_daily_check(led, today, cfg)

    # provider 健康探测（结果冻结至下轮巡检——路由确定性）
    health = {}
    try:
        from probe_providers import probe_all
        health = probe_all(cfg)
        HEALTH_FILE.parent.mkdir(exist_ok=True)
        HEALTH_FILE.write_text(json.dumps(
            {"probed_at": datetime.now().isoformat(timespec="seconds"), "health": health},
            ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:                          # 探测失败不阻塞巡检（PROVIDER_DOWN）
        print(f"[warn] provider 探测失败（不阻塞巡检）: {e}")

    # ima 同步 + 对账（固定时序：先 sync 后 audit）
    mirror = []
    try:
        from ima_sync import run_sync_and_audit
        mirror = run_sync_and_audit(cfg)
    except Exception as e:
        print(f"[warn] ima 同步跳过: {e}")

    # 驾驶舱快照
    if cfg.get("dashboard", {}).get("enabled", True):
        try:
            from generate_dashboard import render_dashboard, snapshot
            render_dashboard(snapshot(led, alerts, mirror, today),
                             ROOT / cfg.get("dashboard", {}).get("output", "dashboard/index.html"))
        except Exception as e:
            print(f"[warn] 驾驶舱生成失败: {e}")

    out = write_pending_alerts(alerts)
    print(f"巡检完成 {today.isoformat()}：Alert {len(alerts)} 条"
          f"（红 {sum(1 for a in alerts if a.severity==3)} / 黄 {sum(1 for a in alerts if a.severity==2)}"
          f" / 蓝 {sum(1 for a in alerts if a.severity==1)}）")
    for a in alerts:
        print(f"  [{'红黄蓝'[3 - a.severity]}] {a.kind} {disp_contract_no(a.contract_id)} {a.message}")
    print(f"Alert 队列: {out}")
    print(f"驾驶舱: {(ROOT / 'dashboard' / 'index.html').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
