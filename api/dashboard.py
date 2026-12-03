# -*- coding: utf-8 -*-
"""驾驶舱 / 首页 KPI / 催收队列 / 告警四出口（2026-12-03 第 2 步·第三批）

这一簇全是**只读统计**，所以敢放在一起：

    api_overview / api_dashboard        首页 4 个 KPI、驾驶舱 4 张图
    api_dashboard_export                导出看板 xlsx（唯一非 JSON 输出）
    api_collection_queue / _pool_queue  催收队列（两池口径）
    api_collection_rebuild              重建队列快照（超管）
    alerts_live / alerts_dicts / _alert_groups   **告警的唯一计算出口**

⚠️ 告警四出口是铁律（见开发约定 24）：`overview.kpis.alerts` / `overview.d.alerts` /
`/api/alerts` / `dashboard.alerts` 必须**逐字相等**。搬走之后这四个调用点分别落在
`server.py`（overview 的入口在 handler）、本模块、以及 dashboard —— 改这里任何一处，
都要重新跑四出口对账，别只看一个接口返回多少。

搬迁原则：原语句逐字搬，未改口径。
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import attach_store
import auth
import company_requests as CQ
import config_loader
import generate_dashboard
import ledger as L
import notices as N
import repo
import repo_db
import users as U
import xlsx_writer
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.contracts import _overdue_status, _row_sort_key, contract_brief
from api.nodes import _load_pool          # 读单池完整台账（两池口径见 _ledger_for_scope）

from api_base import (NODE_ATTACH_COL, POOL_DIR, ROOT, _POOL_KEY_RE, _UNIT_SCALES, _alias_hit,
                      _attach_safe_name, _contract_ref_of, _contract_row_for_write,
                      _current_company_id, _date_norm, _db_pool_rows, _dec_or_zero,
                      _default_company_id, _ensure_contract_visible, _ensure_ledger_files,
                      _ensure_pool_files, _ext_col_keys, _guard_contract_write, _is_retention,
                      _key_aliases, _ledger_denied, _load_all, _load_pool, _norm_pool,
                      _num_norm, _pool_dir, _pool_of_dir, _pools_for, _read_csv_dicts,
                      _ref_int, _strip_num_symbols, _vis_cache, _vis_pair, _visible_cids,
                      _visible_refs)

# 用户拍板：两个池（润达池 / 晨越池）字段结构完全一致；首页 KPI / 驾驶舱 / 巡检统计
# 默认「合算」= 两池合并，可切「台账」/「主表」单独看。scope 三态：all / ledger / main。
SCOPE_ALL = "all"
SCOPE_LEDGER = "ledger"
SCOPE_MAIN = "main"


def _norm_scope(scope) -> str:
    s = str(scope or "").strip() or SCOPE_ALL
    return s if s in (SCOPE_ALL, SCOPE_LEDGER, SCOPE_MAIN) else SCOPE_ALL


# 2026-11-16：两池合并规则收敛到 `ledger.merge_ledgers()`（patrol 里那份同名实现已改为引用它）。
_merge_ledgers = L.merge_ledgers


def _ledger_for_scope(scope: str) -> "L.Ledger":
    """按统计口径取台账：`all` 合算（两池合并）/ `ledger` 润达池 / `main` 晨越池。

    晨越池为空或缺表时合并退化为只润达池 —— 不因第二池缺失把整站读接口打崩。"""
    s = _norm_scope(scope)
    if s == SCOPE_LEDGER:
        _ensure_ledger_files()
        return L.load_ledger()
    if s == SCOPE_MAIN:
        return _load_pool()
    _ensure_ledger_files()
    led = L.load_ledger()
    try:
        pool = _load_pool()
    except Exception:
        pool = L.Ledger()
    return _merge_ledgers(led, pool)


def contract_overdue(led, c, today):
    """合同级「逾期状态 + 逾期天数」的**唯一入口**（2026-11-26 收口）。

    返回 `(状态, 说明, 逾期天数, 未付, 未收基数)`；天数含义见 `_overdue_status`：
      · 逾期 / 质保金延期 → 应清之日（竣工验收日 + 2 自然年）至今天，也就是"时效届满后过了多少天"；
      · 逾期预警        → 竣工验收日至今天（未满两年，正常展示）；
      · 其余            → None。

    为什么要有这一层：2026-10-16 先做了节点级天数（竣工日至今），11-05 才加合同级状态机，
    但只接进了 `contract_brief` 一条链 —— 文书、待办、时效图各算各的，同一份合同出现
    32 天和 762 天两个数。以后任何地方要显示「逾期几天」，一律调这里，禁止自己遍历节点。

    ⚠️ 节点集合走 `effective_nodes`（排除「合同款」汇总节点，否则拆过节点后 5% 质保金规则会失效）；
       金额走 `contract_money` 且必须传**全部节点**（它内部要认导入侧已收）。
    """
    try:
        _ref = int(getattr(c, "id", 0) or 0)
    except (TypeError, ValueError):
        _ref = 0
    nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(getattr(c, "contract_id", ""))
    money = L.contract_money(c, nodes)
    st, reason, days = _overdue_status(c, led.effective_nodes(c),
                                       money["unpaid"], money["base"], today)
    return st, reason, days, money["unpaid"], money["base"]


def api_overview(q: dict | None = None) -> dict:
    """首页态势（2026-10-20 双池口径）：`?scope=all|ledger|main`，默认 `all`（两池合算）。

    契约列表按 scope 返回该口径下的合同；KPI / 利息 / 预警同口径。"""
    # 🚨 2026-11-06 权限收口：这个接口原来对任何登录账号都返回全量 KPI 与合同清单
    # （片区经理也能看到全公司 261 条的逾期额、未收合计）。
    # 现在与 /api/contracts 同源：先判池，再按身份过滤行。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    scope = _norm_scope((q or {}).get("scope"))
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    _vis = _visible_cids()
    if _vis is not None:
        # 2026-11-20：统一走 _clip_ledger —— 子表按主键裁，别再在这里手写第二份口径
        led = _clip_ledger(led, _vis)
    today = date.today()
    # 2026-10-29：首列显示的是源表序号 → 就按序号排（原来按文件顺序，序号看着跳来跳去）
    contracts = [contract_brief(led, cfg, c, today)
                 for c in sorted(led.contracts, key=_row_sort_key)]
    # 2026-11-27：告警只算一次（`alerts_live`，实时），**对象**给驾驶舱、**dict** 给 JSON。
    # 原来这里读快照、驾驶舱内部再跑一次实时，两个数能差一个巡检周期（188 vs 225）。
    _alerts_obj = alerts_live(scope, led)
    alerts = [a.to_dict() for a in _alerts_obj]
    from generate_dashboard import gen_dashboard_snapshot
    mirror = L.load_mirror_state()
    # 2026-11-10 移除：这里原来误插了一段给驾驶舱用的 `sub` 过滤（sub 在 overview 未定义），
    # 超管因为 _vis=None 不触发，非超管一进首页就 500。行过滤已在上面用 led 做过。
    # 2026-11-05 用户口径：逾期按新状态机（规范状态 + 竣工满两年 + 未付比例）判，
    # 不再是「任一节点到期未付」。驾驶舱传同一批合同，两个页面不会各说各话。
    # 2026-11-13：这里原来全部按**编号**做 key。编号允许重复（源表就有两组），实测两处错：
    #   ① `len(_od_ids)` 按编号去重 → 首页逾期显示 19，实际是 20 行（CY-JL-2020-009 两行都逾期）；
    #   ② `unpaid_map` 同编号后者覆盖前者 → 驾驶舱逾期未付 9,443,588.77，
    #      而逐行求和是 8,542,643.95，多算 900,944.82（= 3,200,944.82 − 2,300,000.00）。
    # 统计层一律改用内部主键 id（与 contract_brief / 节点归属同一口径）。
    _od_refs = {str(x.get("id") or "") for x in contracts if x.get("overdue_status") == "逾期"}
    # 2026-11-27：驾驶舱吃的是**上面那一份** alerts（同一对象），不在本函数里再跑一遍巡检 ——
    # 否则 overview.kpis.alerts 与 d.alerts 又变成两次计算，跟快照/实时那对矛盾一个性质。
    dash = gen_dashboard_snapshot(led, _alerts_obj, mirror, today,
                                  overdue_cids=_od_refs,
                                  unpaid_map={str(x.get("id") or ""): x["unpaid"] for x in contracts})
    # 🚨 2026-11-14 统一口径（用户点名）：逾期金额与逾期份数**只由 dashboard 算一次**，这里消费它的结果。
    # 原来这里又遍历 contracts 自己 sum 一遍，等于两套算法 —— 11-13 就因为两处不同源，
    # 驾驶舱算出 9,443,588.77、逐行求和是 8,542,643.95，多算 900,944.82。
    # 现在 `recovery.overdue_unpaid` / `overdue_contracts` 是唯一真相
    # （见 generate_dashboard.py 里 od_unpaid 的算法），首页不再自算。
    # `_f()` 已 quantize 到 2 位，转 Decimal(str(...)) 不会引入浮点尾差。
    _rec = dash.recovery or {}
    od_amount = Decimal(str(_rec.get("overdue_unpaid") or "0"))
    od_count = int(_rec.get("overdue_contracts") or 0)
    return {"date": today.isoformat(),
            "scope": scope,
            "kpis": {"contracts": len(contracts),
                     # 2026-11-14：逾期份数也改成取 dashboard 的口径（见上方 od_count 注释）
                     "overdue": od_count,
                     # 预警单独给一个数，首页可以并列显示（不混进「逾期」）
                     "overdue_warning": sum(1 for x in contracts
                                            if x.get("overdue_status") == "逾期预警"),
            # 2026-11-26：原字段名 `overdue_amount` 与 contract_brief 里的**节点级**同名字段
            # 撞名（一个是合同级、一个是节点级，实测差 3,160 万）。这里改名成与 dashboard
            # `recovery.overdue_unpaid` 同源同义，彻底消除"同名不同义"。
            "overdue_unpaid": f"{od_amount:.2f}",
            "interest_total": f"{Decimal(dash.interest_total):.2f}",
                     # 2026-10-15 用户口径：暂不计利息 —— 前端据此把 KPI 标成「未计息」
                     "interest_enabled": str((cfg.get("interest") or {}).get("enabled", True)
                                             ).strip().lower() not in ("false", "0", "no", "off"),
                     "alerts": len(alerts),
                     "red_alerts": sum(1 for a in alerts if a["severity"] == 3)},
            "contracts": contracts, "alerts": alerts}


def _live_alerts(led, cfg, today):
    from patrol import run_daily_check
    return run_daily_check(led, today, cfg)


_alerts_cache = threading.local()   # 请求级告警缓存（与 _vis_cache 同生命周期，见 _auth_boot）


def alerts_live(scope=None, led=None):
    """**告警的唯一出口**（2026-11-27 铁律 25：一个事实 = 一个函数 = 一个出口）。

    对外出数字的地方（`/api/alerts`、`overview.kpis.alerts`、AI 问答、驾驶舱）**只准调这里**，
    一律实时跑 `patrol.run_daily_check` 现算。`台账/alerts_pending.json` 降级为**巡检审计产物**，
    不再参与任何页面/AI 数字 —— 那是上次巡检的冻结值，跨一天就会让用户拿过期名单去催收。

    为什么必须收成一个函数：11-26 实测快照 **188** vs 实时 **225**，同一个「预警」两个数；
    11-27 线上三处**恰好都是 225** 只是因为当天巡检刚刷新过快照，是假象（本地快照文件缺失时
    `_alerts()` 直接返回 0，而实时非 0）。两个源不断在"偶然相等 / 突然分叉"之间跳。

    两个入参都只为省一次重复取数，不改变口径：
      · `scope` —— 与调用方同口径（`all` / `ledger` / `main`），默认 `all`；
      · `led`   —— 调用方**已按身份裁好**的两池台账（AI 问答走这条），直接用，不再裁第二遍。
    请求内只算一次：缓存键 = 口径 + 角色 + 片区 + 企业，请求开始由 `_auth_boot` 清空。
    """
    scope = _norm_scope(scope)
    s = repo.current_session()
    _key = (scope, str(s.role), tuple(sorted(str(z) for z in (s.zones or ()))),
            str(getattr(s, "company_id", "") or ""))
    _hit = getattr(_alerts_cache, "v", None)
    if _hit and _hit[0] == _key:
        return _hit[1]
    cfg = config_loader.load_config(ROOT)
    if led is None:
        led = _ledger_for_scope(scope)
        _vis = _visible_cids()
        if _vis is not None:
            led = _clip_ledger(led, _vis)      # 权限同源：与 overview / contracts 同一套裁剪
    alerts = _live_alerts(led, cfg, date.today())
    _alerts_cache.v = (_key, alerts)
    return alerts


def alerts_dicts(scope=None, led=None):
    """JSON 出口的唯一序列化点：`alerts_live` 的 Alert 对象 → 与旧快照同形状的 dict。

    只是序列化，不重算（算的只有 `alerts_live` 一处）。分开的理由：驾驶舱
    `gen_dashboard_snapshot` 要对象（按 `a.severity` 排序分色），接口/AI 要 dict
    （AI 直接 `a.get("severity")`，历史上就这么读的，别为统一把它改成属性访问）。
    """
    return [a.to_dict() for a in alerts_live(scope, led)]


_UNSET = object()          # 区分「没传」与「传了 None（全可见）」


def _sub_visible(row, vis, refs) -> bool:
    """子表行（node / action）能不能给当前身份看 —— 全系统只此一处判据。

    正常行按 `contract_ref`（＝`contract.id`）判：编号在两池/跨企业都会重复，
    拿编号判就是越权的入口（2026-11-20 实测 A 企业片区经理看到 B 企业 3 条动作）；
    只有没有 ref 的老行才回落编号。

    2026-11-25：判据搬到 `repo.sub_visible`，这里只做转调。原来 `repo._apply_scope`
    与这里各写一份同一规则，两处都改过一次才修全（越权事故的补丁打了两个地方）。
    """
    return repo.sub_visible(row, refs, vis)


def _clip_ledger(led, vis=None, refs=_UNSET):
    """按可见集合裁剪 Ledger（vis=None = 全可见，原样返回）。

    2026-11-10：AI 助手 / 巡检等地方原来直接吃**全量**台账，片区经理一问就能拿到
    别家片区的合同号、名称、金额。统一在这里裁，别每个接口各写一份。

    2026-11-20：**子表按合同主键裁，不按编号**。原实现拿 `r.contract_id in vis` 判
    receivables / actions，两池/跨企业同编号时把别人的节点与催收流水留了下来
    （实测：A 企业片区经理看到 B 企业同编号合同的 3 条动作）。
    `refs` 默认取 `_visible_refs()`（同一请求内已缓存），调用方一般不用传。
    """
    if vis is None:
        return led
    if refs is _UNSET:
        refs = _visible_refs()

    def _ok_contract(c) -> bool:
        if str(c.contract_id) not in vis:
            return False
        if refs is None:                     # 全可见（理论上不会走到这里）
            return True
        try:
            rid = int(getattr(c, "id", 0) or 0)
        except (TypeError, ValueError):
            rid = 0
        return (rid in refs) if rid else True

    return L.Ledger(contracts=[c for c in led.contracts if _ok_contract(c)],
                    receivables=[r for r in led.receivables if _sub_visible(r, vis, refs)],
                    actions=[a for a in led.actions if _sub_visible(a, vis, refs)])


# · 润达池：财务源表 `项目收款分析（主表）.xlsx` 的快照文件（`台账/催收队列.csv`），
#           由「按源表重建」生成 —— 与 `core/collection_queue.py` 完全同口径。
# · 晨越池：**晨越池合同数据的实时投影** —— 那 15 列在晨越池 `contracts.csv` 里全部是真实列
#           （实证：240 份合同 × 15 列 3600 格，与源表快照逐格比对仅「竣工验收报告时间」因
#           日期列不含文本而不同：源表写「无/暂未交至公司」= 没有竣工报告，池里存空白 = 同义）。
#           实时投影的好处：晨越池一有数据就有队列，不需要再点一次「按源表重建」。
# 两池口径独立、互不影响；都不参与任何逾期/时效判定，也不写台账。
_QUEUE_POOL_MAP = (
    ("项目名称", "name"),
    ("项目类型", "proj_type"),
    ("业主单位（甲方单位）", "counterparty"),
    ("合同签订时间", "sign_date"),
    ("竣工验收报告时间", "acceptance_date"),
    ("全部合同金额", "amount_all"),
    ("晨越合同金额", "amount_cy"),
    # ⚠️ 这里的第二项是 **Contract 对象的属性名**（`_pool_queue` 用 getattr 取），不是 brief 的键。
    # 2026-11-25 试过换成 `amount_show` → 队列这一列整列变空，已改回。
    ("实际合同额（依据实际投资额）", "amount"),
    ("已回款金额", "paid_amount"),
    ("未收款金额（依据实际投资额）", "unpaid_by_invest"),
    ("回款率", "collect_rate"),
    ("回款率（实际）", "collect_rate_actual"),
    ("开票笔数", "invoice_count"),
    ("项目现实进度", "progress"),
    ("所属片区", "zone"),
)
# 2026-11-06 用户口径（选 A）：催收队列末尾加一列「逾期状态」，与台账同名同色。
# 它**不是源表列**，所以在 QUEUE_COLS 之外单独追加 —— 源表重建那段按列名找位置，
# 把派生列塞进 QUEUE_COLS 会被判成「源表缺列」。
QUEUE_OVD_COL = "逾期状态"
_QUEUE_DISPLAY_COLS: list[str] = []      # 在 _pool_queue 里按 CQ.QUEUE_COLS 现拼（见下）


_QUEUE_AMOUNT_COLS = ("全部合同金额", "晨越合同金额", "实际合同额（依据实际投资额）",
                      "已回款金额", "未收款金额（依据实际投资额）")
_QUEUE_RATE_COLS = ("回款率", "回款率（实际）")
_QUEUE_INT_COLS = ("开票笔数",)


def _q_raw(v) -> str:
    """原值 → 去空白字符串。**不能用 `v or ""`** —— 台账里金额是 `Decimal`，
    `Decimal("0.00")` 在 Python 里是**假值**，用 or 会把「金额就是 0」的行整列吞成空串
    （实测 num39/num173/num183 三行因此漏掉「实际合同额为 0」的整行归零规则）。"""
    return "" if v is None else str(v).strip()


def _q_amount(v) -> str:
    """金额 → 2 位小数；非数字**原样**（与 core/collection_queue.py 的 _fmt_amount 同口径）。"""
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return f"{float(s):.2f}"
    except (TypeError, ValueError):
        return s


def _q_rate(v) -> str:
    """回款率存小数（0.4537＝45.37%）→ 6 位小数；非数字原样。"""
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return f"{float(s):.6f}"
    except (TypeError, ValueError):
        return s


def _q_int(v) -> str:
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return str(int(float(s)))
    except (TypeError, ValueError):
        return s


def _q_is_zero(v) -> bool:
    """是否「就是 0」：只认能解析成数字且 == 0 的；空串 / 「无」/ 解析不了都不算。"""
    s = _q_raw(v)
    if not s:
        return False
    try:
        return float(s) == 0.0
    except (TypeError, ValueError):
        return False


def _pool_queue(pool: str = "main") -> dict:
    """催收队列（实时投影）：把一个**池**的合同数据按源表行序投影成 15 列（与快照同结构）。

    顺序 = `_pool_sort_key`（num1、num2…），与源表行序一致（源表第 1 行导入即 num1）。
    2026-11-27：去掉 `lib` 参数（库已下线）。"""
    import collection_queue as CQ
    # 2026-11-10：润达池队列对片区角色明确拒绝（原来返回 200 + 0 条，看着像"没数据"）
    if _norm_pool(pool) == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    # 展示列 = 源表 15 列 + 系统派生的「逾期状态」
    global _QUEUE_DISPLAY_COLS
    _QUEUE_DISPLAY_COLS = list(CQ.QUEUE_COLS) + [QUEUE_OVD_COL]
    # 2026-11-27：库概念下线，`lib` 参数保留但忽略 —— 一个池就是一个数据容器
    led = L.load_ledger(_pool_dir(pool))
    # 2026-11-06：未收列改用 contract_brief 统一口径，需要 cfg 与当天日期
    _cfgd = config_loader.load_config(ROOT)
    _today0 = date.today()
    nodes_by_cid: dict[str, list] = {}
    for _nd in led.receivables:
        nodes_by_cid.setdefault(str(getattr(_nd, "contract_id", "")), []).append(_nd)
    rows = []
    metas = []
    _vis_q = _visible_cids()          # 2026-11-10：队列同样按片区过滤
    for c in sorted(led.contracts, key=_row_sort_key):
        if _vis_q is not None and c.contract_id not in _vis_q:
            continue
        rec = {}
        for qcol, mcol in _QUEUE_POOL_MAP:
            v = _q_raw(getattr(c, mcol, ""))
            if qcol in _QUEUE_AMOUNT_COLS:
                v = _q_amount(v)
            elif qcol in _QUEUE_RATE_COLS:
                v = _q_rate(v)
            elif qcol in _QUEUE_INT_COLS:
                v = _q_int(v)
            rec[qcol] = v
        # 与快照同口径：「实际合同额」= 0 的行，金额/比率/笔数一律按 0
        # （源表这些格是拿 0 当分母的公式产物，如 #DIV/0! / 负的未收款，不是可核对的真实数字）。
        if _q_is_zero(rec.get("实际合同额（依据实际投资额）", "")):
            for k in _QUEUE_AMOUNT_COLS:
                rec[k] = "0.00"
            for k in _QUEUE_RATE_COLS:
                rec[k] = "0.000000"
            for k in _QUEUE_INT_COLS:
                rec[k] = "0"
        # 🚨 2026-11-06 修复（测试报告 P0-1）：这一列原来取源表原值，和台账/首页对不上
        # （实测 261 条里 209 条不一致，队列全显示 0.00）。
        # 统一改成调用 contract_brief 算出来的 unpaid —— 全系统只有一个未收口径。
        _bf = contract_brief(led, _cfgd, c, _today0)
        _uv = str(_bf.get("unpaid") or "0")
        rec["未收款金额（依据实际投资额）"] = f"{Decimal(_uv):.2f}"
        # 2026-11-06 用户口径「四处同一份数据」：开票笔数也要跟着节点走
        #（建一个节点 = 多一笔开票）。原来取源表原值，与台账算的差 12 条。
        rec["开票笔数"] = str(_bf.get("invoice_count") or "0")
        rec[QUEUE_OVD_COL] = str(_bf.get("overdue_status") or "")
        # 回款率与已回款同理：源表存的是两位小数（0.79），台账算的是 0.7861，
        # 两个数摆在一起会让人以为哪个错了。统一取 brief 的计算值。
        for _qc, _bk in (("回款率", "collect_rate"), ("回款率（实际）", "collect_rate_actual"),
                         ("已回款金额", "paid_amount")):
            _bv = _bf.get(_bk)
            if _bv not in (None, ""):
                rec[_qc] = str(_bv)
        rows.append([rec.get(k, "") for k in _QUEUE_DISPLAY_COLS])
        # 未收款徽标 + 逾期状态与台账同源：
        #   unpaid       → contract_brief 的 unpaid（唯一未收口径）
        #   status       → contract_brief 的 overdue_status（五态状态机，不再用节点到期日）
        #   days         → 逾期/延期天数（没有竣工报告时为空）
        # 前端不再自己判，避免「队列说已逾期、台账说正常履约」这种打架。
        metas.append({
            "unpaid": _uv,
            "status": str(_bf.get("overdue_status") or ""),
            "days": str(_bf.get("overdue_days_new") or ""),
            "reason": str(_bf.get("overdue_reason") or ""),
        })
    ts = ""
    p = L.MAIN_POOL_DIR / "contracts.csv"
    if p.exists():
        ts = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
    # exists 语义与润达池快照一致＝「有没有可看的行」：晨越池为空 → False，
    # 前端据此显示「晨越池暂无合同数据」，而不是摆一张恒空的表还以为加载成功。
    return {"columns": list(_QUEUE_DISPLAY_COLS), "rows": rows, "meta": metas, "updated_at": ts,
            "exists": len(rows) > 0, "pool": "main",
            "source": f"{_pool_label('main')}合同数据（实时投影）"}


def api_collection_queue(q: dict | None = None) -> dict:
    """催收队列（只读投影）。`?pool=ledger|main`，缺省润达池。

    · ledger → 读财务报告快照 CSV（`台账/催收队列.csv`）；
    · main   → 晨越池合同数据实时投影（见 `_pool_queue`）。
    两种口径都不参与任何逾期/时效判定，也不写台账。
    """
    import collection_queue as CQ
    _pool = _norm_pool((q or {}).get("pool"))
    if _pool == "main":
        return _pool_queue("main")
    # 2026-10-23：润达池的催收队列快照同样只对经营部/超管开放
    _deny = _ledger_denied()
    if _deny:
        return {"ok": False, "columns": [], "rows": [], "exists": False, "pool": "ledger",
                "error": _deny["error"]}
    # 2026-11-27：库下线后**一律实时投影**。原来判断「有库就走实时投影，没库就读旧快照」，
    # 现在池就是容器，那份旧快照（财务报告 CSV）已经没有任何池对应，直接走实时。
    return _pool_queue("ledger")


def api_collection_rebuild(q: dict | None = None) -> dict:
    """用财务报告源表重建催收队列快照（源表缺失则报错，不覆盖已有快照）。

    ⚠️ 晨越池的队列是**实时投影**，没有独立快照文件 → 无「重建」概念，直接回 `noop`。
    """
    import collection_queue as CQ
    # 2026-11-10：重建会按**全局源表**覆盖快照文件（含所有企业），属系统级动作，只给超管。
    _me = auth.get_request_user() or {}
    if str(_me.get("role") or "") not in ("", U.ROLE_SUPER):
        return {"ok": False, "error": "重建催收队列是系统动作，只对超级管理员开放"}
    if _norm_pool((q or {}).get("pool")) == "main":
        return {"ok": True, "noop": True, "pool": "main",
                "rows": len((_pool_queue().get("rows") or [])),
                "note": f"{_pool_label('main')}队列直接取自{_pool_label('main')}合同数据（实时投影），无需按源表重建"}
    src = CQ.resolve_source()          # 固定一处（项目外层目录）或环境变量指定，不做目录搜索
    if not src.exists():
        return {"ok": False,
                "error": f"源表不存在：{CQ.source_hint()}——把「{CQ.SRC_NAME}」放到项目外层目录后重试"
                         f"（若放在别处，请用环境变量 HTCS_SOURCE_XLSX 指定完整路径）"}
    try:
        info = CQ.build(src, CQ.OUT_PATH)
        if info.get("missing_cols"):
            info["warning"] = "源表缺少列（已留空）：" + "、".join(info["missing_cols"])
        return info
    except SystemExit as e:            # build() 用 SystemExit 表达「拒绝覆盖」这类硬失败
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# 2026-11-16：档案键规则收敛到 `ledger.safe_name()`（以前 server.py、
# generate_dashboard.py 各写一份，靠注释互相约定"必须一致"）。
# 前端 `web/app.js` 的 safeKey() 跨语言无法共用，那一份保留并在注释里指回 ledger。
_safe_name = L.safe_name


# 2026-10-16 用户要求：看板顶部 4 个 KPI 改成 2+2，右边空出同样大小的位置放「筛选板块」；
#   **筛选项完全由「导入的那张表」的表头决定**（不是写死的）——
#   现在导入的是财务源表 `项目收款分析（主表）.xlsx`（15 列，快照落在 台账/催收队列.csv），
#   以后换一张表头不同的表并「按源表重建」，筛选框会自动跟着变多/变少。
# 口径：台账里的每份合同按**项目名称（去空白）**对上导入表的一行；条件之间 AND、同列单选。
#   没读到快照时不给筛选（返回空 columns），页面提示先去「催收作战台」按源表重建。
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _df_nname(s) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _df_is_num(v) -> bool:
    return bool(_NUM_RE.match(str(v or "").strip()))


def _df_fmt(v: float, rate: bool = False, use_wan: bool = False) -> str:
    """档位显示文本：回款率按百分数；use_wan 时按万元（同一列统一单位，免得"元/万"混在一句里）。"""
    if rate:
        return f"{v * 100:,.2f}%".replace(".00%", "%")
    if use_wan:
        return f"{v / 10000:,.2f}万"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"


# 驾驶舱筛选框的展示顺序（2026-10-28 用户口径）：片区/类型是最常用的筛法，必须排最前 ——
# 筛选区固定高度只够 2~3 行（`.dash-filters{max-height:126px}`），排在 15 位等于看不见。
_DASH_FILTER_FIRST = ("所属片区", "项目类型", "项目现实进度")


def _dash_sort_meta(meta: list[dict]) -> list[dict]:
    """把常用筛选维度提到最前，其余保持导入表原顺序（顺序只影响展示，不影响筛选逻辑）。"""
    rest = {m.get("name"): m for m in meta}
    head = [rest.pop(n) for n in _DASH_FILTER_FIRST if n in rest]
    return head + [m for m in meta if m.get("name") in rest]


def _dash_filter_meta(cols: list[str], rows: list[dict]) -> list[dict]:
    """每一列表头 → 一个筛选项的**骨架**（控件类型按数据内容判定，不写死列名）。

    · 全是数字 → kind=num：在**整张表**上切 4 个固定区间档（档位边界不随筛选漂移，只让计数变）；
    · 全是 YYYY-MM-… → kind=date：按月分组；
    · 其余（含「无」「/」这类真实文本取值）→ kind=list：取值列表（**可选值**由 _dash_cascade 按当前结果现算）。
    """
    meta = []
    for col in cols:
        vals = [str(r.get(col) or "").strip() for r in rows]
        nonempty = [v for v in vals if v]
        rate = "率" in col
        if nonempty and all(_df_is_num(v) for v in nonempty):
            nums = sorted(float(v) for v in nonempty)
            lo, hi = nums[0], nums[-1]
            use_wan = max(abs(lo), abs(hi)) >= 10000      # 同一列统一用万元标注
            ranges = []
            if lo == hi:
                ranges.append({"key": f"{lo}~{lo}", "lo": lo, "hi": lo,
                               "label": _df_fmt(lo, rate, use_wan)})
            else:
                step = (hi - lo) / 4
                k = 10 ** math.floor(math.log10(step)) if step > 0 else 1.0
                m = step / k
                step = (1 if m <= 1.5 else 2 if m <= 3 else 5 if m <= 7 else 10) * k
                for i in range(4):
                    a = lo + step * i
                    b = None if i == 3 else lo + step * (i + 1)
                    if not any(x >= a and (b is None or x < b) for x in nums):
                        continue
                    ranges.append({"key": f"{a}~{'' if b is None else b}", "lo": a, "hi": b,
                                   "label": f"{_df_fmt(a, rate, use_wan)} ~ "
                                            + ("以上" if b is None else _df_fmt(b, rate, use_wan))})
            meta.append({"name": col, "kind": "num", "rate": rate, "unit": "%" if rate else "",
                         "ranges": ranges})
            continue
        if nonempty and all(re.match(r"^\d{4}-\d{2}", v) for v in nonempty):
            meta.append({"name": col, "kind": "date", "rate": False, "unit": "",
                         "months": sorted({v[:7] for v in nonempty}, reverse=True)})
            continue
        meta.append({"name": col, "kind": "list", "rate": rate, "unit": "%" if rate else ""})
    return meta


def _df_val_label(col_meta: dict, v: str) -> str:
    """取值列表里一个取值的显示文本：回款率这类列里的数值取值按百分数显示更好认。"""
    if col_meta.get("rate") and _df_is_num(v):
        return f"{float(v) * 100:,.2f}%".replace(".00%", "%")
    return v


def _dash_cascade(meta: list[dict], rows: list[dict], filters: dict) -> list[dict]:
    """把每个筛选框的**可选值与计数**算成「当前结果集里的样子」。

    这是用户要的关键点：某个框筛完之后，**其余框的可选范围跟着缩小** ——
    算法是标准的"分面"口径：某一列的可选值 = 在**除本列以外**其它条件命中的行上统计。
    （本列自己的条件不参与，否则选中项会互相把自己筛没。）
    已选、但被别的条件排除掉的取值会**保留一行、计数 0**，方便用户自己取消。
    """
    out = []
    for c in meta:
        others = {k: v for k, v in filters.items() if k != c["name"]}
        sub = [r for r in rows if _df_row_ok(r, others, meta)]
        my = filters.get(c["name"]) or {}
        if c["kind"] == "list":
            cnt: dict[str, int] = {}
            blank = 0
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if v:
                    cnt[v] = cnt.get(v, 0) + 1
                else:
                    blank += 1
            for v in (my.get("values") or []):          # 已选但当前不可见 → 保留一行
                if v and v not in cnt:
                    cnt[v] = 0
            ordered = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))
            out.append({**c, "values": [{"v": k, "n": n, "label": _df_val_label(c, k)}
                                        for k, n in ordered[:300]],
                        "blank": blank, "total": len(sub)})
        elif c["kind"] == "num":
            cnt = {}
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if not _df_is_num(v):
                    continue
                x = float(v)
                for rg in c["ranges"]:
                    if x >= rg["lo"] and (rg["hi"] is None or x < rg["hi"]
                                          or (rg["hi"] == rg["lo"] and x == rg["lo"])):
                        cnt[rg["key"]] = cnt.get(rg["key"], 0) + 1
                        break
            out.append({**c, "values": [{"v": rg["key"], "n": cnt.get(rg["key"], 0),
                                         "label": rg["label"]} for rg in c["ranges"]],
                        "blank": 0, "total": len(sub)})
        else:
            cnt = {}
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if v:
                    cnt[v[:7]] = cnt.get(v[:7], 0) + 1
            out.append({**c, "values": [{"v": m, "n": cnt.get(m, 0), "label": m} for m in c["months"]],
                        "blank": 0, "total": len(sub)})
    return out


def _dash_filters(raw: str | None, meta: list[dict]) -> dict:
    """前端传来的条件 → 校验后的条件。

    白名单只卡两件事：**列名必须是导入表的列**、**kind 必须与该列的判定类型一致**。
    取值本身不卡（就是个字符串比较），但限量（≤300 项、每项 ≤200 字）防超大载荷；
    数值档/月份必须落在后端算出的档位/月份集合里。
    """
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    known = {c["name"]: c for c in meta}
    out = {}
    for col, f in obj.items():
        c = known.get(col)
        if not c or not isinstance(f, dict) or f.get("kind") != c["kind"]:
            continue
        if c["kind"] == "list":
            if "values" in f or "blank" in f:
                # ⚠️ 显式传 values:[] 表示"这一列一个都不选"（Excel 里全不勾＝0 行），
                #    与"没有这条条件"是两回事 —— 所以这里不因为空就丢掉条件。
                vals = [str(v)[:200] for v in (f.get("values") or []) if str(v)[:200]][:300]
                out[col] = {"kind": "list", "values": vals, "blank": bool(f.get("blank"))}
        elif c["kind"] == "num":
            valid = {rg["key"] for rg in c["ranges"]}
            keys = [k for k in (str(x) for x in (f.get("ranges") or [])) if k in valid]
            if keys:
                out[col] = {"kind": "num", "ranges": keys}
        else:
            valid_m = set(c["months"])
            ms = [m for m in (str(x) for x in (f.get("months") or [])) if m in valid_m]
            if ms:
                out[col] = {"kind": "date", "months": ms}
    return out


def _df_row_ok(row: dict, filters: dict, meta: list[dict]) -> bool:
    """一行是否命中全部条件（列间 AND；同列多值 OR）。"""
    if not filters:
        return True
    by_name = {c["name"]: c for c in meta}
    for col, f in filters.items():
        v = str(row.get(col) or "").strip()
        if f["kind"] == "list":
            if v == "":
                if not f.get("blank"):
                    return False
            elif v not in f["values"]:
                return False
        elif f["kind"] == "num":
            if not _df_is_num(v):
                return False
            x = float(v)
            hit = False
            for rg in by_name[col]["ranges"]:
                if rg["key"] in f["ranges"] and (
                        x >= rg["lo"] and (rg["hi"] is None or x < rg["hi"]
                                           or (rg["hi"] == rg["lo"] and x == rg["lo"]))):
                    hit = True
                    break
            if not hit:
                return False
        else:
            if not any(v.startswith(m) for m in f["months"]):
                return False
    return True


def _dash_rows_from_briefs(briefs: list[dict]) -> tuple[list[str], list[dict]]:
    """驾驶舱筛选用的表：**直接由 contract_brief 生成**，每行带隐藏键 `_cid`（合同真键）。

    2026-11-09 用户口径：「驾驶舱 = 首页那份数据 + 条件筛选」。
    原来这里是拿催收队列的行、再按**项目名称**去台账里配对 —— 两个毛病：
      ① 同名合同会串（两条同名只能对上同一行，筛选值取的是第一条的）；
      ② 队列里没有的合同在有筛选时会被整条丢掉。
    现在一行就是一合同，靠 `_cid` 对，名称再重也不会串。

    列名仍沿用队列的 15 列 + 逾期状态（前端筛选面板不用改）。
    """
    import collection_queue as CQ
    cols = list(CQ.QUEUE_COLS) + [QUEUE_OVD_COL]
    rows: list[dict] = []
    for b in briefs:
        rows.append({
            # 2026-11-14：`_cid` 改存**内部主键 id**（原来存编号）。同编号两条合同
            # 在按编号筛选时会一起进/一起出，按 id 才各算各的。
            # 变量名保留 `_cid`（前端不读这个键，仅服务端配对用），避免大范围改动。
            "_cid": str(b.get("id") or ""),
            "项目名称": b.get("name") or "",
            "项目类型": b.get("proj_type") or "",
            "业主单位（甲方单位）": b.get("counterparty") or "",
            "合同签订时间": b.get("sign_date") or "",
            "竣工验收报告时间": b.get("acceptance_date") or "",
            "全部合同金额": _q_amount(b.get("amount_all") or ""),
            "晨越合同金额": _q_amount(b.get("amount_cy") or ""),
            "实际合同额（依据实际投资额）": _q_amount(b.get("amount") or ""),
            "已回款金额": _q_amount(b.get("paid_amount") or ""),
            "未收款金额（依据实际投资额）": f"{Decimal(str(b.get('unpaid') or '0')):.2f}",
            "回款率": b.get("collect_rate") or "",
            "回款率（实际）": b.get("collect_rate_actual") or "",
            "开票笔数": str(b.get("invoice_count") or ""),
            "项目现实进度": b.get("progress") or "",
            "所属片区": b.get("zone") or "",
            QUEUE_OVD_COL: b.get("overdue_status") or "",
        })
    return cols, rows


def _dash_project_names(briefs: list[dict], limit: int = 50) -> dict:
    """筛选后命中的项目名（去重 + 按名称排序）。

    2026-11-13 用户口径：「点开显示完整的项目，不点开就显示三家项目」——
    筛选完要能直接看到筛出了哪几个项目，不用再跑去台账页找。
    按真实规模限量：只回前 limit 个名字（1 万条时也不撑爆响应），
    total 给真实去重数，more 表示还有几个没返回。
    """
    names = sorted({str(b.get("name") or "").strip() for b in (briefs or [])
                    if str(b.get("name") or "").strip()})
    return {"total": len(names), "names": names[:limit],
            "more": max(0, len(names) - limit)}


def _dash_keep(led, rows: list[dict], filters: dict, meta: list[dict]) -> tuple[set[str], int]:
    """按条件挑出合同 id。返回 (保留的合同 id, 台账里有但导入表里对不上的合同数)。"""
    # 2026-11-09：新路径 —— 行里带 _cid，直接一一对应，不再按名称猜
    if any("_cid" in r for r in (rows or [])):
        keep: set[str] = set()
        for r in rows:
            cid = str(r.get("_cid") or "").strip()
            if not cid:
                continue
            if not filters or _df_row_ok(r, filters, meta):
                keep.add(cid)
        return keep, 0

    # —— 老路径（按项目名称配对）：保留给命令行/旧调用，不再被驾驶舱使用
    qmap: dict[str, dict] = {}
    for r in rows:
        k = _df_nname(r.get("项目名称", ""))
        if k and k not in qmap:
            qmap[k] = r
    keep: set[str] = set()
    unmatched = 0
    for c in led.contracts:
        row = qmap.get(_df_nname(c.name))
        if row is None:
            unmatched += 1
            if not filters:
                keep.add(c.contract_id)          # 没条件时一律保留（与筛选前完全一致）
            continue
        if _df_row_ok(row, filters, meta):
            keep.add(c.contract_id)
    return keep, unmatched


_ALERT_KIND_LABEL = {"OVERDUE_NEW": "新逾期", "LEVEL_UP": "层级升级",
                     "STATUTE": "时效预警", "INSTALLMENT_BREACH": "分期违约"}
_SOP_TIER_CN = {"一": 1, "二": 2, "三": 3, "四": 4}
ALERT_GROUP_LIMIT = 200          # 接口最多回 200 组（1 万条时不撑爆响应），前端再分页显示


def _sop_tier(suggested: str) -> int:
    """从「SOP#第二层(五) …」里取层级数字，越大越激进；取不到算 0（最小）。"""
    matched = re.search(r"SOP#第([一二三四])层", str(suggested or ""))
    return _SOP_TIER_CN.get(matched.group(1), 0) if matched else 0


def _alert_groups(led, alerts, today) -> list[dict]:
    """把告警按**合同**合并 —— 驾驶舱「今日待办」一份合同一行。

    为什么合并（2026-11-16 用户口径「简洁解决最主要的，其他都无所谓」）：
    132 条告警其实只涉及 32 个合同。同一份合同被拆成 3~12 行（督查 / 律师函 /
    工信部 / 每个节点逾期 / 时效各占一行），用户看不出「今天该先动哪一份」。
    合并后：一行 = 一份合同，按「红先 + 欠得多」排序。

    ⚠️ 只管**展示**。patrol 的扁平 alerts 结构不动 —— 告警落库、导出、首页都还在用它。
    ⚠️ 金额与天数按 `contract_ref` 算，不按编号（编号重复的两份合同各算各的，再合计到同一行）。
    """
    if not alerts:
        return []
    alerts_by_contract: dict[str, list] = {}
    for alert in alerts:
        cid = str(getattr(alert, "contract_id", "") or "")
        if cid:
            alerts_by_contract.setdefault(cid, []).append(alert)
    contracts_by_cid: dict[str, list] = {}
    for contract in led.contracts:
        contracts_by_cid.setdefault(str(contract.contract_id), []).append(contract)

    groups: list[dict] = []
    for cid, items in alerts_by_contract.items():
        contracts = contracts_by_cid.get(cid, [])
        unpaid_total = Decimal("0")
        longest_overdue_days = None
        _worst_st = ""
        for contract in contracts:
            # 2026-11-26：金额与天数改走合同级口径（`contract_overdue` = 状态机 + contract_money），
            # 与台账/首页同一来源。原来这里按节点累加、天数用 `node_overdue_days`（竣工日至今），
            # 同一份合同在待办里写「逾期 762 天」、在台账写「逾期 32 天」，同屏自相矛盾。
            _st, _rs, _d, _u, _b = contract_overdue(led, contract, today)
            unpaid_total += _u
            # 同一编号两池各一份时取最严重的那个状态（逾期 > 质保金延期 > 逾期预警）
            if _st == "逾期" or (_st == "质保金延期" and _worst_st != "逾期"):
                _worst_st = _st
            elif _st == "逾期预警" and not _worst_st:
                _worst_st = _st
            if _d is not None:
                longest_overdue_days = (_d if longest_overdue_days is None
                                        else max(longest_overdue_days, _d))
        worst = sorted(items, key=lambda a: (-int(getattr(a, "severity", 0)),
                                             -_sop_tier(getattr(a, "suggested_action", ""))))[0]
        groups.append({
            "severity": "红" if int(getattr(worst, "severity", 0)) >= 3 else "黄",
            "severity_rank": int(getattr(worst, "severity", 0)),
            "contract": disp_contract_no(cid),
            "name": next((str(c.name or "") for c in contracts if getattr(c, "name", "")), ""),
            "zone": next((str(getattr(c, "zone", "") or "") for c in contracts
                          if getattr(c, "zone", "")), ""),
            "copies": len(contracts),           # 同编号有几份合同（源表就有 2 组重复）
            "unpaid": f"{unpaid_total:.2f}",
            "overdue_days": longest_overdue_days,
            # 2026-11-26：天数的起算来源（前端写灰字用）。逾期/质保金延期 = 届满日；
            # 逾期预警 = 竣工验收日；空 = 没有天数。
            "overdue_status": _worst_st,
            "count": len(items),                # 这份合同共几条线索
            "next_kind": _ALERT_KIND_LABEL.get(getattr(worst, "kind", ""),
                                               getattr(worst, "kind", "")),
            "next_action": str(getattr(worst, "suggested_action", "") or ""),
            "next_message": str(getattr(worst, "message", "") or ""),
        })
    groups.sort(key=lambda g: (-g["severity_rank"], -Decimal(g["unpaid"])))
    return groups


def api_dashboard(q: dict | None = None) -> dict:
    """驾驶舱数据（只读投影）。

    可选 `?flt=<JSON>`：按**导入表**的列筛选 —— 台账合同按项目名称对上导入表的一行，
    只保留命中的合同后再算 KPI / 四张图 / 预警清单（同一口径，页面所有内容一起变）。

    每个筛选框的可选值/计数是**级联**的（见 _dash_cascade）：筛了一个框，其余框的范围跟着缩小。
    `model_calls`（模型调用次数）与筛选无关，恒为全量口径 —— 它是机器用量，不是项目数据。
    """
    # 2026-11-06 权限收口：润达池只对超管/经营部/领导开放（原来任何账号都能看全量驾驶舱）
    _deny = _ledger_denied()
    if _deny:
        return _deny
    scope = _norm_scope((q or {}).get("scope"))
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    # 2026-11-10 多企业：驾驶舱也要按可见集合过滤，否则 B 企业账号看到金泽的逾期数（实测 20）
    _vis_d = _visible_cids()
    if _vis_d is not None:
        led = _clip_ledger(led, _vis_d)
    today = date.today()
    # 2026-11-09：筛选表直接由 contract_brief 生成（一行一合同，按 _cid 对应）
    _all_briefs = [contract_brief(led, cfg, c, today) for c in led.contracts]
    cols, rows = _dash_rows_from_briefs(_all_briefs)
    meta = _dash_sort_meta(_dash_filter_meta(cols, rows))
    filters = _dash_filters((q or {}).get("flt"), meta)
    keep, unmatched = _dash_keep(led, rows, filters, meta)
    # 2026-11-14：筛选结果按**内部主键 id** 落地（keep 里现在是 id 字符串）。
    # 原来用编号：源表有 2 组同编号合同，筛"光明区"时若其中一条属于、另一条不属于，
    # 两条会被一起留下或一起剔除。节点/动作没有 id 字段，用 contract_ref（有）+
    # 编号兜底（CSV 模式 contract_ref=0 时退回编号，此时编号必然唯一）。
    _kept = [c for c in led.contracts if str(c.id) in keep]
    _kept_refs = {int(c.id) for c in _kept}
    _kept_cids = {c.contract_id for c in _kept}
    sub = L.Ledger(contracts=_kept,
                   receivables=[r for r in led.receivables
                                if (int(getattr(r, "contract_ref", 0) or 0) in _kept_refs)
                                or (not int(getattr(r, "contract_ref", 0) or 0)
                                    and r.contract_id in _kept_cids)],
                   # 2026-11-20：动作也按 contract_ref 归户（原来按编号，同编号两条合同会串）
                   actions=[a for a in led.actions
                            if (int(getattr(a, "contract_ref", 0) or 0) in _kept_refs)
                            or (not int(getattr(a, "contract_ref", 0) or 0)
                                and a.contract_id in _kept_cids)])
    from generate_dashboard import gen_dashboard_snapshot
    mirror = L.load_mirror_state()
    # 2026-11-05：把「逾期状态」算出来的合同集合传给驾驶舱，和台账同一口径。
    # 这里按筛选后的 sub 现算（台账页是筛选后看，驾驶舱也得跟着筛）。
    # 子集 brief 直接复用上面算好的（不重新算一遍）
    _briefs = [b for b in _all_briefs if str(b.get("id") or "") in keep]
    # 2026-11-13：与 api_overview 同一处修复 —— 全部改按**内部主键 id**。
    # 按编号做 key 时：同编号两条合同在 unpaid_map/status_map 里互相覆盖
    # （实测驾驶舱逾期未付 9,443,588.77 vs 首页 8,542,643.95，多算 900,944.82），
    # overdue_cids 按编号去重还会少算 1 个（19 vs 实际 20 行）。
    _od_refs = {str(x.get("id") or "") for x in _briefs if x.get("overdue_status") == "逾期"}
    # 2026-11-16：告警算一次，给驾驶舱快照和「今日待办」共用（不再各自跑一遍巡检）。
    _alerts_now = _live_alerts(sub, cfg, today)
    dash = gen_dashboard_snapshot(sub, _alerts_now, mirror, today,
                                  overdue_cids=_od_refs,
                                  unpaid_map={str(x.get("id") or ""): x["unpaid"] for x in _briefs},
                                  status_map={str(x.get("id") or ""): x["overdue_status"] for x in _briefs})
    # 2026-11-28：图上的 `days` 已改成「扣掉保修期 2 年后的逾期天数」，与台账的
    # `overdue_days_new` 同一口径（自然年，不写死 730 天）。这里补合同级状态与天数，
    # 前端 tooltip 直接显示，不再让读者拿「距竣工 N 天」去对台账。
    _brief_by_ref = {str(x.get("id") or ""): x for x in _briefs}
    for _bar in dash.statute_bars:
        _b = _brief_by_ref.get(str(_bar.get("ref") or ""))
        if _b:
            _bar["overdue_status"] = _b.get("overdue_status") or ""
            _bar["overdue_days"] = _b.get("overdue_days_new") or ""
    # 今日待办：按**合同**合并（132 条 → 32 个合同），前端一合同一行。
    _alert_groups_all = _alert_groups(sub, _alerts_now, today)
    # 2026-11-13 用户口径（实报「鼠标移到柱子上要显示三个项目名，点击看详情」）：
    # 漏斗每一档补两个字段 —— `projects` 前若干个项目名（悬停取前 3、点开弹层看全部）、
    # `project_total` 真实项目数。
    # ⚠️ 上限 50 条：这一档最多 149 个项目，全塞进接口在 1 万条时会爆；
    #    50 条 × 5 档是固定上限，数据量涨了响应也不会涨。
    _stage_projects: dict[str, set] = {}
    for _b in _briefs:
        _st = str(_b.get("overdue_status") or "").strip()
        _nm = str(_b.get("name") or "").strip()
        if _st and _nm:
            _stage_projects.setdefault(_st, set()).add(_nm)
    _funnel = []
    for _f in (dash.funnel or []):
        _names = sorted(_stage_projects.get(str(_f.get("stage") or "").strip(), set()))
        _funnel.append({**_f, "projects": _names[:50], "project_total": len(_names)})
    return {"scope": scope,
            "funnel": _funnel, "aging": dash.aging,
            "interest_total": dash.interest_total, "recovery": dash.recovery,
            "statute_bars": dash.statute_bars,
            "alerts": dash.alerts, "system": dict(dash.system), "mirror": dash.mirror,
            # 今日待办（2026-11-16 重做）：一合同一行 + 总组数（前端分页显示）
            "alert_groups": _alert_groups_all[:ALERT_GROUP_LIMIT],
            "alert_group_total": len(_alert_groups_all),
            "action_stats": dash.action_stats,
            "date": today.isoformat(),
            # —— 筛选板块（列名/类型/可选值全部由导入表现算；可选值随条件级联）——
            "filter": {"columns": _dash_cascade(meta, rows, filters), "active": filters,
                       "kept": len(keep), "total": len(led.contracts),
                       "unmatched": unmatched, "queue_rows": len(rows),
                       # 2026-11-13 用户口径：筛选后要能直接看到「筛出了哪几个项目」，
                       # 平时显示数量/前几个名字，点开看完整名单。按真实规模限量：
                       # 只回前 50 个名字（1 万条时也不会把响应撑爆），total 给真实去重数。
                       "projects": _dash_project_names(_briefs),
                       # 2026-11-09：筛选表不再是队列 CSV，就是台账合同本身
                       "source": "台账合同（实时，与首页同一份数据）"}}


def api_dashboard_export(q: dict | None = None, data: dict | None = None) -> dict:
    """驾驶舱「一键导出报表」：把**当前筛选后**的合同导成 xlsx（2026-10-30）。

    复用 api_dashboard 的同一套筛选（_dash_filters + _dash_keep），
    保证「页面看到多少条，导出就是多少条」—— 不另写一套过滤逻辑，
    否则迟早出现「页面 37 条、导出 52 条」这种对不上的事。
    """
    q = q or {}
    scope = _norm_scope(q.get("scope"))
    # 🚨 2026-11-10 隔离测试补漏：导出接口原来**没有任何权限过滤** ——
    # 片区经理直接把润达池 252 条（含全部片区、金额、业主）导成 xlsx 下载。
    # 与 /api/dashboard 同源的两道闸：池闸（润达池只给经营部/超管/领导）+ 行闸。
    if scope == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    today = date.today()
    # 🚨 2026-11-10 关键修复：这里原来只过滤 briefs，后面的 `picked` 又用**未过滤的
    # led.contracts** 重算了一遍 —— 当可见集合与当前池无交集（B 企业的合同在 main 池、
    # 导出查的是 ledger 池）时，rows 为空触发 _dash_keep 的老路径，把全量 252 条又加回来。
    # 正确做法：先把 led 本身裁掉，后面所有步骤都用裁剪后的 led。
    _vis = _visible_cids()
    if _vis is not None:
        led = _clip_ledger(led, _vis)
    _all_briefs = [contract_brief(led, cfg, c, today) for c in led.contracts]
    cols, rows = _dash_rows_from_briefs(_all_briefs)
    meta = _dash_sort_meta(_dash_filter_meta(cols, rows))
    # ⚠️ GET 时 flt 是 JSON 字符串，POST 时是对象 —— 两种都要认，
    # 否则 POST 导出会「静默忽略筛选」，导全量（实测踩过：筛龙岗导出 5 行）。
    _flt = q.get("flt")
    if isinstance(_flt, (dict, list)):
        _flt = json.dumps(_flt, ensure_ascii=False)
    filters = _dash_filters(_flt, meta)
    keep, _unmatched = _dash_keep(led, rows, filters, meta)

    # 2026-11-16：`_dash_keep` 的 key 已从「合同编号」改成**内部主键**（同编号两条合同
    # 不再一起进/出）。这里原来还按编号比对 → keep 是 id、c.contract_id 是编号，永远不相等
    # → 导出一份 0 行的空表（实测 rows=0）。必须同步改成按 id。
    picked = [c for c in led.contracts if str(c.id) in keep]
    picked.sort(key=_row_sort_key)
    briefs = [contract_brief(led, cfg, c, today) for c in picked]

    columns = ["合同编号", "项目名称", "项目类型", "业主单位", "合同签订时间", "竣工验收时间",
               "合同金额", "已回款金额", "未收款金额", "回款率", "项目进度", "所属片区",
               # 2026-11-25 改名：「逾期金额」→「到期未付金额」。这一列算的是**节点级**
               # 到期未付合计（含「逾期预警/质保金延期」的合同），与首页 KPI「逾期未付」
               # 不是同一个数（实测 42,058,961.86 vs 10,455,429.46，差 3,160 万）。
               # 同名会让业务方对账时以为系统算错，改成明确的节点级说法，值与算法一律不动。
               "逾期节点数", "到期未付金额"]

    def _pct(v):
        # 回款率在 brief 里是 0~1 的小数或 None。
        # 2026-11-21 修：原来导出成 "100.0%" 文本，Excel 不能求和。
        # 现在返回 0~1 的数值，交给 xlsx_writer 标「百分比」格式，单元格底子是数、能求和。
        try:
            f = float(v)
        except (TypeError, ValueError):
            return ""
        return f

    def _amt_out(b):
        """金额列：源表该格是文字（如「中标下浮率：25%」）时，导出「原文（0.00）」。"""
        amount = b.get("amount")
        text = str(b.get("amount_type") or "").strip()
        try:
            zero = not amount or Decimal(str(amount)) == 0
        except Exception:
            zero = False
        if zero and text and not re.fullmatch(r"-?[\d.,]+", text):
            return f"{text}（0.00）"
        return amount or ""

    def _d(v):
        if not v:
            return ""
        return str(v)

    out = []
    for b in briefs:
        out.append([
            # 2026-11-16 修：原来写死给编号加一个历史前缀（CSV 时代的显示口径）。
            # 现在编号是源表原样（CY-JL-2019-001），再加前缀会导出成 `XXCY-JL-2019-001`，
            # 用户拿去和别人对账根本对不上。导出用原编号，不再加任何前缀。
            # 2026-11-27：自动编号（内部键 CY-0001）导出成**显示编号 001**，
            # 与界面一致 —— 否则导出的表里一堆 CY-0001，用户以为系统另造了一套号。
            # 未编号（键就是项目名）留空，别把项目名当编号导出去。
            ("" if str(b.get("contract_id") or "") == _safe_name(b.get("name"))
             else disp_contract_no(b.get("contract_id"))),
            b.get("name") or "",
            b.get("proj_type") or "",
            b.get("counterparty") or "",
            _d(b.get("sign_date")),
            _d(b.get("acceptance_date")),
            _amt_out(b),
            b.get("paid_amount") or "",
            b.get("unpaid") if b.get("unpaid") not in (None, "") else "",
            _pct(b.get("collect_rate")),
            b.get("progress") or "",
            b.get("zone") or "",
            b.get("overdue_count") or 0,
            b.get("past_due_amount") if b.get("past_due_amount") not in (None, "") else "",
        ])

    title = {"all": "两池合算", "ledger": _pool_label("ledger"),
             "main": _pool_label("main")}.get(scope, "合算")
    sheet = f"合同明细-{title}"

    # 看板图（2026-10-30）：前端把 ECharts 画布导成 PNG，base64 传过来，这里解出来嵌进 Excel。
    # 尺寸按前端给的像素；**每张图上方写一行标题、行距按图片实际高度算**（2026-11-24 修）——
    # 原来固定隔 22 行，而 525 px 高的图要占 27 行，下一张图的白底会把上一张的 x 轴标签压掉。
    # 具体排版在 xlsx_writer._image_parts（唯一一处算行距，别在这里再算一份）。
    images = []
    for i, it in enumerate(((data or {}).get("images") or []), start=1):
        b64 = str(it.get("b64") or "")
        if not b64:
            continue
        try:
            raw = base64.b64decode(b64.split(",")[-1])
        except Exception:
            continue
        if not raw:
            continue
        images.append({"data": raw, "w": int(it.get("w") or 900), "h": int(it.get("h") or 420),
                       "name": str(it.get("name") or f"图{i}"),
                       # 口径说明（如「黄 ≤180 / 橙 ≤365 / 红 >365 天」）：页面上是卡片副标题，
                       # 导出后没人看得见，所以一并写进「看板」页的标题下面那一行。
                       "sub": str(it.get("sub") or "")})

    # 2026-11-16：没有数据时**不要**静默生成一份只有表头的空表 ——
    # 用户会以为功能坏了（实报「现在导出的啥都没有了」）。
    # 最典型的情况：当前在「晨越池」页签导出，而那个池还没有合同。
    if not out:
        return {"ok": False,
                "error": ("当前范围内没有可导出的合同。"
                          f"如果正在看「{_pool_label('main')}」，请切到「{_pool_label('ledger')} / 两池合算」，"
                          "或先清空筛选条件再导出。")}

    from xlsx_writer import build_xlsx
    # 「回款率」是 columns 第 10 列（下标 9），数值按百分比格式导出，Excel 能求和。
    data_bytes = build_xlsx(sheet, columns, out, images=images or None, image_sheet_name="看板",
                            pct_cols={9})
    stamp = today.strftime("%Y%m%d")
    return {"__file": data_bytes,
            "filename": f"合同明细_{title}_{stamp}.xlsx",
            "ctype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "rows": len(out)}


_POOL_LABEL_CACHE: dict[tuple[str, str], str] = {}


def _pool_label(pool_key: str, company_id: str = "") -> str:
    """池的**显示名**：唯一来源 = `pool` 表，取不到才回落到 pool_key 本身。

    2026-11-27：这些文案原来把池名（「润达池 / 晨越池」）写死在代码里，库里一改名
    界面文案就跟不上 —— 这一轮统一收口到这里，**别在别处再写死中文池名**。
    池新建/改名/删除后，`api_pool_save` / `api_pool_del` 会调 `_pool_label_clear()` 清缓存。

    `company_id` 不传时按「当前企业」（`_default_company_id()`）查；多企业下若调用方
    知道自己属于哪家企业，应显式传入，否则会拿到默认企业那个同名池的名字。
    """
    k = str(pool_key or "").strip()
    cid = str(company_id or "").strip() or str(_default_company_id() or "")
    ck = (cid, k)
    if ck in _POOL_LABEL_CACHE:
        return _POOL_LABEL_CACHE[ck]
    name = ""
    try:
        if k:
            name = repo_db.db.scalar(
                "SELECT name FROM pool WHERE company_id=%s AND pool_key=%s", (cid, k)) or ""
    except Exception:
        name = ""
    # 2026-12-03 修：**查询失败不写缓存**。
    # 原来这行是 `_POOL_LABEL_CACHE[ck] = str(name) or k` —— 把「DB 瞬时不可用 / 企业
    # 还没初始化」时的回落值（就是 pool_key 本身）缓存到进程结束。表现是界面一直显示
    # 「main合同数据」「ledger」这类内部 key 而不是「晨越池」「润达池」，**重启才好**，
    # 排查时几乎不可能想到是缓存。
    # 怎么发现的：黄金快照对比里，同一份代码两个进程给出不同池名（before 是 main、
    # after 是晨越池），顺着 source 字段查到这里。
    # 原则：缓存成功的结果，不缓存失败的结果（失败了下次重试，一次 scalar 查询而已）。
    if name:
        _POOL_LABEL_CACHE[ck] = str(name)
        return str(name)
    return k
