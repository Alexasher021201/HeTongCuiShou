# -*- coding: utf-8 -*-
"""compute.py —— 利息(Decimal)/时效/账龄等确定性计算（设计 §8.1）。
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from ledger import ActionRecord


@dataclass
class InterestRule:
    kind: str                      # CONTRACT_RATE | DAILY_5_PER_10000 | LPR_1Y_MARKUP
    rate: Decimal = Decimal("0")   # 年利率（%）CONTRACT_RATE 用
    lpr_markup: Decimal | None = None
    lpr_1y: Decimal = Decimal("3.00")   # 年利率（%）
    day_base: int = 360


def disp_contract_no(cid: str) -> str:
    """台账编号 → **显示编号**：`CY-0007` → `007`（去前缀，不足 3 位补零）。

    用户口径（2026-10-15 / 2026-11-27）：界面上合同编号一律显示成这个数字；
    2026-11-27 补一条 —— 「档案编号不填直接提交应该是 001 而不是 cy001」，
    所以自动编号 3 位起（001/002/…/999/1000 自然进位），不再显示成裸 `7`。
    全部口径只有这一处实现，调用方：`server._fill`（对外文书正文的「合同编号」）、
    `generate_dashboard._disp_cid`（看板）与前端 `web/app.js` 的 `dispCid()`
    （必须与此函数完全同规则）。

    解析不出 `CY-纯数字` 的（人工编号 `HT-2026-001`、历史兜底 `CY-R0007`）**原样返回**，不猜。
    ⚠️ 只用于展示，绝不能拿它当台账主键 / 目录名 / 外键。
    """
    m = re.fullmatch(r"CY-0*(\d+)", str(cid or "").strip())
    return f"{int(m.group(1)):03d}" if m else str(cid or "").strip()


def disp_node_no(nid: str) -> str:
    """节点编号 → **显示编号**：`CY-0007-02` → `007-02`；`009#12-01` → `009-01`。

    **`#<合同id>` 是内部键，一律不对外露**（2026-11-28 用户口径）。存储层仍是
    `<合同编号>#<合同id>-<序号>`：同池真出现两份同编号合同时，靠合同 id 保证
    节点不同名（见 `server._normalize_node_ids`）；但这是"能不能定位"的问题，
    不是"给人看什么"的问题，所以显示层统一切掉。

    同池同号的两份合同，节点显示会一样 —— 靠项目名与所在合同行区分，
    写操作永远走 `contract_ref`，不会改错行。真需要纯靠编号区分时再加序号后缀。

    用于告警文案与错误提示（`web/app.js` 的 `dispNodeId()` 与此同规则）。
    台账字段里仍存原始节点编号，只有给人看的文本才转。
    """
    s = str(nid or "").strip()
    m = re.fullmatch(r"(.+)#\d+-(\d+)", s)          # 合同编号里可能带 `-`，只按 `#` 切
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.fullmatch(r"CY-0*(\d+)-(\d+)", s, re.I)
    return f"{int(m.group(1)):03d}-{m.group(2)}" if m else s


def rule_from_config(cfg_interest: dict, contract) -> InterestRule:
    """按合同约定 + 配置生成利率规则。

    ⚠️ 2026-10-15 用户口径：**暂不计利息**（`interest.enabled: false`）——
    此时一律返回 DISABLED 规则，`compute_overdue_interest` 恒为 0，全系统（KPI / 驾驶舱 /
    合同明细 / 文书里的「利息累计·本息合计」）一致为 0，不再出现半套利息。
    要恢复计息：把 config.yaml 的 interest.enabled 改回 true 即可（规则参数都还在）。"""
    if str(cfg_interest.get("enabled", True)).strip().lower() in ("false", "0", "no", "off"):
        return InterestRule("DISABLED")
    kind = (contract.interest_clause or "").strip() or (cfg_interest.get("org_default") or "daily_5_per_10000")
    if kind in ("CONTRACT_RATE", "contract_rate"):
        return InterestRule("CONTRACT_RATE", rate=Decimal(str(cfg_interest.get("contract_rate_pct", 8))), day_base=int(cfg_interest.get("day_base", 360)))
    if kind in ("LPR_1Y_MARKUP", "lpr_1y_markup"):
        mk = cfg_interest.get("lpr_markup_range", [0.30, 0.50])
        return InterestRule("LPR_1Y_MARKUP", lpr_markup=Decimal(str(mk[0])),
                            lpr_1y=Decimal(str(cfg_interest.get("lpr_1y", 3.0))), day_base=int(cfg_interest.get("day_base", 360)))
    return InterestRule("DAILY_5_PER_10000", day_base=int(cfg_interest.get("day_base", 360)))


def compute_overdue_interest(principal: Decimal, start: date, end: date,
                             rule: InterestRule) -> Decimal:
    """简单利息，全程 Decimal，精度 2 位；end<start 返回 0；DISABLED（暂不计息）恒返回 0。"""
    if rule.kind == "DISABLED":                 # 2026-10-15 用户口径：暂不计利息
        return Decimal("0")
    if end <= start or principal <= 0:
        return Decimal("0")
    days = (end - start).days
    if rule.kind == "DAILY_5_PER_10000":
        daily = Decimal("0.0005")
    elif rule.kind == "CONTRACT_RATE":
        daily = (rule.rate / Decimal(100)) / Decimal(rule.day_base)
    elif rule.kind == "LPR_1Y_MARKUP":
        annual = rule.lpr_1y + (rule.lpr_markup or Decimal("0.30"))
        daily = (annual / Decimal(100)) / Decimal(rule.day_base)
    else:
        raise ValueError(f"未知利率规则: {rule.kind}")
    return (principal * daily * days).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def statute_days_remaining(last_interrupt: ActionRecord | None, base_date: date | None,
                           today: date, years: int = 3) -> int | None:
    """last_interrupt=None 时以 base_date（权利受损日=应付款日）起算；
    有中断记录则自最近一次中断 done_date 起算。两者皆无返回 None。"""
    if last_interrupt is not None:
        start = last_interrupt.done_date
    elif base_date is not None:
        start = base_date
    else:
        return None
    deadline = start.replace(year=start.year + years) if not (start.month == 2 and start.day == 29) else start.replace(year=start.year + years, day=28)
    return (deadline - today).days


def next_refresh_due(actions: list[ActionRecord], today: date,
                     interval_days: int = 90) -> date | None:
    """下次中断动作建议日：最近一次有效中断日 + interval；无中断返回 None。"""
    eff = [a for a in actions if a.interrupt_effective]
    if not eff:
        return None
    last = max(a.done_date for a in eff)
    return last + timedelta(days=interval_days)


# 账龄桶（用户 2026-10-15 口径）：竣工了没结清就算逾期；**不知道逾期多久也要有去处**。
# 源表里大量合同有进度、没竣工验收日 → 判得出「已逾期」但算不出天数，以前这笔钱在账龄分布里
# 直接消失（逾期 1826 万 vs 账龄 754 万，差 1072 万），看起来像漏账。现在单列一个桶，
# 账龄合计与逾期未付合计对得上。
# ⚠️ 2026-10-19 第三十三轮（用户口径）：档位由 7 档（1-30/31-60/61-90/91-180/181-365/365+/不详）
#    合并为 **4 档**（1-180天 / 181-365天 / 365天以上 / 不详）—— 用户原话「1-180天 181-365天
#    365天以上 不详，四个列就行」。BUCKET 边界（180/365）不变，只改**分档粒度**；
#    账龄合计与逾期未付合计仍然对得上（合并只是把相邻档相加，不改金额）。
AGING_UNKNOWN = "逾期·天数不详"
AGING_ORDER = ["1-180天", "181-365天", "365天以上", AGING_UNKNOWN]


def aging_bucket(overdue_days: int) -> str:
    for edge, label in ((180, "1-180天"), (365, "181-365天")):
        if overdue_days <= edge:
            return label
    return "365天以上"


def amount_band(amount: Decimal) -> str:
    """金额区间档（如「100-500万」）。

    ⚠️ 2026-10-16：原「脱敏器 sanitize.py」已删除（用户口径：自建云服务器运维，不做脱敏），
    本函数**当前没有调用方**，保留仅为历史参考；要用再从调用点接回来。
    """
    a = float(amount)
    for edge, label in ((100000, "10万以下"), (500000, "10-50万"),
                        (1000000, "50-100万"), (5000000, "100-500万")):
        if a < edge:
            return label
    return "500万以上"
