# -*- coding: utf-8 -*-
"""generate_dashboard.py —— 驾驶舱五看板渲染（设计 v2 §4.6/§8.5）。

看板 = 独立只读路径（CQRS）：数据快照由确定性代码从台账三表直接计算，
不经 LLM、不经 Agent 写路径——看板数字天然与台账同源。
渲染：标准库 string.Template 单页 HTML（ECharts CDN，<noscript> 表格兜底），
双击 file:// 直开，零服务器。
"""
from __future__ import annotations
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import ROOT, load_config
from ledger import (Alert, Ledger, MirrorState, contract_money, node_is_overdue,
                    resolve_due_date, safe_name)
from compute import (AGING_ORDER, AGING_UNKNOWN, aging_bucket, compute_overdue_interest,
                     disp_contract_no, rule_from_config, statute_days_remaining)

# 2026-10-15 用户口径：**不要证据专卷目录**（原件在现实里管理，主档数据 + 动作留痕已足够）。
# 因此原「看板4 证据完整度台」连同 EVIDENCE_CATS / _EVIDENCE_KEYWORDS / evidence_grid 一并下线。
_L1 = {"DEMAND_LETTER", "INVOICE", "VISIT", "LAWYER_LETTER", "INSTALLMENT_AGREEMENT"}
_L2 = {"COMPLAINT_MIIT", "COMPLAINT_12345", "SUPERVISOR_LETTER", "DC_TOUSU"}
_L3 = {"PAYMENT_ORDER", "PRESERVATION", "LAWSUIT", "ARBITRATION"}
_L4 = {"FACTORING"}

# 预警类型的中文名（2026-10-28：界面上原来直接显示 STATUTE / LEVEL_UP 这种枚举，用户看不懂）
_ALERT_KIND_CN = {
    "OVERDUE_NEW": "新逾期",
    "LEVEL_UP": "层级升级",
    "STATUTE": "时效预警",
    "INSTALLMENT_BREACH": "分期违约",
}


@dataclass
class DashboardData:
    generated_at: str
    funnel: list[dict] = field(default_factory=list)
    alerts: list[dict] = field(default_factory=list)
    statute_bars: list[dict] = field(default_factory=list)
    aging: dict[str, float] = field(default_factory=dict)
    interest_total: float = 0.0
    recovery: dict[str, float] = field(default_factory=dict)
    system: dict = field(default_factory=dict)
    mirror: dict = field(default_factory=dict)
    # 动作台账计数（2026-10-19 第三十二轮）：漏斗说明文案要按**真实条数**说，不能再写死"0 条"。
    # total = 动作记录总数；effective = 已登记回执凭证（confirmed_by 非空）＝事实已发生的条数。
    action_stats: dict = field(default_factory=dict)


def _f(x: Decimal) -> float:
    return float(x.quantize(Decimal("0.01")))


def _nodes_of(led: Ledger, c) -> list:
    """取一份合同的节点 —— **按内部主键**，不按编号（2026-11-25）。

    两池各存一份同名合同（500 行 / 250 编号），`nodes_of(编号)` 会把两份合同
    的节点一起返回，金额直接翻倍。只有拿不到 id 的老数据才回落编号。
    """
    try:
        _r = int(getattr(c, "id", 0) or 0)
    except (TypeError, ValueError):
        _r = 0
    return led.nodes_of_ref(_r) if _r else led.nodes_of(getattr(c, "contract_id", ""))


def _contract_stage(led: Ledger, cid: str, today: date) -> str:
    done = {a.action_type for a in led.actions_of(cid) if a.done_date and a.confirmed_by}
    if done & _L4:
        return "L4 资金变通"
    if done & _L3:
        return "L3 司法途径"
    if done & _L2:
        return "L2 行政施压"
    c = led.contract(cid)
    nodes = led.nodes_of(cid)
    # 逾期口径统一：有应付日按应付日，无则按项目现实进度兜底（已完工/已竣工视为已到期）
    if any(node_is_overdue(n, c, today) for n in nodes):
        if done & _L1:
            return "L1 商务催收"
        return "逾期未动作"
    return "正常履约"


# 2026-11-16：规则收敛到 ledger.safe_name（原处另有一份，两份靠注释约定"必须一致"）。
_safe_name = safe_name


def _plus_years(d, years: int = 2):
    """按**自然年**加年（2/29 落到 2/28）。与 compute.statute_days_remaining 同一规则。

    时效图上的天数就是从这一天算的，所以 tooltip 必须给出同一个日期；
    写死 730 天会在跨闰年时差 1 天（2026-11-09 用户口径已否掉固定天数）。
    """
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def _disp_cid(c) -> str:
    """合同编号的**显示值**：未编号（contract_id == 项目名清理后）→「—」；CY-0001 → 1。

    必须在**生成数据时**就转好：statute_bars 的 ECharts 与 noscript 兜底表格共用同一份数据，
    两边不一致会看撞。
    转换规则本身只有一处实现（compute.disp_contract_no），这里是「未编号 → —」的包装。
    """
    cid = str(getattr(c, "contract_id", "") or "").strip()
    if cid == _safe_name(getattr(c, "name", "")):
        return "—"
    return disp_contract_no(cid)


def gen_dashboard_snapshot(led: Ledger, alerts: list[Alert],
                           mirror: list[MirrorState] | None = None,
                           today: date | None = None,
                           overdue_cids: set | None = None,
                           unpaid_map: dict | None = None,
                           status_map: dict | None = None) -> DashboardData:
    today = today or date.today()
    cfg = load_config()
    mirror = mirror or []
    data = DashboardData(generated_at=today.isoformat())
    disp = {c.contract_id: _disp_cid(c) for c in led.contracts}   # 编号显示值映射

    # 看板1 漏斗
    # 🚨 2026-11-09 用户口径：漏斗改成和台账同一个「履约状态」五态，
    # 不再用原来的「节点到期 + 催收动作层级」那套（L1~L4 现在是 0 条，
    # 而且两边都叫"正常履约"数字却不一样，业务方一定会问）。
    # 顺序按「越该管越靠前」排，和台账/队列的徽标顺序一致。
    _OVD_STAGES = ["逾期", "逾期预警", "质保金延期", "待审核", "正常履约"]
    if status_map is not None:
        for st in _OVD_STAGES:
            hit = [c for c in led.contracts
                   if status_map.get(str(getattr(c, "id", 0))) == st]
            if unpaid_map is not None:
                # 金额用与台账同一份未收（_unpaid_of 定义在本段之后，这里先取入参）
                amt = sum((Decimal(str(unpaid_map.get(str(getattr(c, "id", 0))) or "0"))
                           for c in hit), Decimal("0"))
            else:
                amt = sum((sum((n.amount for n in led.nodes_of(c.contract_id)), Decimal("0"))
                           for c in hit), Decimal("0"))
            data.funnel.append({"stage": st, "count": len(hit), "amount": _f(amt)})
    else:
        stages = ["正常履约", "逾期未动作", "L1 商务催收", "L2 行政施压", "L3 司法途径", "L4 资金变通"]
        for st in stages:
            cids = [c.contract_id for c in led.contracts
                    if _contract_stage(led, c.contract_id, today) == st]
            amt = sum((n.amount for c in led.contracts if c.contract_id in cids
                       for n in led.nodes_of(c.contract_id)), Decimal("0"))
            data.funnel.append({"stage": st, "count": len(cids), "amount": _f(amt)})
    # 动作台账计数（同筛选范围，与漏斗同口径）：前端说明文案按真实条数说，杜绝"0 条"假信号。
    #   total = 动作总数；effective = 已登记回执凭证（confirmed_by 非空）＝已计入 L1~L4 的事实。
    data.action_stats = {
        "total": len(led.actions),
        "effective": sum(1 for a in led.actions
                         if a.done_date and (a.confirmed_by or "").strip()),
    }

    # 看板1 今日 Alert 待办
    # 2026-10-28：**带上项目名称** —— 原来这列只有「116」「136」这种编号，认不出是哪份合同
    # （与时效图 Y 轴同一个问题）。名称在生成数据时一并给出，前端不反查。
    _name_of = {c.contract_id: (c.name or "") for c in led.contracts}
    data.alerts = [{"severity": "红" if a.severity == 3 else "黄" if a.severity == 2 else "蓝",
                    "kind": a.kind,
                    "kind_cn": _ALERT_KIND_CN.get(a.kind, a.kind),
                    "contract": disp.get(a.contract_id, a.contract_id),
                    "name": _name_of.get(a.contract_id, ""),
                    "message": a.message,
                    "suggested": a.suggested_action}
                   for a in sorted(alerts, key=lambda x: -x.severity)]

    # 看板2 时效
    st_cfg = cfg.get("statute", {})
    for c in sorted(led.contracts, key=lambda x: x.contract_id):
        if c.status == "CLOSED":
            continue
        # 2026-11-26：节点集合走 `effective_nodes`（有明细就排除「合同款」汇总）——
        # 原来这里用全部节点，拆过明细的合同会把汇总节点那份整额未付也算进来。
        overdue = [n for n in led.effective_nodes(c) if node_is_overdue(n, c, today)]
        if not overdue:
            continue
        base = min((d for d in (resolve_due_date(n, c) for n in overdue) if d is not None),
                   default=None)
        if base is None:
            continue
        # 2026-11-26：催收动作按**内部主键**取（`last_interrupt(编号)` 在双池同编号时
        # 会把另一份合同的时效中断算进来，起算日一错天数就错）。
        rem = statute_days_remaining(led.last_interrupt_ref(c), base, today,
                                     int(st_cfg.get("years", 3)))
        if rem is None:
            continue
        # 2026-10-29 用户口径：这张图**只画已经超过时效的**（rem<0），按超期时长分档，
        # 不再表达"即将超时"的预警含义；未超期的合同不进这张图（另有告警负责提前预警）。
        if rem >= 0:
            continue
        over = -rem                                    # 已超过 3 年诉讼时效的天数
        # 2026-11-28 用户口径（第四次修正）：横轴、标签、配色统一改成**扣除保修期 2 年后的
        # 逾期天数**。之前横轴是「距竣工日（不减两年）」，用户看 764 天会问「逾期时间没减
        # 两年吗」；现在 764 天应显示为「逾期 34 天」。自然年加法，不写死 730 天。
        # 没有竣工验收日的老数据无法扣两年，用 3 年时效超期天数兜底并标「时效已过」。
        _start = c.acceptance_date or base
        span = (today - _start).days if _start is not None else over
        if c.acceptance_date is not None:
            _settle = _plus_years(c.acceptance_date, 2)
            after_warranty = max(0, (today - _settle).days)
            label = f"逾期 {after_warranty} 天"
        else:
            _settle = _plus_years(base) if base else None
            after_warranty = over
            label = f"时效已过 {after_warranty} 天"
        tiers = st_cfg.get("overdue_tiers") or [180, 365]
        t1, t2 = int(tiers[0]), int(tiers[1])
        # 颜色按「扣掉 2 年后超期多久」分档：越红＝越快过诉讼时效。
        color = "yellow" if after_warranty <= t1 else ("orange" if after_warranty <= t2 else "red")
        data.statute_bars.append({
            # 2026-11-26：带上内部主键 —— 前端/接口用它去对合同的逾期状态与天数，
            # 不再靠编号反查（两池同编号会拿到另一份）。
            "ref": int(getattr(c, "id", 0) or 0),
            # days = 扣 2 年后的逾期天数（横轴/标签/配色都用它）
            "contract": _disp_cid(c), "days": after_warranty, "color": color, "label": label,
            # 2026-10-28 用户口径：图上只显示内部编号根本认不出是哪份合同 ——
            # 名字等信息**在生成数据时就一起带上**，前端直接渲染。
            # （原来前端靠 contractLabel 反查 CONTRACTS 建映射，映射一断就只剩编号，实测就是这样。）
            "name": c.name or "",
            "counterparty": c.counterparty or "",
            "amount": _f(c.amount),
            "unpaid": _f(sum((n.unpaid for n in overdue), Decimal("0"))),
            "zone": getattr(c, "zone", "") or "",
            "progress": c.progress or "",
            "acceptance_date": c.acceptance_date.isoformat() if c.acceptance_date else "",
            "due_date": base.isoformat() if base else "",
            # `distance_days` 只给 tooltip 里的「距竣工」辅助值；主数已是扣两年后的 overdue。
            # `settle_due` 统一取竣工验收 + 2 年；没有验收日的用应付款日 + 2 年兜底。
            "distance_days": span,
            "settle_due": _settle.isoformat() if _settle else "",
            "statute_over": after_warranty,
            "legal_over": over,
        })

    # 看板3 账龄 + 利息 + 回收率
    icfg = cfg.get("interest", {})
    interest_sum = Decimal("0")
    total_amt = Decimal("0")
    paid_amt = Decimal("0")
    # 2026-11-26：遍历「合同 → effective_nodes」而不是全量节点表 —— 原来 `led.contract(n.contract_id)`
    # 按**编号**找合同，两池同编号时会把 B 的竣工验收日拿来算 A 的账龄（本地 250 组，线上编号唯一
    # 暂不触发）；同时汇总节点「合同款」在有明细时不该再算一遍账龄。
    for c in led.contracts:
        for n in led.effective_nodes(c):
            total_amt += n.amount
            paid_amt += n.paid_amount
            _due = resolve_due_date(n, c)           # 无应付日时按项目现实进度兜底（仅用于"是否逾期"与利息）
            if node_is_overdue(n, c, today):
                rule = rule_from_config(icfg, c)
                if _due is not None:
                    interest_sum += compute_overdue_interest(n.unpaid, _due, today, rule)
                # ⚠️ 2026-10-16 用户新口径（**覆盖**当天早些时候"只认应付日、不拿验收日推算"的说法）：
                #   「账龄分布情况，**竣工验收报告时间就是账龄时间**，没有就天数不详。」
                #   → 账龄起算日直接复用 resolve_due_date：节点自带应付日优先（更精确），
                #     否则用合同上的竣工验收报告时间（acceptance_date，竣工类合同）；
                #     两者都没有 →「逾期·天数不详」，不替用户猜天数。
                #   （实测 2026-10-16：237 个节点仍是 0 个填应付日，但 59 份合同有验收日 →
                #     这些合同的逾期金额按验收日起算落进真实天数档。金额一分不少，合计仍＝「逾期未付」。）
                b = (aging_bucket(max(0, (today - _due).days)) if _due is not None else AGING_UNKNOWN)
                data.aging[b] = data.aging.get(b, 0.0) + _f(n.unpaid)
    # 固定桶顺序（含「天数不详」），前端图表与接口都用这个顺序，避免忽左忽右
    data.aging = {k: data.aging[k] for k in AGING_ORDER if k in data.aging}
    # 逾期未付（2026-10-16 用户口径修正）：与首页 /api/overview 的「逾期未付」**同一口径** ——
    #   有 ≥1 个逾期节点的合同 → 该合同**全部**节点的未付之和（含尚未到期的节点）。
    #   修正前网页驾驶舱把这一格写成「逾期未付」、填的却是「全部未回款」（83,044,918.54），
    #   与首页的 18,263,673.49 打对不上 —— 同一个说法两个数，用户报的就是这个。
    #   注意与「未回款」（recovery.unpaid = 全部节点未付，不分逾期）是两个不同指标，别混用。
    # 2026-11-05：逾期口径改由调用方（server 的 _overdue_status 状态机）传入，保证
    # 「台账逾期状态列」和「驾驶舱逾期未付」永远是同一批合同。
    # 没传（例如命令行单独跑驾驶舱）才回退到老的节点到期日判法。
    if overdue_cids is not None:
        od_cids = set(overdue_cids)
    else:
        # 2026-11-25：这里原来收的是**编号**，而下面比对用的是 `str(c.id)` —— 命令行单独跑
        # 驾驶舱时永远匹配不上，逾期恒为 0。现在与 server 传入的口径一致，都收主键。
        od_cids = {str(int(getattr(c, "id", 0) or 0)) for c in led.contracts
                   if any(node_is_overdue(n, c, today) for n in _nodes_of(led, c))}

    # 2026-11-02 用户口径（原话：「欠款什么的就是以晨越合同金额为准」）：
    # 未回款 / 逾期未付一律以**晨越合同金额**为基数，不再用节点金额合计 -
    # （节点金额合计只统计登记过的节点，合同里没有对应节点的钱会漏掉）。
    # 与 contract_brief 的 unpaid 同一套口径，避免驾驶舱和台账两个数。
    def _cy(c) -> Decimal:
        try:
            return Decimal(str(getattr(c, "amount_cy", "") or "0").replace(",", "").strip() or "0")
        except Exception:
            return Decimal("0")

    # 2026-11-25：`_paid_by_cid`（按编号累加已收）和 `_amt` 随 `_unpaid_of` 收口一并删除 ——
    # 换成 `contract_money(c, _nodes_of(led, c))`。留着的旧实现是按编号归户的，
    # 两池同编号会把两份合同的已收加在一起。

    def _unpaid_of(c) -> Decimal:
        # 🚨 2026-11-09：调用方（server）传了 unpaid_map 就直接用它 ——
        # 那份数就是 /api/contracts 的 contract_brief.unpaid（含"界面新增节点叠加"逻辑）。
        # 驾驶舱自己算会与台账产生偏差（实测首页 8.54M vs 驾驶舱 10.51M，差 200 万）。
        if unpaid_map is not None:
            # 2026-11-13：按内部主键取。编号可重复，按编号会让两条同号合同互相覆盖
            # （实测驾驶舱逾期未付因此多算 900,944.82）。
            v = unpaid_map.get(str(getattr(c, "id", 0)))
            if v is not None:
                return Decimal(str(v))
        # 兜底（命令行单独跑驾驶舱、没传 map 时）
        # 2026-11-25 收口：调 `ledger.contract_money`，与台账 / 文书同一实现。
        # 原来这里自己算一份（且按编号取节点，两池同编号会翻倍），已是三处口径之一。
        return contract_money(c, _nodes_of(led, c))["unpaid"]

    _cy_total = sum((_cy(c) for c in led.contracts if _cy(c) > 0), Decimal("0"))
    _cy_unpaid = sum((_unpaid_of(c) for c in led.contracts), Decimal("0"))
    # 2026-11-13：od_cids 现在是内部 id 集合（编号可重复，不能用来判定归属）
    od_unpaid = sum((_unpaid_of(c) for c in led.contracts
                     if str(getattr(c, "id", 0)) in od_cids), Decimal("0"))

    data.interest_total = _f(interest_sum)
    data.recovery = {"paid": _f(paid_amt), "unpaid": _f(_cy_unpaid),
                     "overdue_unpaid": _f(od_unpaid), "overdue_contracts": len(od_cids),
                     "cy_total": _f(_cy_total)}

    # 看板4 系统运行（原「看板4 证据完整度台」已按用户口径整体删除，不再扫合同档案目录）
    # ⚠️ 2026-10-16 用户口径：脱敏 / 数据分级路由 / S3 闸门已整体删除 —— 看板不再有
    #    s3_gate / s3_outbound / blocked_external_s3 这些指标，只留 Provider 健康与调用量。
    try:
        from probe_providers import load_health
        health = load_health()
    except Exception:
        health = {}
    # 调用量直接从审计文件读（分级路由中间件 model_router 已随「拦截/脱敏」一并删除）
    calls = tokens_in = tokens_out = 0
    audit = ROOT / "备份" / "router_audit.jsonl"
    if audit.exists():
        for line in audit.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            calls += 1
            tokens_in += r.get("tokens_in", 0) or 0
            tokens_out += r.get("tokens_out", 0) or 0
    data.system = {"health": health,
                   "router": {"calls": calls, "tokens_in": tokens_in, "tokens_out": tokens_out}}
    ms = [m.status for m in mirror]
    data.mirror = {"total": len(ms), "synced": ms.count("SYNCED"),
                   "local_only": ms.count("LOCAL_ONLY"), "diverged": ms.count("DIVERGED")}
    return data


snapshot = gen_dashboard_snapshot   # 别名（设计 §8.5 命名）


# ---------------------------------------------------------------- HTML 渲染
HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>合同管理与催收驾驶舱</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>
 body{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:0;background:#f4f6fa;color:#22303f}
 header{background:#1f3a5f;color:#fff;padding:14px 24px;display:flex;justify-content:space-between;align-items:center}
 header h1{font-size:20px;margin:0}
 .wrap{max-width:1280px;margin:0 auto;padding:16px}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:14px}
 .card{background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.08);padding:14px 16px}
 .card h2{font-size:15px;margin:0 0 8px;color:#1f3a5f;border-left:4px solid #2f6fed;padding-left:8px}
 .chart{width:100%;height:300px}
 table{border-collapse:collapse;width:100%;font-size:12.5px;margin-top:6px}
 th,td{border:1px solid #e3e8ef;padding:4px 8px;text-align:left}
 th{background:#eef3fb}
 .tag-red{color:#d43f3a;font-weight:bold}.tag-yellow{color:#d9822b;font-weight:bold}
 .ok{color:#2e9e5b}.bad{color:#d43f3a}
 .kpi{display:flex;gap:10px;flex-wrap:wrap}
 .kpi div{flex:1;min-width:110px;background:#eef3fb;border-radius:8px;padding:8px 12px;text-align:center}
 .kpi b{display:block;font-size:20px;color:#1f3a5f}
 .alert-item{padding:6px 10px;border-radius:6px;margin:4px 0;font-size:13px;background:#f7f9fc}
 .sev3{border-left:4px solid #d43f3a}.sev2{border-left:4px solid #d9822b}.sev1{border-left:4px solid #2f6fed}
 footer{text-align:center;color:#8896a6;font-size:12px;padding:14px}
</style>
</head>
<body>
<header><h1>合同管理与催收驾驶舱</h1>
<div>快照日期：$generated_at ｜ 数据源：台账三表（CQRS 只读投影）｜ 刷新=重跑巡检</div></header>
<div class="wrap">

<section class="card" style="margin-bottom:14px">
<h2>看板1 · 催收作战台</h2>
<div class="grid">
 <div><div id="funnel" class="chart"></div></div>
 <div><h3 style="font-size:13px;color:#5a6b7d">今日 Alert 待办清单（$alert_count 条）</h3>
 $alert_list
 </div>
</div>
</section>

<div class="grid">
<section class="card"><h2>看板2 · 时效守护台</h2><div id="statute" class="chart"></div>
<noscript><table><tr><th>合同</th><th>逾期天数（已扣 2 年）</th></tr>$statute_rows</table></noscript></section>

<section class="card"><h2>看板3 · 回款与利息台</h2><div id="aging" class="chart" style="height:190px"></div>
<div class="kpi" style="margin-top:6px">
 <div><b>¥$interest_total</b>逾期利息累计(重算)</div>
 <div><b>¥$paid_amt</b>已回款</div>
 <div><b style="color:#dc2626">¥$unpaid_amt</b>未回款</div>
</div></section>
</div>

<section class="card"><h2>看板4 · 系统运行台</h2>
<table>
<tr><th>Provider</th><th>状态</th><th>延迟</th></tr>$health_rows
</table>
<div class="kpi" style="margin-top:8px">
 <div><b>$router_calls</b>模型调用</div>
 <div><b>$tokens_total</b>token 用量</div>
 <div><b>$mirror_synced/$mirror_total</b>镜像已同步</div>
</div></section>

</div>
<footer>看板数字与台账同源（不经 LLM）｜ ECharts CDN 不可用时上方表格兜底</footer>
<script>
const DATA = $data_json;
function el(id){return document.getElementById(id)}
if(window.echarts){
 const f=echarts.init(el('funnel'));
 f.setOption({tooltip:{trigger:'axis'},title:{text:'四层阶段漏斗（合同数 × 金额）',textStyle:{fontSize:13}},
  legend:{bottom:0},xAxis:{type:'category',data:DATA.funnel.map(x=>x.stage),axisLabel:{fontSize:11}},
  yAxis:[{type:'value',name:'合同数'},{type:'value',name:'金额(元)'}],
  series:[{type:'bar',name:'合同数',data:DATA.funnel.map(x=>x.count),itemStyle:{color:'#2f6fed'}},
          {type:'line',name:'涉及金额',yAxisIndex:1,data:DATA.funnel.map(x=>x.amount),itemStyle:{color:'#d9822b'}}]});
 const s=echarts.init(el('statute'));
 s.setOption({title:{text:'诉讼时效已过（逾期天数已扣 2 年）',textStyle:{fontSize:13}},
  tooltip:{},grid:{left:130},
  xAxis:{type:'value',name:'逾期天数'},
  yAxis:{type:'category',data:DATA.statute_bars.map(x=>x.contract)},
  series:[{type:'bar',data:DATA.statute_bars.map(x=>({value:x.days,itemStyle:{color:x.color}})),label:{show:true,position:'right',formatter:p=>DATA.statute_bars[p.dataIndex].label}}]});
 const a=echarts.init(el('aging'));
 a.setOption({title:{text:'账龄分布（未付金额）',textStyle:{fontSize:13}},tooltip:{},
  xAxis:{type:'category',data:Object.keys(DATA.aging)},yAxis:{type:'value'},
  series:[{type:'bar',data:Object.values(DATA.aging),itemStyle:{color:'#2f6fed'},label:{show:true,position:'top'}}]});
 window.addEventListener('resize',()=>[f,s,a].forEach(c=>c.resize()));
}
</script>
</body>
</html>
"""


def render_dashboard(data: DashboardData, out: Path) -> None:
    from html import escape
    from string import Template

    alert_items = "\n".join(
        f'<div class="alert-item sev{a["severity"] == "红" and 3 or a["severity"] == "黄" and 2 or 1}">'
        f'<b class="tag-{"red" if a["severity"] == "红" else "yellow" if a["severity"] == "黄" else ""}">[{a["severity"]}]</b> '
        f'{escape(a["kind"])} · {escape(a["contract"])} —— {escape(a["message"])}'
        f'<br><span style="color:#8896a6">→ {escape(a["suggested"])}</span></div>'
        for a in data.alerts) or '<div class="alert-item">今日无 Alert</div>'

    statute_rows = "".join(f"<tr><td>{escape(b['contract'])}</td><td>{escape(b.get('label', b['days']))}</td></tr>"
                           for b in data.statute_bars)
    health_rows = "".join(
        f"<tr><td>{escape(name)}</td>"
        f"<td class=\"{'ok' if h.get('status') == 'UP' else 'bad'}\">{escape(h.get('status', '未知'))}</td>"
        f"<td>{h.get('latency_ms') or '-'}</td></tr>"
        for name, h in data.system.get("health", {}).items()) or \
        '<tr><td colspan="3">暂无探测记录（providers 未启用或未配置端点）</td></tr>'

    r = data.system.get("router", {})
    payload = {
        "funnel": data.funnel, "statute_bars": data.statute_bars,
        "aging": data.aging,
    }
    html = Template(HTML_TMPL).safe_substitute(
        generated_at=escape(data.generated_at),
        alert_count=len(data.alerts), alert_list=alert_items,
        statute_rows=statute_rows, health_rows=health_rows,
        interest_total=f"{data.interest_total:,.2f}",
        paid_amt=f"{data.recovery.get('paid', 0):,.2f}",
        unpaid_amt=f"{data.recovery.get('unpaid', 0):,.2f}",
        router_calls=r.get("calls", 0),
        tokens_total=r.get("tokens_in", 0) + r.get("tokens_out", 0),
        mirror_synced=data.mirror.get("synced", 0),
        mirror_total=data.mirror.get("total", 0),
        data_json=json.dumps(payload, ensure_ascii=False),
    )
    out = Path(out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(exist_ok=True)
    out.write_text(html, encoding="utf-8")


if __name__ == "__main__":
    import argparse
    from ledger import load_ledger, write_pending_alerts
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", type=date.fromisoformat, default=date.today())
    ap.add_argument("--out", default="dashboard/index.html")
    args = ap.parse_args()
    led = load_ledger()
    alerts = []
    try:
        from patrol import run_daily_check
        from config_loader import load_config
        alerts = run_daily_check(led, args.today, load_config())
    except Exception:
        pass
    data = gen_dashboard_snapshot(led, alerts, today=args.today)
    out = render_dashboard(data, Path(args.out))
    print(f"驾驶舱已生成: {(ROOT / args.out).resolve()}")
