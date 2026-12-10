# -*- coding: utf-8 -*-
"""合同域：列表 / 详情 / 新增 / 摘要 / 逾期判定（2026-12-03 第 2 步）

第 1 步时这里只放了「合同下拉选项 + 搜索」两个轻接口。第 2 步把**合同域的核心**
整体搬了过来：

    · `api_add_contract`     新增合同
    · `_api_contracts`       台账列表（分页 / 排序 / 列口径）
    · `api_contract_detail`  单合同详情
    · `api_pool_contracts_any` 两池通用列表
    · `contract_brief`       合同摘要（被 dashboard / 导出 / AI 问答 / 首页共用 —— 跨域，
                             但它是「合同」的摘要，归在这里最合理）
    · `_overdue_status`      逾期判定（**AI 报数的口径源**，铁律：报数只用 overdue_status=="逾期"）
    · 表头识别一组（`_map_columns` / `_HEADER_ALIASES` / `_load_raw_headers`）

搬迁原则：原语句逐字搬，未改任何口径。`server.py` 用 `from api.contracts import (...)`
把名字导回去，所有调用点一字未改，行为与拆分前一致。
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

import access_log as ACL
import attach_store
import auth
import company_requests as CQ
import config_loader
import ledger as L
import notices as N
import repo
import repo_db
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api_base import (NODE_ATTACH_COL, POOL_DIR, ROOT, _POOL_KEY_RE, _POOL_LABEL_CACHE,
                      _UNIT_SCALES, _alias_hit, _attach_safe_name, _contract_ref_of,
                      _contract_row_for_write, _current_company_id, _date_norm, _db_pool_rows,
                      _dec_or_zero, _default_company_id, _ensure_contract_visible,
                      _ensure_ledger_files, _ensure_pool_files, _ext_col_keys,
                      _guard_contract_write, _is_retention, _key_aliases, _ledger_denied,
                      _load_all, _norm_pool, _num_norm, _pool_dir, _pool_label,
                      _pool_label_clear, _pool_of_dir, _pools_for, _read_csv_dicts, _ref_int,
                      _strip_num_symbols, _vis_cache, _vis_pair, _visible_cids, _visible_refs)


def _contract_choices(q: str) -> list[dict]:
    """按关键字搜「我可见的」合同（项目），最多 20 条。

    铁律：**只能搜到自己有权限的项目** —— 走 `_visible_cids()`（与台账同一套片区/企业判据），
    不是自己片区的、别家企业的，一条都出不来。这是 2026-11-10 用户特别要求核实的点。
    """
    kw = str(q or "").strip().lower()
    vis = _visible_cids()          # None=全可见（超管/管理侧）；否则是可见主键集合
    out: list[dict] = []
    for d in (L.LEDGER_DIR, L.MAIN_POOL_DIR):
        try:
            led = L.load_ledger(d)
        except Exception:
            continue
        for c in led.contracts:
            cid = str(getattr(c, "contract_id", "") or "")
            if vis is not None and cid not in vis:
                continue
            name = str(getattr(c, "name", "") or "")
            label = cid
            hay = (cid + " " + name).lower()
            if kw and kw not in hay:
                continue
            out.append({"contract_id": cid, "name": name, "label": label,
                        "zone": str(getattr(c, "zone", "") or "")})
            if len(out) >= 20:
                return out
    return out


def api_contract_search(q: dict | None = None) -> dict:
    """GET /api/contract_search?q= —— 发通知时的「我的项目」搜索。"""
    kw = str((q or {}).get("q") or "").strip()
    rows = _contract_choices(kw)
    return {"ok": True, "items": rows, "count": len(rows)}


def api_contract_nos() -> dict:
    """GET /api/contract_nos —— 内部键 → 源表原编号的映射（界面显示用）。

    2026-11-12：导入时重复编号会在内部键加 -2 后缀，但用户口径「表什么样导入就什么样」，
    界面必须显示原编号。前端加载合同后拉一次这个映射即可。
    """
    try:
        import repo_db
        rows = repo_db.db.rows("SELECT contract_id, contract_no FROM contract")
        # 原来**不做权限过滤** —— 片区/项目负责人请求时，整份映射里含别片区、
        # 别企业的合同编号，被 leak_guard 在出口拦成 500，台账「档案编号」列拿不到映射。
        # 这里本来就是「按编号比对」的场景，用 _visible_cids()（与出口判据同源，不会互相打架）。
        _vis = _visible_cids()
        if _vis is not None:
            rows = [r for r in rows if str(r.get("contract_id") or "") in _vis]
        return {"ok": True,
                # 没有源表原编号（手动登记）时，map 值原来直接回内部键
                # 内部键 `CY-0001` → 界面一律显示成 CY-0001，用户报「应该是 001 而不是 cy001」。
                # 这里改成回**显示编号**；有源表原编号的一律原样（源表什么样就什么样）。
                "map": {str(r["contract_id"]): (r.get("contract_no") or disp_contract_no(r["contract_id"]))
                        for r in rows}}
    except Exception as e:
        return {"ok": False, "error": str(e), "map": {}}


def _interest_of(led, c, today: date, cfg: dict) -> tuple[Decimal, list[dict]]:
    """一份合同各节点的利息与节点明细。

    2026-11-26：入参从「编号」改成**合同对象** —— 两池同编号时按编号取会拿到另一份合同，
    利息跟着串。计算只用 `effective_nodes`（拆过明细的合同不再把「合同款」汇总节点算一遍），
    但明细行仍返回**全部节点**（前端自己按 visibleNodes 过滤），保持接口结构不变。
    """
    icfg = cfg.get("interest", {})
    cid = getattr(c, "contract_id", "")
    try:
        _ref = int(getattr(c, "id", 0) or 0)
    except (TypeError, ValueError):
        _ref = 0
    all_nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(cid)
    counted = led.effective_nodes(c)
    # 用 node_id 判「这个节点算不算数」——不能用对象相等，dataclass 同字段会被判成同一个
    counted_ids = {getattr(n, "node_id", "") for n in counted}
    total = Decimal("0")
    rows = []
    for n in all_nodes:
        it = Decimal("0")
        od = 0
        eff_due = L.resolve_due_date(n, c)           # 无应付日时按项目进度兜底（已竣工→竣工日）
        overdue = L.node_is_overdue(n, c, today)
        if overdue and getattr(n, "node_id", "") in counted_ids:
            od = L.node_overdue_days(n, c, today)
            if eff_due is not None:
                it = compute_overdue_interest(n.unpaid, eff_due, today,
                                              rule_from_config(icfg, c))
            total += it
        rows.append({"node_id": n.node_id, "desc": n.desc,
                     "amount": str(n.amount),
                     "due_date": n.due_date.isoformat() if n.due_date else "",
                     "effective_due": eff_due.isoformat() if eff_due else "",
                     "status": L.derive_node_status(eff_due, n.amount, n.paid_amount, today,
                                                    progress=getattr(c, "progress", "")),
                     "paid": str(n.paid_amount), "unpaid": str(n.unpaid),
                     "overdue": overdue, "overdue_days": od, "interest": str(it),
                     "progress": getattr(c, "progress", "")})
    return total, rows


def _extra_with_computed(c, nodes, unpaid=None) -> dict:
    """源表动态列的**计算覆盖层**：这几列不取源表原值，改由系统统一算法给出。

    2026-11-06 用户口径（原话）：
      「首先你要确认他们的数据来源是一样的，都是一个模块被映射过去的，
        一旦有一个节点改动，其他地方显示的数据肯定也是改动过的数据，
        因为他们本就是一体的，只不过显示的方式不一样。」

    所以要覆盖的只有两类，都是「节点一动就必须变」的派生值：

      ① 最近开票   = 该合同所有节点开票日的最大值（节点一个日期都没有时保留源表原值）
      ② 未收款类   = contract_brief 算出的 unpaid（晨越合同金额 − 已收）

    源表这两列本身是导入时的历史公式产物（实测 261 条里 209 条「未收款」写的是 0，
    而实际欠 52,852.15），照抄原值就会和「工作台／队列／催收函」显示的数字打架。

    其余列一律原样透传 —— 「列＝源表表头、导入什么样显示什么样」是硬规则。
    """
    extra = {k: v for k, v in (getattr(c, "extra", None) or {}).items()}

    # ① 最近开票：取节点日期最大值
    # 业务方 2026-11-09 说「最近开票时间」这一列晚点会加进来 —— 提前把几种叫法都认上，
    # 表加列后不用再改代码（找不到就保持源表原值，不会误覆盖）。
    # 改用 `c.col()` —— 库 id 跟着合同对象走，不再"全库首个命中"
    # （跨库同名列曾把未收款写进主表池的「其他附件」列，见 L.ext_col_map）。
    key = (c.col("最近开票") or c.col("最近开票时间")
           or c.col("最后开票时间") or c.col("最近开票日期"))
    if key and key in extra:
        dates = []
        for n in (nodes or []):
            d = getattr(n, "due_date", None)
            if d:
                try:
                    dates.append(d.isoformat()[:10])
                except Exception as e:
                    ACL.exc("_extra_with_computed", e)
        if dates:
            extra[key] = max(dates)

    # ② 未收款：统一成系统算的 unpaid（只有这一个口径，不再分「合同额/实际额」两套）
    if unpaid is not None:
        _uv = f"{Decimal(str(unpaid)):.2f}"
        for hdr in ("未收款", "未收款金额（依据实际投资额）", "未收款金额（依据合同额）",
                    "未收款合计（按计费基数）"):
            k = c.col(hdr)
            if k and k in extra:
                extra[k] = _uv
    return extra


def _invoice_count_display(c, nodes) -> str:
    """开票笔数 = 源表值 + 界面新增（manual）节点数。

    2026-11-04 用户口径：「创建一个节点就同步那个项目的开票次数 +1」。
    · 导入时自动生成的汇总「合同款」不算（它代表整份合同，不是某一笔开票）；
    · 删除节点后这里现算会自然减回去，不需要额外回滚；
    · 源表值不是数字时原样返回，不擅自改写。
    """
    manual = sum(1 for n in (nodes or [])
                 if str(getattr(n, "source", "") or "").strip() == "manual")
    raw = str(getattr(c, "invoice_count", "") or "").strip()
    if not raw:
        return str(manual) if manual else ""
    try:
        base = int(float(raw))
    except Exception:
        return raw
    return str(base + manual)


_STD_OF_HDR_CACHE: dict[tuple, str] = {}


def _std_of_header(header: str) -> str:
    """按**源表表头原名**反查它被映射成了哪个标准列（如「规范状态」→ `progress`）。

    2026-11-20 事故：1.2.123 把「规范状态」加进 progress 别名后，这一列不再落进
    extra（x31），而逾期状态机仍用 `_contract_field(c, "规范状态")` 去 extra 里找 →
    永远读到空 → 全部合同被判「待审核」→ 首页逾期 0 份、逾期金额 0.00。
    「表格是什么样，导入就是什么样」不变，但读的地方必须知道它已经升级成标准列了。

    ⚠️ 2026-11-23：快照查不到时，再用**别名规则现算**（`_map_columns`）兜底。
    这样无论这列是不是在本次导入的表头里、快照有没有被覆盖，升级过的列都认得出。
    规则表是权威，快照只是加速。
    """
    ck = ("std", header)
    if ck in _STD_OF_HDR_CACHE:
        return _STD_OF_HDR_CACHE[ck]
    std = ""
    try:
        if _header_map_in_db():
            import repo_db
            # 库已下线，同一个表头在池之间的映射顺序不再有库里那一层
            got = repo_db.db.rows(
                "SELECT std FROM header_map WHERE raw=%s AND std IS NOT NULL "
                "ORDER BY company_id, pool_key, idx LIMIT 1", (header,))
            std = str(got[0]["std"]) if got else ""
        else:
            for d in L.lib_dirs(_pool_dir("ledger")) + L.lib_dirs(_pool_dir("main")):
                f = d / "_header_map.json"
                if not f.exists():
                    continue
                hm = json.loads(f.read_text(encoding="utf-8"))
                for h in (hm.get("raw_headers") or []):
                    if (str(h.get("std") or "").strip()
                            and str(h.get("raw") or "").strip() == header):
                        std = str(h["std"]).strip()
                        break
                if std:
                    break
    except Exception:
        std = ""
    if not std:
        try:
            _m = _map_columns([header])
            std = _m[0][1] if _m else ""
        except Exception:
            std = ""
    _STD_OF_HDR_CACHE[ck] = std
    return std


def _contract_field(c, header: str) -> str:
    """取源表某一列的原文（用于「规范状态」这类字段）。

    先看这一列是不是已经映射成标准列（读字段），再退回 extra 里的动态列（读 xN）。
    只读而不改数据：两种存放方式并存时以标准列为准，因为那是本次导入的意图。
    """
    std = _std_of_header(header)
    if std and hasattr(c, std):
        v = str(getattr(c, std) or "").strip()
        if v:
            return v
    k = c.col(header)
    if not k:
        return ""
    return str((getattr(c, "extra", None) or {}).get(k) or "").strip()


def _add_years(d, years: int):
    """按**自然年**加年：2021-12-07 + 2 年 = 2023-12-07。

    2026-11-09 用户口径：「直接在逾期时间+两年再算不就好了，2026 的两年不就是 2028 的
    同一天；采用固定天数每过四年就少一天，从闰年开始逾期就少两天。」

    所以不能用 730 天：
      · 跨 1 个闰年  → 固定 730 天会比自然年早 1 天
      · 跨 2 个闰年  → 早 2 天
    2 月 29 日起算的，目标年没有 2/29 → 落到 2/28（与诉讼时效那条口径一致）。
    """
    try:
        return d.replace(year=d.year + years)
    except ValueError:                      # 2 月 29 日 → 目标年无 2/29
        return d.replace(year=d.year + years, day=28)


def _retention_amount(nodes) -> Decimal:
    """质保金金额 = 名称含「质保金」的节点金额合计（2026-11-05 用户口径）。

    系统没有独立的质保金字段，来源就是节点；这里现算，避免和节点脱节。
    """
    return sum((n.amount for n in (nodes or []) if "质保金" in str(n.desc or "")),
               Decimal("0"))


def _overdue_status(c, nodes, unpaid: Decimal, base: Decimal, today):
    """按用户 2026-11-05 口径判「逾期状态」，返回 (状态, 说明, 逾期天数)。

    用户原话（微信，2026-11-05）：
      第一条  有竣工报告、两年内、已付 90% 的；没有竣工报告但已付超 90% 的 → 正常履约
      第二条  超过两年但未付 <10% → 质保金延期，按「竣工报告时间 + 2 年」算逾期时间
      第三条  实质已完工 / 已完工，不满两年但未付 >10% → 项目进度款逾期；
              有竣工报告按竣工报告时间算，没有的话时间空着、只标记状态

    判定顺序（顺序即优先级，先命中先返回）：

      ① 待审核        规范状态是 `/` —— 不判，等人工归类
      ② 已收清        未付 ≤ 0 —— 不管几年都不算逾期
      ③ 逾期          满两年 且 未付 > 10%（已付不足 90%）
      ④ 质保金延期    满两年 且 未付 ≤ 10%（剩下的就是质保金那部分）
      ⑤ 逾期预警      不满两年（或没有竣工报告）且状态含「实质已完工/已完工」且未付 > 10%
                      —— 性质是进度款逾期；天数有竣工报告才填，没有留空
      ⑥ 正常履约      其余

    「两年」一律以 **竣工验收日 + 2 年（自然年）** 为应付清之日；逾期天数从这一天起算。
    2026-11-09 起：固定 730 天改为自然年 —— 用户原话「2026 的两年不就是 2028 的同一天」，
    固定天数每跨一个闰年就少算 1 天。

    质保金条件（质保金 < 合同额 5% + 满两年 → 逾期）**已启用**，但只在合同真的
    有质保金节点（名称含「质保金」）时生效；一份都没有视为「未约定」，不参与判定。
    """
    gh = _contract_field(c, "规范状态")
    if not gh or gh.strip() in ("/", "／"):
        return "待审核", "规范状态为 /，需人工归类", None

    if unpaid <= 0:
        return "正常履约", "已收清", None

    acc = getattr(c, "acceptance_date", None)
    paid_off = base > 0 and unpaid <= base * Decimal("0.1")   # 未付 ≤10% 即「已付 ≥90%」

    # 有没有满两年（没有竣工报告就无从判断，按 null 处理）
    over_days = None
    if acc is not None:
        try:
            due = _add_years(acc, 2)          # 自然年：竣工日 + 2 年的同一天
            over_days = (today - due).days
        except Exception:
            over_days = None

    if over_days is not None and over_days > 0:          # ③④⑤ 满两年
        # 用户口径：「质保金没达总金额的 5% 且超过两年也算逾期」——已启用。
        # 但只对**真的约定了质保金**的合同生效：
        #   质保金金额取「节点名称含质保金」的合计；一份都没有 → 视为未约定，这条不适用。
        # 否则 252 条全都没有质保金节点，0 < 5% 恒成立，会把钱已收完的也判成逾期。
        ret = _retention_amount(nodes)
        if ret > 0 and base > 0 and ret < base * Decimal("0.05"):
            return ("逾期",
                    f"满两年，质保金 {ret:.2f} 不足合同额 5%（应留 {base * Decimal('0.05'):.2f}）",
                    over_days)
        if paid_off:
            return "质保金延期", f"满两年仍余 {unpaid:.2f}（未付 ≤10%，按质保金延期）", over_days
        return "逾期", f"满两年，未付 {unpaid:.2f} 超过合同额 10%", over_days

    # ⑤ 不满两年（或没有竣工报告）：进度款逾期 —— 只认「实质已完工 / 已完工」
    if ("实质已完工" in gh or "已完工" in gh) and not paid_off:
        if acc is not None:
            try:
                return ("逾期预警",
                        f"{gh}，进度款逾期（未付 {unpaid:.2f}，未满两年）",
                        (today - acc).days)
            except Exception as e:
                ACL.exc("_overdue_status", e)
        return ("逾期预警",
                f"{gh}，进度款逾期（未付 {unpaid:.2f}，无竣工报告、天数不详）", None)

    # ⑤-2 2026-11-09 用户口径（选 B）：规范状态「已完结」但**仍有欠款** → 逾期预警。
    # 「已完结」按业务含义应当钱已收完；还有未收说明没真正结清，只标状态提醒人工处理，
    # 不并入「逾期」—— 这类多数没有竣工验收日，证不了满两年，强行算逾期不成立。
    # 判据用「未收 > 0」，不套 10% 阈值（用户原话是「有欠款」，不是「欠超过 10%」）。
    if "已完结" in gh and unpaid > 0:
        if acc is not None:
            try:
                return ("逾期预警",
                        f"已完结但仍余 {unpaid:.2f}（竣工未满两年）",
                        (today - acc).days)
            except Exception as e:
                ACL.exc("_overdue_status", e)
        return "逾期预警", f"已完结但仍余 {unpaid:.2f}（无竣工报告、天数不详）", None

    # ⑥ 正常履约
    if acc is None:
        return "正常履约", f"无竣工验收日（当前状态：{gh}），未到验收节点", None
    if paid_off:
        return "正常履约", f"竣工不满两年（还差 {-over_days} 天满两年），已付超 90%", None
    return "正常履约", f"竣工不满两年（还差 {-over_days} 天满两年）", None


def _cell_show(raw, fallback: str) -> str:
    """一格该显示什么：原文是文字（「待定」）就用原文，否则用系统算出来的值。

    2026-11-21 一格里允许填文字之后，所有「从 Contract 对象取数展示」的地方都要过这一道 ——
    `amount` 在文字时是 Decimal(0)、日期在文字时是 None，直接格式化会把用户写的字吃掉。
    只判"是不是数字"，不判日期：日期原文可能是「2021-09」这种半精度，
    能解析出来的日期仍然以解析值为准（那是系统统一口径）。
    """
    s = str(raw or "").strip()
    if s:
        try:
            Decimal(s.replace(",", ""))
        except (ValueError, ArithmeticError):
            return s
    return fallback


def contract_brief(led, cfg, target, today: date) -> dict:
    """一行合同的展示数据。

    2026-11-13：`target` 可以是 **`Contract` 对象**（列表/导出/驾驶舱，推荐）或编号字符串
    （「按编号打开一条合同」的旧接口）。原因：源表编号允许重复（`CY-JL-2020-009` 有两条），
    按编号取会命中同一条 → 列表里两条显示成一样、节点还互相串。传对象则天然精确。
    """
    if isinstance(target, str):
        c = led.contract(target)
    else:
        c = target
    cid = c.contract_id
    _ref = int(getattr(c, "id", 0) or 0)
    nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(cid)
    # 收口：节点集合全系统只有一个定义（`Ledger.effective_nodes`）——
    # 有明细就排除「合同款」汇总节点。原来这段判断在 server / 文书 / 时效图各写一份，
    # 只有这里改了，另外两处没改（催款函拆过节点后金额翻倍的真实原因）。
    _counted = led.effective_nodes(c)
    # 逾期判定统一走 ledger.node_is_overdue：有应付日按应付日，无则按项目现实进度兜底
    # ⚠️ 只判 `_counted`（算数的节点）：汇总节点挂着整份未付，一起判会让"到期未付金额"翻倍
    od_nodes = [n for n in _counted if L.node_is_overdue(n, c, today)]
    # 用户口径：「质保金不纳入金额」→ 未付合计不含质保金节点
    # （台账里现存节点全是「合同款」，故此改动对既有数字零影响）。
    # 用户报「我都全部收款了怎么还是欠款」→ 同一份合同既有导入时自动生成的
    # 汇总节点「合同款」、又被手动拆成了明细节点（预付款/进度款/结算…）时，汇总节点是
    # 重复的老口径：明细节点全部收清后它仍在算未付（如 num1：明细 5 个节点全 PAID，
    # 汇总「合同款」仍留 23,678,299.73 未收）。→ **有明细就不算「合同款」**，
    # 与前端 `visibleNodes()` 的展示过滤、表格「节点」按钮计数保持同一口径。
    # （`_counted` 已在函数开头由 `led.effective_nodes(c)` 算好，这里不再重复一份）
    # 用户口径：合同的「已回款」就应该是**节点已收合计**。
    # 原来读源表「已回款金额」列 —— 手工建的合同没有那一列，永远显示空；
    # 同一张卡片上「未收款」是节点算的、「已回款」是读列，两处口径不一致。
    # 现在：有节点 → 按节点算；没节点（纯导入的老账）→ 仍读源表列，不受影响。
    #
    # 🚨 2026-11-06 修复（用户实测「加一个节点未收反而从 33,527 涨到 123,273」）：
    # 原写法 `_paid_nodes = Σ(_counted)`，而 `_counted` 在**存在明细节点时会排除
    # 「合同款」汇总节点**（见上一条 2026-10-22 的注释）。于是一旦有人在界面上加一个
    # 「进度款」节点，_detail 非空 → _counted 只剩这个新节点 → 源表原来那 123,273
    # 的已收款凭空消失，欠款被虚增。
    #
    # 正确语义：界面新增的节点是**追加的一笔**，不是把整份合同重拆一遍。
    #   已收 = 导入侧已收（明细合计，无明细则用「合同款」汇总/源表列） + 界面新增节点合计
    # 这样加节点只会让欠款变小（或不变），删掉自动回退。
    # 「已收」的三段拆解（导入明细 / 「合同款」汇总节点 / 源表列，再加手工节点）已经搬进
    # `ledger.contract_money` —— 上面那串历史注释里的口径与教训都随函数一起搬过去了。
    # 这里只取值，不再自己算：三份实现已经在 2026-11-09 让首页和驾驶舱差了 200 万。
    _money = L.contract_money(c, nodes)

    # 用户口径（原话：「欠款什么的就是以晨越合同金额为准」）：
    # 未收一律以「晨越合同金额」为基数，不再用「实际合同额（依据实际投资额）」。
    # 实测差异：CY-C0001 晨越 528,521.49 / 实际 475,669.34，已收 475,669.34
    #   → 旧口径未收 0，新口径未收 52,852.15（原数据里真实存在的差额）。
    # 没有晨越金额的合同（老数据/空列）仍按原来的节点口径走，不受影响。
    # 业务方口径（微信确认，用户指示「以左边的人说的为主」）：
    #   「1. 实际投资额   2. 回款/实际」
    #   → 未收、逾期判定、回款率的基数一律改用**实际合同额（依据实际投资额）**，
    #     晨越合同金额只在该列为空时兜底。
    # 历史沿革：2026-11-02 曾按「晨越合同金额为准」，现被本次口径覆盖。
    # 影响（252 条）：未收 1.028 亿 → 9192 万；已收清 40 条 → 70 条。
    # 回款率(实际) 的分母只认实际合同额（**不带晨越兜底**）—— 叫「实际」就只算实际。
    _amt_base = _dec_or_zero(getattr(c, "amount", ""))
    _paid_nodes = _money["paid"]
    _base_amt = _money["base"]
    unpaid = _money["unpaid"]
    # 新口径的逾期状态（规范状态 + 满两年 + 未收/质保金阈值）。
    # 先只做展示，KPI 仍走原来的节点口径，等用户核对完数字再切。
    _ovd = _overdue_status(c, _counted, unpaid, _base_amt, today)
    # _ovd = (状态, 说明, 逾期天数)；天数只在「逾期 / 质保金延期」时有值
    interest, _ = _interest_of(led, c, today, cfg)
    # 时效中断按**内部主键**取 —— 两池同编号时按编号会把另一份合同的
    # 催收动作算成本合同的时效中断，起算日一错，「时效剩余」列就错。
    li = led.last_interrupt_ref(c)
    _od_dates = [L.resolve_due_date(n, c) for n in od_nodes]
    base = min((d for d in _od_dates if d is not None), default=None)
    rem = statute_days_remaining(li, base, today, int(cfg.get("statute", {}).get("years", 3)))
    # 🚨 2026-11-13 修复（用户实测：驾驶舱「项目现实进度」筛选框 0 个取值、列表全显示「未登记」）：
    # `contract.progress` 这个正式列**从来没有被写入过**（252 行全空），
    # 真实进度一直存在源表「规范状态」列里（extra.x19：已完工 78 / 已完结 74 / 在建 71 / 实质已完工 29）。
    # 所以这里必须兜底到「规范状态」，否则 classify_progress 恒为 UNKNOWN → 一律「未登记」。
    # 口径说明：这与 `_overdue_status()` 取的是**同一个源字段**（它也读「规范状态」），
    # 逾期判定不经过本函数，改这里**不改变任何 KPI**，只影响展示与筛选下拉。
    prog = getattr(c, "progress", "") or _contract_field(c, "规范状态")
    # 展示 label：源表用「？」表示**进度未确定**（真实取值，非空值）——
    # 它对 classify_progress 仍是 UNKNOWN（不触发逾期，判定逻辑不动），
    # 但 tooltip 不能写成「未登记」（那会让人误以为台账漏填）。
    if str(prog).strip() in ("?", "？"):
        prog_label = "进度未确定（源表标注「？」）"
    else:
        prog_label = L.PROGRESS_STATE_CN.get(L.classify_progress(prog), "")
    # 没有源表原编号（手动登记）时回**显示编号**（001），不再回内部键 CY-0001 ——
    # 前端 contractLabel() 直接把这个字段显示给用户，回原始键就会出现「一份合同两个编号」。
    return {"id": getattr(c, "id", 0),
            "contract_no": getattr(c, "contract_no", "") or disp_contract_no(c.contract_id),
            "contract_id": c.contract_id, "name": c.name, "counterparty": c.counterparty,
            "cp_type": c.cp_type,
            # 口径修正：`amount` **永远是数值**（"0.00"），原文一律走 `amount_type`。
            # 原来这里是 `_cell_show(amount_raw, …)`，于是源表金额格写成「中标下浮率：25 %」时
            # `amount` 会变成那句文字 —— 同一个编号在两池分别返回 **0.00** 和 **文字**（实测 8 份，
            # lib1 有 amount_type 无 amount_raw、lib2 两个都有），后果三个：
            #   ① 按金额排序/筛选把文字当 0，位置飘；② 汇总求和抛异常按 0 算；
            #   ③ AI 清单里 `Decimal(amount)` 直接抛 → **那 8 份从清单独消失了**（静默少行）。
            # 显示不受影响：表格走 `fmtAmtCell`（读 amount_type 显示原文 + （0.00）），
            # 编辑卡与文书那两处仍各自 `_cell_show`，原文照旧看得到。
            "amount": f"{(c.amount if c.amount is not None else Decimal('0')):.2f}",
            "sign_date": (c.sign_date.isoformat() if c.sign_date
                          else getattr(c, "sign_date_raw", "") or ""),
            "acceptance_date": (c.acceptance_date.isoformat() if c.acceptance_date
                                else getattr(c, "acceptance_date_raw", "") or ""),
            "pay_term_days": (c.pay_term_days if c.pay_term_days is not None
                              else getattr(c, "pay_term_days_raw", "") or ""),
            "dispute_clause": c.dispute_clause, "status": c.status,
            "progress": prog, "progress_state": L.classify_progress(prog),
            "progress_label": prog_label,
            "progress_color": L.progress_color(prog),
            "source": getattr(c, "source", ""),      # "manual" → 主档序号后带「手」标
            # 负责人已取消，只回片区
            "zone": getattr(c, "zone", ""),
            "node_count": len(nodes), "overdue_count": len(od_nodes),
            # 节点明细随合同一起回传 —— 润达池 / 晨越池表格末尾的「节点」列
            # 二级菜单直接用这份数据渲染（无需为每个合同再发一次请求；474 份合同量级可接受）。
            "nodes": [{"node_id": n.node_id, "desc": n.desc,
                       "amount": f"{n.amount:.2f}", "paid_amount": f"{n.paid_amount:.2f}",
                       # 状态**现算**（`L.node_status`），不再回传库里的
                       # `n.status`。那个值只有巡检会刷新，不跑巡检就停在旧状态 ——
                       # 实测 500 份里 51 个节点与真实情况不符。派生值不落库，见 ledger.node_status。
                       "status": L.node_status(n, c, today),
                       "due_date": n.due_date.isoformat() if n.due_date else "",
                       "is_retention": _is_retention(n.desc),
                       # 已收款节点的收款凭证 PDF（`;` 分隔，前端按文件名列表渲染）
                       "paid_attachment": (getattr(n, "extra", None) or {}).get("paid_attachment", ""),
                       # 来源（import=导入生成 / manual=界面新增），抽屉里显示「导入/手动」标签
                       "source": (getattr(n, "source", "") or "import")} for n in nodes],
            "unpaid": f"{unpaid:.2f}", "interest": f"{interest:.2f}",
            "statute_remaining": rem,
            # ---------------------------------------------------------------
            # 用户口径：台账 18 栏全部可填可写回 → 列表也并排展示这 12 个
            # 台账原始列（原只在编辑卡可见）。一律原样回传字符串，格式化交给前端。
            "delivery_date": (c.delivery_date.isoformat() if c.delivery_date
                              else getattr(c, "delivery_date_raw", "") or ""),
            "interest_clause": c.interest_clause or "",
            "arbitrator": c.arbitrator or "",
            "amount_type": c.amount_type or "",
            "seq": getattr(c, "seq", ""),
            # 用户口径（选项 A）：源表压根没有「项目类型」这一列 —— contract.proj_type
            # 252 行全空，驾驶舱筛选框「共 0 个取值」。改取源表「行业类型」（idx=6 → extra.x3）：
            #   市政公用工程 185 / 房屋建筑工程 34 / 水利水电工程 24 / 机电安装 5 / 民用建筑 3 / 建筑行业 1。
            # 手工登记时填过 proj_type 的（如「监理 / 全过程」）仍优先显示自己填的值，不被覆盖。
            "proj_type": getattr(c, "proj_type", "") or _contract_field(c, "行业类型"),
            "amount_all": getattr(c, "amount_all", ""),
            "amount_cy": getattr(c, "amount_cy", ""),
            # 有节点时用节点合计（系统算）；但如果这一格原本写的是文字（「待定」），
            # 仍然显示原文 —— 用户口径「有文字就不联动」，不然他会以为系统把字吃了。
            "paid_amount": (_cell_show(getattr(c, "paid_amount_raw", ""), f"{_paid_nodes:.2f}")
                            if _counted else getattr(c, "paid_amount", "")),
            "invoice_unpaid": getattr(c, "invoice_unpaid", ""),
            # 这两列原来是源表「未收款(合同)/未收款(实际)」原值，和工作台算出的
            # unpaid 打架（209 条不一致）。系统只有「晨越合同金额 − 已收」一个未收口径，
            # 这里一并输出同一个数，避免同一份合同在两张表上出现两个欠款金额。
            "unpaid_by_contract": f"{unpaid:.2f}",
            "unpaid_by_invest": f"{unpaid:.2f}",
            # 回款率：有节点就按「已收 / 未收基数」重算（0~1 小数，前端自己乘 100）。
            # 🚨 2026-11-06 修：原来分母用 `c.amount`（实际合同额），而未收用的是 `_base_amt`
            # （晨越合同金额优先）——两者不是同一个基数，于是出现「回款率 100% 却还欠 3.35 万」。
            # 现在分子分母与 unpaid 完全同源：回款率 = 已收 / 未收基数。
            "collect_rate": ((f"{(_paid_nodes / _base_amt):.4f}" if _base_amt else "")
                             if _counted else getattr(c, "collect_rate", "")),
            # 与 collect_rate 同样**现算**。原来直读库值，没确认过收款的合同
            # 显示的是源表旧数（实测 500 条里 81 条与 collect_rate 不同源，id=255 存 0.26
            # 实际应为 0.263761），确认一笔收款后两个回款率会各走各的。
            # 分母只取「实际合同额」，与 _recalc_contract_money 的 collect_rate_actual 一致
            # （那一列没有晨越兜底 —— 叫「实际」就只认实际合同额）。
            "collect_rate_actual": ((f"{(_paid_nodes / _amt_base):.6f}" if _amt_base > 0 else "")
                                    if _counted else getattr(c, "collect_rate_actual", "")),
            # 用户口径：建一个节点 = 多一笔开票 → 开票笔数 = 源表值 + 界面新增节点数。
            # 导入生成的汇总「合同款」不计（它代表整份合同，不是一笔开票）；
            # 删除节点会自动减回来（这里每次现算，不落库，所以不存在算错累积）。
            "invoice_count": _invoice_count_display(c, nodes),
            # 新增：质保金金额（节点汇总）+ 逾期状态（新口径，仅展示，暂不动 KPI）
            "retention_amount": f"{_retention_amount(nodes):.2f}",
            "overdue_status": _ovd[0],
            "overdue_reason": _ovd[1],
            "overdue_days_new": ("" if _ovd[2] is None else str(_ovd[2])),
            # 天数从哪天起算 —— 前端只负责显示，不在页面上猜。
            #   届满 = 竣工验收日 + 2 年（逾期 / 质保金延期）；
            #   竣工 = 竣工验收日至今（逾期预警，未满两年）；
            #   空   = 没有天数或已收清。
            "overdue_days_basis": ("届满" if _ovd[0] in ("逾期", "质保金延期")
                                   else ("竣工" if _ovd[0] == "逾期预警" and _ovd[2] is not None
                                         else "")),
            # 名：`overdue_amount` → `past_due_amount`（节点级"到期未付金额"）。
            # 旧名与首页 KPI 的 `overdue_unpaid`（合同级）撞名，实测两者差 3,160 万；
            # 这一列只取 od_nodes 的未付合计，语义是"到期没付的节点钱"，不是合同级逾期。
            "past_due_amount": f"{sum((n.unpaid for n in od_nodes if n.unpaid > 0), Decimal('0')):.2f}",
            "zone": getattr(c, "zone", ""),
            # 5 个新字段原样透传。**不参与任何金额计算** ——
            # amount_orig 是源表「合同额（元）」原值，仅供排序/对账；
            # 未收与回款率的基数仍是 `_base_amt`（实际合同额优先），与这里无关。
            "amount_orig": getattr(c, "amount_orig", ""),
            "last_invoice_date": getattr(c, "last_invoice_date", ""),
            "province": getattr(c, "province", ""),
            "city": getattr(c, "city", ""),
            "district": getattr(c, "district", ""),
            # 动态列（导入自动扩容出的真实列）原样透出；key=台账列名，值=该行内容。
            "extra": _extra_with_computed(c, nodes, unpaid)}


def api_contract_detail(cid: str) -> dict:
    """单合同详情（节点/动作/草稿/利息）。

    ⚠️ 2026-10-15 全量自检：合同号不存在时 `led.contract()` 抛 LedgerError，被兜底成
    **HTTP 500**（"服务端出错" 的语义），前端只能看到原始技术串。现在返回与其它接口一致的
    `{ok:false, error}`（HTTP 200），前端按 ok 判定即可。"""
    # 🚨 2026-11-10 隔离测试补漏：这个接口原来**完全不判权限** ——
    # 龙岗账号直接 /api/contract?id=<光明合同> 能拿到完整合同（名称/金额/业主/节点）。
    # 它只加载润达池，而润达池对片区角色本应完全不可见，所以两道闸：
    #   ① 池闸：非 SEE_ALL_ROLES 一律拒绝（片区角色根本不该调这个接口）；
    #   ② 行闸：万一将来放开池，仍按 contract_id 再校验一次可见性。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _vis = _visible_cids()
    if _vis is not None and str(cid or "").strip() not in _vis:
        return {"ok": False, "error": f"合同不存在：{cid or '(空)'}——请核对合同编号。"}
    cfg, led = _load_all()
    today = date.today()
    try:
        c = led.contract(cid)
    except L.LedgerError:
        return {"ok": False, "error": f"合同不存在：{cid or '(空)'}——请核对合同编号，"
                                      f"或先在「台账与数据」登记该合同。"}
    interest, nodes = _interest_of(led, c, today, cfg)
    actions = [{"action_id": a.action_id, "node_id": a.node_id, "type": a.action_type,
                "plan_date": a.plan_date.isoformat(),
                "done_date": a.done_date.isoformat() if a.done_date else "",
                "executor": a.executor, "interrupt": a.statute_interrupt,
                "interrupt_effective": a.interrupt_effective,
                "confirmed_by": a.confirmed_by or "", "note": a.note,
                "attachment": getattr(a, "attachment", "") or ""}
               for a in sorted(led.actions_of(cid), key=lambda x: x.plan_date)]
    # 改成函数内 import。`drafts` 现在会 import 本模块（取 _fill_map 要的
    # _add_years / _overdue_status / _cell_show），模块级互相 import 会循环。
    # 依赖方向固定为 drafts → contracts，这里只是「顺手看一眼有没有草稿」。
    from api.drafts import api_drafts
    drafts = api_drafts(cid)
    return {"contract": contract_brief(led, cfg, cid, today), "nodes": nodes,
            "actions": actions, "drafts": drafts,
            "interest_total": f"{interest:.2f}"}


def _cid_seq(s) -> int:
    """编号 → 纯序号（`CY-0001` / `0001` / `1` 都算 1）；认不出返回 0。

    2026-11-27 用户口径：「档案编号不填直接输入应该是 001…往后延续；如果导入已有的
    001，再手动登记是不是默认 002」——所以**导入表里本来就写 `001` 这种纯数字档案编号
    也要参与排序**，否则自动号从 001 重新发一遍，和导入的 001 撞号。
    ⚠️ 只认「纯数字」或「CY-数字」；`CY-2023-LG-BL-001` 这种源表完整编号整串不匹配，
       里面的 2023 不会被当成序号（否则导一次表自动号就跳到 2024）。
    """
    t = str(s or "").strip()
    if not t:
        return 0
    m = re.fullmatch(r"CY-0*(\d+)", t, re.I)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r"0*(\d+)", t)
    return int(m.group(1)) if m else 0


def _pool_cid_rows(pool: str) -> list[dict]:
    """**当前池**已占用的编号，只取编号两列。

    用户口径（2026-11-27）：池与池数据隔离，编号按池独立，各自从 001 起 —— 不跨池顺延。
    池内必须唯一：原来「整池唯一」靠遍历库目录里的 `contracts.csv`，数据 2026-11-18
    搬进 MySQL 后磁盘上没有 csv → 循环恒为空，编号只按当前库顺延。现在按数据源取本池全量。

    2026-11-27：库下线后直接 `WHERE pool_key=%s`，不再 JOIN lib。

    ⚠️ 写路径必须 `unscope=True` 读全量，否则片区角色登记时会落到别人已占的号上。
    """
    import repo
    key = _norm_pool(pool)
    if repo.db_mode():
        import db as _db
        try:
            return [{"contract_id": r.get("contract_id") or "",
                     "contract_no": r.get("contract_no") or ""}
                    for r in _db.rows("SELECT contract_id, contract_no FROM contract "
                                      "WHERE pool_key=%s", (key,))]
        except Exception:
            return []
    out: list[dict] = []
    for dd in L.lib_dirs(_pool_dir(key)):
        f = dd / "contracts.csv"
        if f.exists():
            out.extend(repo.read_table(f, "contracts", unscope=True))
    return out


def _next_cid(ids) -> str:
    """**全系统唯一的自动编号生成器**：本池已有编号的最大序号 +1，纯数字三位（001、002…）。

    2026-11-28 用户口径：自动编号从生成 → 落库 → 接口 → 界面 → 导出 → 文书，全链路就是
    `001`，**内部也不带任何前缀**（原 `CY-0001` 的内部键已废）。编号模板只有一套 ——
    第一个池、第二池、企业自建池一律用这一套，池间各自从 001 起（数据隔离，不串号）。

    排序依据同时看 `contract_id` 与 `contract_no`：导入表里本来就写 `001` 这种纯数字
    档案编号也占号，手动登记因此落到 002（用户 2026-11-27 明确问过这一条）。
    ⚠️ `_cid_seq` 只认「纯数字」或历史 `CY-数字`；`CY-2023-LG-BL-001` 这类源表完整编号
    整串不匹配，里面的 2023 不会被当成序号（否则导一次表自动号就跳到 2024）。
    """
    max_seq = 0
    for s in ids:
        max_seq = max(max_seq, _cid_seq(s))
    return f"{max_seq + 1:03d}"


def api_add_contract(data: dict) -> dict:
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 多池：登记可以落到任意池（池1/池2/企业自建池），按 key 定位目录。
    # ⚠️ 必须校验池归属：非法 key 原来会被 _norm_pool 兜底成 ledger，
    #    于是一条"池不存在"的请求会静默写进池1（回归实测出 6 条垃圾合同）。
    _raw_pool = str(data.get("pool") or "").strip()
    _pool_now = _norm_pool(_raw_pool)
    _known = {p["key"] for p in _pools_for(_current_company_id())}
    if _raw_pool and _pool_now not in _known:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    # 用户口径：「所有栏都不是必填项，输入好内容点按钮就能上传」。
    # 原来强制「项目名称」——现在也放开：名称空时自动命名为「未登记-<自动编号>」，
    # 保证主档仍可识别、可排序，也不会出现空标题行。
    # （合同编号本来就由服务端自动顺延，前端不传。）
    # 日期 / 金额仅在**填了**时才校验，留空一律放行（口径同上，不再硬性要求）。
    if str(data.get("sign_date", "")).strip():
        try:
            date.fromisoformat(str(data["sign_date"]))
        except Exception as e:
            return {"ok": False, "error": f"日期格式错误: {e}"}
    if str(data.get("amount", "")).strip():
        try:
            Decimal(str(data["amount"]))
        except Exception as e:
            return {"ok": False, "error": f"金额格式错误: {e}"}
    # 片区改为动态字典（`_zone_values`），**任何非空值都合法** ——
    # 不再是固定 8 项，所以这里只做归一（占位写法→无片区）和长度保护，不做白名单拒绝。
    _z = L.normalize_zone(str(data.get("zone", "") or ""))
    if len(_z) > 32:
        return {"ok": False, "error": f"所属片区名太长（{len(_z)} 字），最多 32 字"}
    # 2026-12-09 用户口径：「区」和「所属片区」是一件事，登记卡不再开放片区栏。
    # 这里做**后端归一**：没给片区、但给了区 → 片区=区（权限按 zone 过滤，必须补上，
    # 否则新登记的合同片区为空，片区经理根本看不到）。给了片区就尊重原值。
    data = dict(data)
    _dist = str(data.get("district", "") or "").strip()
    if not _z and _dist:
        _z = L.normalize_zone(_dist)
    # 反向也补：只给了片区、没给区 → 区＝片区。否则智能体建的合同在台账「区」列上是空的，
    # 用户会以为登记漏了（2026-12-09 实测：用户就是这么以为的）。
    if _z and not _dist:
        data["district"] = _z
    data["zone"] = _z
    # 2026-12-04 用户口径：登记时只填了「实际合同额」、没填「合同额（元）」，
    # 台账「合同额（元）」列就一直显示 "/"（那是源表原值 amount_orig，不会跟着实际合同额走）。
    # 这里留空时用实际合同额补上：只影响这一列的显示/排序，**不动任何业务口径**
    # （基数仍是 amount＝实际合同额）。两栏都填了则尊重用户填的值。
    if not str(data.get("amount_orig", "") or "").strip() and str(data.get("amount", "") or "").strip():
        data["amount_orig"] = str(data["amount"])
    # 非经营部/超管 录入的合同**自动归到自己名下**（owner=自己），
    # 否则新建完他自己看不到这条（owner 为空只有经营部可见）。
    _s = repo.current_session()
    # 片区没填 → 用当前账号归属的片区（项目负责人/片区经理都可能是这种情形），
    # 否则片区经理看不到"片区内项目负责人写入的数据"（片区为空只对经营部可见）
    if not str(data.get("zone", "") or "").strip() and _s.zones:
        data["zone"] = _s.zones[0]
    cfg_cols = L.CONTRACT_COLS
    # 库概念下线，手工登记直接落**当前池**（`contract.pool_key`）。
    # 旧的「lib 留空 → 落到池根 → 整表写回把该库其余合同全删」那段事故史（2026-11-06）
    # 随库一起作废：现在作用域恒为 (企业, 池)，没有"落错容器"这回事。
    _d_led = _pool_dir(_pool_now)
    path = _d_led / "contracts.csv"
    # 动态列（2026-10-20）：登记时一并接受动态列值；写盘表头保留既有动态列。
    ext_keys = _ext_col_keys("contracts")
    # 读 → 查重 → 追加 → 写，整段持台账写锁 + 原子落盘（2026-10-15：并发登记会丢行/写坏表）
    with L.ledger_write_lock():
        rows = repo.read_table(path)
        # 原来这里遍历库目录读 `contracts.csv` 拼「整池行」，
        # 但数据 2026-11-18 起全在 MySQL、磁盘上没有 csv → 恒为空，
        # 编号实际只按**当前库**顺延；同一池内两个库会各发一遍 001。
        # 现在编号的唯一依据 = `_pool_cid_rows(pool)`（**当前池**所有库，按池独立）。
        _pool_rows = _pool_cid_rows(_pool_now)
        typed = str(data.get("contract_id", "") or "").strip()
        # 用户口径：界面已删「合同编号」框 → 一律自动顺延。
        # 自动编号 = 纯数字 001、002…（内部也不带前缀）。
        # 若调用方**显式**传了编号（命令行/接口脚本），仍尊重传入值 —— 只在留空时自动分配。
        if typed:
            cid = typed
        else:
            cid = _next_cid([r.get(k) for r in (_pool_rows or rows)
                             for k in ("contract_id", "contract_no")])
            exist = {str(r.get("contract_id", "")) for r in (_pool_rows or rows)}
            cid = _alloc_cid(cid, exist)      # 撞号顺延：与导入共用同一条逻辑，别留第二份
        # 查重带「显示编号反推」：填 39 而台账已有 CY-0039 时，不能再长出一条重复合同。
        # 自动编号查**当前池全量**（`_pool_rows`），显式传编号仍只查当前库 ——
        # 导入脚本会按源表原编号写，两个池用同一个源编号是既有事实，不能拦。
        _dup_src = (_pool_rows if (not typed and _pool_rows) else rows)
        dup = _alias_hit(cid, (r.get("contract_id", "") for r in _dup_src))
        if dup is not None:
            if typed:
                same = "" if dup == cid else f"（台账键 {dup}）"
                return {"ok": False, "error": f"合同编号已存在: {cid}{same}"}
            return {"ok": False, "error": f"自动编号冲突: {cid}"}
        row = {k: str(data.get(k, "") or "") for k in cfg_cols}
        row["contract_id"] = cid
        if str(data.get("amount", "")).strip():
            row["amount"] = f"{Decimal(str(data['amount'])):.2f}"
        else:
            row["amount"] = ""
        # 动态列值原样写入（未填即空）
        for k in ext_keys:
            row[k] = str(data.get(k, "") or "")
        # 新增 12 栏也接受界面传入（全栏可填）—— 金额/整数列归一化，
        # 日期列按可得精度规范化（与导入/台账修改同口径），失败即留空不阻断登记。
        for nc in _AMOUNT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = f"{Decimal(_num_norm(row[nc]) or '0'):.2f}"
                except Exception:
                    row[nc] = ""
        for nc in _INT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = str(int(Decimal(_num_norm(row[nc]) or "0")))
                except Exception:
                    row[nc] = ""
        for df in _DATE_FIELDS:
            if df != "sign_date" and str(row.get(df, "")).strip():
                row[df] = _date_norm(row[df])
        # 所有栏非必填 —— 名称留空时自动命名，保证列表里认得出是哪条
        # 名字里用**显示编号**（001），别把内部键 `CY-0001` 露给用户看
        if not str(row.get("name", "") or "").strip():
            row["name"] = f"未登记-{disp_contract_no(cid)}"
        # 用户口径：「库里现有 145，新建就是 146」——
        # 序号留空时按**本库现有最大序号 + 1** 顺延（非数字序号忽略）。
        if not str(row.get("seq", "") or "").strip():
            _nums = [int(str(r.get("seq", "")).strip())
                     for r in rows if str(r.get("seq", "")).strip().isdigit()]
            row["seq"] = str((max(_nums) + 1) if _nums else 1)
        row.setdefault("dispute_clause", "LITIGATION")
        row.setdefault("status", "ACTIVE")
        if not row.get("cp_type"):
            row["cp_type"] = "ORGAN"
        row["source"] = "manual"      # 界面手动登记 → 主档序号后带「手」标（2026-10-16）
        row["company_id"] = _current_company_id()   # 企业归属
        rows.append(row)
        repo.write_csv(path, L.merge_ledger_header(cfg_cols, path, ext_keys), rows)
    # 用户口径：**不建证据专卷目录**（原件在现实里管理；主档数据 + 动作留痕已足够）。
    # 原 `(ROOT / "合同档案" / cid).mkdir(exist_ok=True)` 已删除
    # （2026-10-15 用户口径：原件现实管理，系统不再建合同档案目录）。
    return {"ok": True, "contract_id": cid, "auto_key": not typed}


def _header_map_file(d=None) -> Path:
    """表头快照文件路径 —— **每个池各一份**（2026-10-23 修正）。

    原实现全局只有一份，注释理由写的是「两个池共用同一张导入表头」。
    用户实测反驳了这个前提：润达池导入的是全过程明细表、晨越池导入的是项目收款分析表，
    两池表头本来就不同；全局一份会**互相覆盖**，导致登记卡的栏位跟选哪个池无关
    （用户原话：「这模块你和我说本来就是池映射？」）。
    现在按池各自落一份：`台账/_header_map.json` 与 `台账/主表池/_header_map.json`。
    """
    base = Path(d) if d is not None else L.LEDGER_DIR
    return base / "_header_map.json"


def _header_map_in_db() -> bool:
    """表头字典是否走数据库 —— 与存储层同一个开关（`HTCS_DB=mysql`）。"""
    try:
        import repo
        return bool(repo.db_mode())
    except Exception:
        return False


def _scope_of_dir(dir_path=None) -> tuple[str, str]:
    """表目录 → (池 key, 企业)。**「路径 → 作用域」的唯一入口**。

    2026-11-27 库概念下线：原来是 `_lib_id_of_dir()`（目录 → lib.id），一池一库时
    这一步等于把池名绕一圈再查回来，纯冗余。现在直接得到 (池, 企业)，
    `header_map` / `ext_col` 都按这对键读写。
    """
    import repo_db
    base = Path(dir_path) if dir_path is not None else L.LEDGER_DIR
    try:
        pool = repo_db.pool_of(base / "contracts.csv")
    except Exception:
        pool = "ledger"
    return pool, repo_db.pool_scope(pool)


def _load_raw_headers(d=None) -> list[dict]:
    """读导入表**全量原始表头** → `[{idx, raw, std}]`（按源表列序，含未映射到台账的列）。

    这是「卡片全量渲染」（2026-10-17 用户口径）的数据源：两张表卡片要按
    **导入表表头**全量露栏，而不是只露能写台账的那几栏。
    `std` = 该列命中的台账标准列名（未命中 = ""）；`raw` = 源表表头原文。
    缺失 / 损坏 / 形状不对 → `[]`（沿用附属文件容错优先，绝不抛错）。
    兼容旧快照（v1 无 `raw_headers`）→ 用 `columns` 反推（只剩已映射列，顺序按首次出现）。

    2026-11-14：MySQL 模式唯一来源是 `header_map` 表；文件分支仅给 CSV 兼容模式。
    """
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool:
            return []
        try:
            where, args = ["pool_key=%s"], [pool]
            if cid:
                where.append("company_id=%s")
                args.append(cid)
            rows = repo_db.db.rows(
                "SELECT idx, raw, std FROM header_map WHERE " + " AND ".join(where)
                + " ORDER BY idx, id", tuple(args))
        except Exception:
            return []
        out: list[dict] = []
        for row in rows:
            raw_name = str(row.get("raw") or "").strip()
            if not raw_name:
                continue
            out.append({"idx": int(row.get("idx") or 0), "raw": raw_name,
                        "std": str(row.get("std") or "")})
        return out
    try:
        with _header_map_file(d).open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    rhs = data.get("raw_headers")
    if isinstance(rhs, list):
        for item in rhs:
            if not isinstance(item, dict):
                continue
            raw = str(item.get("raw", "") or "").strip()
            if not raw:
                continue
            try:
                idx = int(item.get("idx", len(out)))
            except Exception:
                idx = len(out)
            out.append({"idx": idx, "raw": raw, "std": str(item.get("std", "") or "")})
        if out:
            return out
    # 兼容 v1：无 raw_headers → 由 columns 反推（只含已映射列）
    cols = data.get("columns")
    if isinstance(cols, dict):
        for std, names in cols.items():
            if not isinstance(std, str):
                continue
            vals = names if isinstance(names, list) else ([names] if names else [])
            for nm in vals:
                nm = str(nm or "").strip()
                if nm:
                    out.append({"idx": len(out), "raw": nm, "std": std})
    return out


# 中文表头 → 台账标准列 的别名映射（Excel / ERP 导出列名兼容）
_HEADER_ALIASES = {
    "seq": ["seq", "序号"],
    "contract_id": ["contract_id", "合同编号", "合同号", "合同编码", "项目编号",
                    "档案编号", "档案号", "档案编码"],
    "name": ["name", "项目名称", "合同名称", "项目/合同名称", "项目", "工程名称"],
    "counterparty": ["counterparty", "甲方全称", "对方名称", "业主", "甲方", "客户名称",
                     "欠款单位", "付款方", "业主单位", "建设单位", "甲方单位",
                     # 工程类表常用这些词指甲方，原来不在别名里 →
                     # 预演时整列标黄，用户每次都要手点一次才认得出。
                     "发包人", "发包单位", "发包方", "招标人", "委托方", "委托单位"],
    "cp_type": ["cp_type", "业主类型", "对方类型", "甲方类型"],
    "amount": ["amount", "合同金额", "金额", "应付金额", "应收金额", "节点金额",
               "未付金额", "结算金额", "欠款金额", "合同总额", "合同总金额",
               "合同额", "合同价款", "合同价",
               "实际合同额"],
               # 🚨 2026-10-24：「投资额 / 总投资 / 总投资额」**已移除**。
               # 病因：源表同时有「总投资（万元）」和「合同额（元）」时，匹配按列序取第一个命中的，
               #   总投资在前 → 合同金额被填成项目总投资，而且单位是万元当元用（差 1 万倍）。
               #   实测：全过程 16 条、咨询 4 条、项目管理 13 条的合同金额全错。
               # 总投资不是合同额，宁可不映射（留空 + 作为动态列保留），也不能错填。   # ⚠️ 2026-10-17：「全部合同金额」「晨越合同金额」已移出本列，
                                #    它们各有专属列 amount_all / amount_cy（见下方 + _RAW_HEADER_ALIASES）
                                # 充「合同额/合同价款/合同价/投资额/总投资」等常见写法，
                                #    避免金额列名不在白名单导致整列金额被静默丢弃。
    "sign_date": ["sign_date", "签订日期", "签约日期", "合同签订日期",
                  "合同签订时间", "签订时间", "签约时间"],
    "delivery_date": ["delivery_date", "交付日期", "交付日"],
    "acceptance_date": ["acceptance_date", "验收合格日", "验收日期", "验收合格日期",
                        # 用户口语与源表实际写法是「竣工验收日」（不带"期"），
                        # 表里原来只有「竣工验收日期/竣工验收时间/竣工验收报告时间」，
                        # 差一个字就整列映射不上 → 验收日全空、逾期永远算不出来。
                        # 与 2026-10-26「竣工报告时间」是同一个坑的另一个写法。
                        "竣工验收日",
                        "竣工验收报告时间", "竣工验收日期", "竣工验收时间", "验收报告时间",
                        # 源表实际写的是「竣工报告时间」（原文有换行），原来没这个词 →
                        # 被当动态列存进 x13，导致竣工验收日全空、逾期永远算不出来（实测 299 条全"未逾期"）
                        "竣工报告时间", "竣工报告日期", "竣工日期", "竣工时间",
                        "验收合格时间", "实际竣工日期"],
    "pay_term_days": ["pay_term_days", "约定付款期限", "付款期限", "账期", "付款天数"],
    "interest_clause": ["interest_clause", "逾期利率条款", "逾期利率", "利息条款"],
    "dispute_clause": ["dispute_clause", "争议解决", "争议解决方式"],
    "status": ["status", "状态", "合同状态"],
    "node_id": ["node_id", "节点编号", "节点", "节点号"],
    "desc": ["desc", "节点描述", "描述", "摘要", "说明", "款项说明", "款项内容"],
    "due_date": ["due_date", "应付日", "到期日", "应付款日", "应付日期"],
    "invoice_no": ["invoice_no", "发票号", "发票号码"],
    "paid_amount": ["paid_amount", "已付金额", "已回款", "已回款金额", "已收款",
                    "回款金额", "回款额", "累计回款", "已回款额", "实收回款"],
    # 补「规范状态」—— 源表（晨越那张）用这个词表示进度，原来不在别名里，
    # 结果整列落进 extra（x20），progress 列 250 条全空，靠 contract_brief 里一条兜底读它，
    # 属"擦边"：功能能用，但字段是空的，导出/筛选/别的模块都得各自兜一次。
    "progress": ["progress", "项目现实进度", "项目进度", "现实进度", "工程进度",
                 "规范状态", "进度状态"],
    # --- 2026-10-17 用户口径：导入表全量表头扩为台账真实列（全栏可填可写回）---------
    # 这些列的**原始表头带括号附注，归一化后会互相撞名**（如两列「未收款金额（依据…）」
    # 都会 `_hkey` 成「未收款金额」），所以它们主要在 `_RAW_HEADER_ALIASES` 用**表头原文**
    # 精确命中；这里保留的别名只放「归一化后不与其他列冲突」的写法，供异写表头兜底。
    "proj_type": ["proj_type", "项目类型"],
    "amount_all": ["amount_all", "全部合同金额"],
    "amount_cy": ["amount_cy", "晨越合同金额"],
    "invoice_unpaid": ["invoice_unpaid", "已开票未回款", "开票未回款"],
    "unpaid_by_contract": ["unpaid_by_contract"],     # ⚠️ 原文带括号 → 见 _RAW_HEADER_ALIASES
    "unpaid_by_invest": ["unpaid_by_invest"],         # ⚠️ 同上
    "collect_rate": ["collect_rate", "回款率"],
    "collect_rate_actual": ["collect_rate_actual", "实际回款率"],   # ⚠️ 「回款率（实际）」归一化撞名 → 见原文表
    "invoice_count": ["invoice_count", "开票笔数", "总开票次数", "开票次数", "累计开票次数"],
    # --- 2026-11-20：源表有列、系统原本只在 extra 里的 5 列 -----------------------
    # ⚠️ 「合同额」这个别名**绝不能**放进 amount_orig —— `_hkey` 会剥掉尾部括号，
    #    「合同额（元）」归一化后就是「合同额」，加进来会把实际合同额那列抢走（基数就错了）。
    #    这一列只能靠下面的 `_RAW_HEADER_ALIASES` 原文精确命中。
    "amount_orig": ["amount_orig", "原合同额"],
    "last_invoice_date": ["last_invoice_date", "最后一次开票时间", "最后开票时间", "末次开票时间"],
    "province": ["province", "省", "省份"],
    "city": ["city", "市", "城市"],
    "district": ["district", "区", "区县"],
    "zone": ["zone", "所属片区", "片区"],
}


# 源表里有好几列的表头**只有括号附注不同**，而 `_hkey` 会剥掉尾部括号，
# 归一化后 LUT 里只会留下一个 —— 另一列必然匹配失败或被抢走。这一层在 `_hkey` **之前**
# 用「去掉星号冒号后的表头原文」精确命中，专治这类撞名（也让新列在源表标准写法下必定命中）。
# ⚠️ 匹配优先级：原文精确 > `_hkey` 精确 > `_hkey` 前缀。
_RAW_HEADER_ALIASES = {
    "序号": "seq",
    "项目名称": "name",
    # （真实表格）：别名层命中不了的写法，用原文精确锁死
    "档案编号": "contract_id",
    "回款金额": "paid_amount",
    "总开票次数": "invoice_count",
    "实际回款率": "collect_rate_actual",
    "项目类型": "proj_type",
    "业主单位（甲方单位）": "counterparty",
    "合同签订时间": "sign_date",
    "竣工验收报告时间": "acceptance_date",
    "全部合同金额": "amount_all",
    "晨越合同金额": "amount_cy",
    "实际合同额（依据实际投资额）": "amount",
    "已回款金额": "paid_amount",
    "已开票未回款": "invoice_unpaid",
    "未收款金额（依据合同额）": "unpaid_by_contract",
    "未收款金额（依据实际投资额）": "unpaid_by_invest",
    "回款率": "collect_rate",
    "回款率（实际）": "collect_rate_actual",
    "开票笔数": "invoice_count",
    "项目现实进度": "progress",
    "所属片区": "zone",
    # 这 5 列必须用「表头原文」锁死，不能只靠归一化别名。
    # 「合同额（元）」剥掉括号就是「合同额」，而 amount 的别名里有「合同额」——
    # 不锁原文的话它会被当成实际合同额，基数整体错 54 万（id=255 实测）。
    "合同额（元）": "amount_orig",
    "最后一次开票时间": "last_invoice_date",
    "省": "province",
    "市": "city",
    "区": "district",
}


# 金额类新列（按数值归一化，补 2 位小数）；比率类存小数、原样保留字符串。
_AMOUNT_NEW_COLS = ("amount_all", "amount_cy", "paid_amount", "amount_orig", "invoice_unpaid",
                    "unpaid_by_contract", "unpaid_by_invest")
# 整数类新列（开票笔数等）
_INT_NEW_COLS = ("invoice_count",)
_DATE_FIELDS = ("sign_date", "delivery_date", "acceptance_date", "last_invoice_date",
                "due_date", "request_date")


# 前缀命中必须排除的「不是同一个东西」的写法（2026-11-20 实测发现的真错）：
# 「发包人联系人」「建设单位联系人及电话」都以「发包人/建设单位」开头，前缀匹配会把
# 联系人姓名/电话当成**甲方名称**写进 counterparty，台账上甲方就变成「张三 13800000000」。
# 这类列一律只认精确匹配，宁可留在「没认出来」里让用户自己指认（数据仍作为普通列保留）。
_HDR_NO_PREFIX: tuple[str, ...] = (
    "联系人", "联系电话", "电话", "手机", "邮箱", "地址", "代表", "负责人", "项目经理",
    "经办人", "身份证", "账号", "帐号", "账户", "开户", "税号", "邮编", "传真", "备注", "说明",
)


def _hkey(s: str) -> str:
    """表头归一化：去空白/换行、去尾部标点与括号附注（如「合同金额（元）」「甲方全称（业主）」），
    统一小写，用于别名匹配。"""
    s = str(s or "").strip().replace("\n", "").replace("\r", "").replace(" ", "")
    s = re.sub(r"[*：:]+$", "", s)
    for _ in range(3):                         # 反复剥离尾部括号附注（可能有多层）
        t = re.sub(r"[（(][^（()）]*[)）]$", "", s)
        if t == s:
            break
        s = t.strip()
    s = re.sub(r"[*：:]+$", "", s)
    return s.lower()


# 同一标准列在表里出现多个候选时（项目汇总表常见「全部合同金额 / 晨越合同金额 / 实际合同额」三列），
# 按此优先级取列；未列出的标准列一律「首个出现者胜出」。
# 金额取「实际合同额（依据实际投资额）」：用户表里的「未收款金额」与「回款率」都以此口径计算。
_COL_PREFERENCE: dict[str, list[str]] = {
    "amount": ["实际合同额", "结算金额", "合同金额", "应收金额",
               "合同总金额", "合同总额", "金额", "欠款金额", "未付金额", "节点金额", "应付金额"],
}


def _hkey_raw(s: str) -> str:
    """表头**原文**归一化：只去空白/换行/星号冒号、统一括号与大小写，**保留括号附注**。

    与 `_hkey`（会剥掉尾部括号）的区别是本函数用于「原文精确匹配层」——
    源表里「未收款金额（依据合同额）」「未收款金额（依据实际投资额）」只有括号里不同，
    用 `_hkey` 会撞成一个键；保留括号才能把这两列区分开。
    """
    s = str(s or "").strip().replace("\n", "").replace("\r", "").replace(" ", "")
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[*：:]+$", "", s)
    return s.strip().lower()


def _map_columns(header_row: list[str]) -> list[tuple[int, str]]:
    """表头行 → [(列位置, 台账标准列名)]；同一标准列只取一列。

    匹配三轮：① **表头原文精确命中**（`_RAW_HEADER_ALIASES`，专治「未收款金额（依据合同额）」
    这类归一化后撞名的列）；② 归一化后精确命中别名；③ 前缀命中（别名长度≥3，长别名优先），
    以容忍「合同编号/编号」「甲方全称（业主单位）」这类带注记的表头。
    同一标准列命中多列时，先按 `_COL_PREFERENCE` 取，再按列序取首个。
    """
    alias_lut: dict[str, str] = {}
    for std, aliases in _HEADER_ALIASES.items():
        for a in aliases:
            alias_lut.setdefault(_hkey(a), std)
    prefix = sorted(((k, v) for k, v in alias_lut.items() if len(k) >= 3),
                    key=lambda x: -len(x[0]))
    # 表头原文 LUT（去空白/星号冒号，但**保留括号附注**）
    raw_lut: dict[str, str] = {}
    for raw, std in _RAW_HEADER_ALIASES.items():
        raw_lut.setdefault(_hkey_raw(raw), std)
    hits: list[tuple[int, str, str]] = []          # (列位置, 标准列, 命中的别名 key)
    for i, cell in enumerate(header_row or []):
        k = _hkey(cell)
        if not k:
            continue
        # ① 原文精确（保留括号）优先
        rk = _hkey_raw(cell)
        std = raw_lut.get(rk)
        hit_key = rk
        if not std:
            # ② 归一化精确（去括号）
            std = alias_lut.get(k)
            hit_key = k
        if not std:
            # ③ 前缀（含联系方式的列不参与：见 _HDR_NO_PREFIX）
            if not any(x in k for x in _HDR_NO_PREFIX):
                for ak, astd in prefix:
                    if k.startswith(ak):
                        std, hit_key = astd, ak
                        break
        if std:
            hits.append((i, std, hit_key))
    out: list[tuple[int, str]] = []
    for std in dict.fromkeys(s for _i, s, _k in hits):     # 保持标准列在表里的出现顺序
        cand = [(i, k) for i, s, k in hits if s == std]
        pref = _COL_PREFERENCE.get(std)
        if pref and len(cand) > 1:
            def rank(c: tuple[int, str]) -> tuple[int, int]:
                k = c[1]
                for pi, p in enumerate(pref):
                    if k == p or k.startswith(p) or p.startswith(k):
                        return (pi, c[0])
                return (len(pref), c[0])
            cand.sort(key=rank)
        out.append((cand[0][0], std))
    return sorted(out, key=lambda x: x[0])


def _alloc_cid(base: str, exist_ids: set[str]) -> str:
    """自动编号撞车时顺延到下一个空闲号（只认纯数字）。

    序号来自「按未收款金额降序」的排名，换一份表（如不同片区表）同一个序号会对应
    不同项目；此时若沿用同一编号，会把新项目当成「已存在」静默丢掉。故撞车即顺延。
    非纯数字的 base（源表自带编号 `HT-2026-001` 等）原样返回，由 `_dedup_any_cid` 兜底。
    """
    if base not in exist_ids:
        return base
    m = re.fullmatch(r"(\d+)", str(base or "").strip())
    if not m:
        return base
    width = len(m.group(1))
    start = int(m.group(1))
    for k in range(1, 2000):
        cand = f"{start + k:0{width}d}"
        if cand not in exist_ids:
            return cand
    return base


def _pool_rows(pool: str, table: str = "contracts") -> list[dict]:
    """整池的数据行，用于自动编号，避免两个池撞号。"""
    base = _pool_dir(pool)
    if repo.db_mode():
        return _db_pool_rows(pool, table)
    out: list[dict] = []
    for dd in L.lib_dirs(base):
        f = dd / (table + ".csv")
        if f.exists():
            out.extend(_read_csv_dicts(f, unscope=True))
    return out


def _row_sort_key(c):
    """表格行排序键（2026-10-29 修）：**按源表「序号」的数字大小排**。

    为什么改：台账页/主表池表显示的是源表序号，但原来按合同编号 `_pool_sort_key` 排序 ——
    自动编号是按导入顺序发的，和源表序号没有任何对应关系，于是表格里出现
    「65 → 6 → 68」这种明显的乱序（用户当场截图指出，看着像丢行）。
    序号非数字（空/「小计」等）一律排最后，同类内再按合同编号稳定排序。
    """
    s = str(getattr(c, "seq", "") or "").strip()
    if s.isdigit():
        return (0, int(s), _pool_sort_key(getattr(c, "contract_id", "")))
    return (1, 0, _pool_sort_key(getattr(c, "contract_id", "")))


def _pool_sort_key(cid: str):
    """合同编号排序键：纯数字优先按数值（1、2、3…10 而不是 1、10、100…），
    其余按历史 `CY-####` → 字符串 的自然顺序。

    2026-10-22：字符串排序会把 10 排到 2 前面，所以纯数字必须先按数值比。
    2026-11-28：自动编号已统一成纯数字，`num{n}` 前缀不再产生，对应分支删除；
    `CY-` 分支只服务旧安装/旧备份里的历史数据（显示为 001，排序仍按数值）。"""
    s = str(cid or "").strip()
    if re.fullmatch(r"\d+(?:\.0+)?", s):
        return (0, int(float(s)), "")
    m = re.fullmatch(r"CY-0*(\d+)", s, re.I)               # 历史自动编号 CY-0001（兼容）
    if m:
        return (1, int(m.group(1)), s)
    return (3, 0, s)


def api_pool_contracts_any(q: dict | None = None) -> dict:
    """GET /api/pool_contracts?pool=<key>&lib=<库> —— 任意池的合同列表（2026-11-10 多池）。

    与 `/api/contracts`（池1）、`/api/rm_contracts`（池2）返回同结构，
    前端因此可以用同一套渲染逻辑显示"企业自建池"。行级权限与其它接口同源。
    """
    q = q or {}
    _raw_pool = str(q.get("pool") or "").strip()
    # 先按**池名**精确匹配（用户改过名的池，名字才是准的），再按 key 归一。
    # 原来直接 _norm_pool 会把不认识的中文名一律归到金泽池 —— `?pool=池2` 拿到 250 条金泽数据，
    # 不报错、只是数错了；池不存在时也必须报错，不能悄悄回落。
    _named = {p["name"]: p["key"] for p in _pools_for()}
    _keys = {p["key"] for p in _pools_for()}
    # ⚠️ 这里的两个中文旧名只做**兼容兜底**，不是显示文案：新池名走上面的 `_named` 动态匹配，
    #    所以用户把池改名后依然能按新名字路由到正确 key。删掉旧名会让老缓存页面传旧名时
    #    被 `_norm_pool` 静默归到 ledger（数错但不报错），所以保留。
    _aliases = _keys | set(_named.keys()) | {"ledger", "main", "主表池", "晨越池"}   # noqa: POOLNAME
    if _raw_pool and _raw_pool not in _aliases:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if _raw_pool and _raw_pool in _named:
        pool = _named[_raw_pool]
    else:
        pool = _norm_pool(_raw_pool)
    d = _pool_dir(pool)
    cfg = config_loader.load_config(ROOT)
    led = L.load_ledger(d)
    today = date.today()
    vis = _visible_cids()
    rows = [contract_brief(led, cfg, c, today)
            for c in sorted(led.contracts, key=_row_sort_key)
            if vis is None or c.contract_id in vis]
    # QA 修复：**这个分支原来完全忽略 q** —— `/api/contracts?pool=ledger&q=xxx`
    # 会返回整池 250 条（不报错、只是数错），与不带 pool 的 `/api/contracts?q=xxx`
    # 行为不一致，脚本/第三方按池搜索时会被误导。现在与主分支同一口径（编号/名称/业主）。
    _kw = str(q.get("q") or "").strip().lower()
    if _kw:
        rows = [r for r in rows
                if _kw in str(r.get("contract_id") or "").lower()
                or _kw in str(r.get("name") or "").lower()
                or _kw in str(r.get("counterparty") or "").lower()]
    return {"contracts": rows, "pool": pool,
            "extra_cols": _ext_cols_live("contracts", d),
            "columns": _ledger_columns_all(d),
            "pool_name": next((x["name"] for x in _pools_for() if x["key"] == pool), pool)}


def _ext_cols_live(table: str, ledger_dir: Path) -> list[dict]:
    """**该池表里真实存在**的动态列（注册表 ∩ CSV 表头）。

    注册表 `_ext_cols.json` 是只增不减的持久 schema：历史上导入别的表（各片区表 /
    表头写法略异的表）时登记过、但本池 CSV 里并没有这一列的 key（实证：润达池注册了
    36 个动态列 x1–x36，`contracts.csv` 表头只有 x1–x31），若原样透给前端，表格上会
    凭空多出 5 个永远空白的「自动生成表头」（用户 2026-10-21 指出）。
    """
    head = set(L._csv_header(Path(ledger_dir) / f"{table}.csv"))
    items = L.ext_cols_of(table, ledger_dir)
    return [it for it in items if not head or it["key"] in head]


def _ledger_columns_all(pool_dir: Path) -> list[dict]:
    """整池的展示列。

    2026-11-27：原来是「池根 + 各库的列取并集」（同名只留一份）。库下线后池只有一份列，
    直接等价于 `_ledger_columns(pool_dir)` —— 保留函数名是因为十几个调用点都叫它，
    而且它的语义（"整池的列"）依然成立。
    """
    return _ledger_columns(pool_dir)


def _ledger_columns(d) -> list[dict]:
    """台账表格的展示列 —— **完全按本池源表表头**（2026-10-23 用户口径）。

    「表格池里面的列全都删了不要有保留！一切以我导入的为主！」
    返回 `[{label, key, std}]`，按源表列序：
      · `label` = 源表表头原文（页面就显示这个）
      · `key`   = 取值键：映射到标准列就用标准列名，否则用动态列 key（x1/x2…）
      · `std`   = 非空表示这是标准列（值在行对象顶层），空表示动态列（值在 `extra` 里）
    源表快照为空（没导入过）→ 返回 []，前端退回原渲染。
    """
    out, seen = [], set()
    try:
        raw = _load_raw_headers(d)
        ext = {re.sub(r"\s+", "", str(it.get("label") or it["key"])): it["key"]
               for it in _ext_cols_live("contracts", d)}
    except Exception:
        return []
    for r in sorted(raw, key=lambda x: int(x.get("idx") or 0)):
        lbl = str(r.get("raw") or "").strip()
        std = str(r.get("std") or "").strip()
        if not lbl:
            continue
        key = std or ext.get(re.sub(r"\s+", "", lbl))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"label": lbl, "key": key, "std": std})
    return out


def _picker_row(b: dict) -> dict:
    """选择器（下拉框）专用的精简行 —— 2026-11-26。

    **字段全部取自 `contract_brief`，一个字都不另算**：这里只是少传，不是另一套口径。
    为什么要：全量 brief 实测 2,183 字节/份（500 份 1.07MB），5,000 份就是 10.7MB，
    而下拉框只用得上编号 / 名称 / 业主 / 未付 / 状态这 5 个。
    """
    return {"id": b.get("id"),
            "contract_id": b.get("contract_id"),
            "name": b.get("name"),
            "counterparty": b.get("counterparty"),
            "unpaid": b.get("unpaid"),
            "overdue_status": b.get("overdue_status"),
            # 天数只用于徽标显示（"逾期 1285天"），**不参与筛选**；留着是为了下拉里信息不回退
            "overdue_days_new": b.get("overdue_days_new")}


def _api_contracts(q: dict | None = None) -> dict:
    # 显式带 pool 时转给通用实现。
    # 原来这个接口**根本不看 pool 参数**，`?pool=main` 也会返回金泽池的 250 条 ——
    # 不报错、只是数错了。晨越池目前走 /api/rm_contracts 才没暴露，属定时炸弹。
    if str((q or {}).get("pool") or "").strip():
        return api_pool_contracts_any(q)
    # 🚨 2026-11-06 修复（测试报告 P0-2）：这个接口原来**完全没做权限过滤** ——
    # 任何登录账号（含片区经理）都能拿到全部 261 条合同。
    # 现在两道闸：① 润达池只对超管/经营部/领导开放；② 非全可见身份再按片区做行过滤。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _vis = _visible_cids()          # None = 全可见，不过滤
    # `fields=picker` —— 下拉框只要 5 个字段，返回体积降到约 1/14。
    # 默认行为不变（不带该参数时仍是全量 brief），老前端与脚本不受影响。
    _want_picker = str((q or {}).get("fields") or "").strip() == "picker"
    # 删掉「选了库就只读那个库」的分支 —— 库已下线，池就是全部。
    cfg, led = _load_all()
    today = date.today()
    # ---------- 2026-11-20：可选分页（不传 page 时行为与以前完全一致） ----------
    # 为什么加：全量返回 250 条已经是 339KB，1 万条约 13MB，前端还要全渲染。
    # 只在**显式传 page** 时生效，老前端/老脚本不受影响；前端用「滚到底自动加载」，
    # 用户看不到页码，只看到一张连续的长表。
    _q = q or {}
    try:
        _page = int(str(_q.get("page") or "0"))
    except Exception:
        _page = 0
    if _page > 0:
        try:
            _limit = max(20, min(int(str(_q.get("limit") or "100")), 500))
        except Exception:
            _limit = 100
        _kw = str(_q.get("q") or "").strip().lower()
        _zone = str(_q.get("zone") or "").strip()
        _prog = str(_q.get("progress") or "").strip()
        _sort = str(_q.get("sort") or "").strip()
        _desc = str(_q.get("desc") or "").strip() in ("1", "true", "yes")
        _rows = [c for c in led.contracts if _vis is None or c.contract_id in _vis]
        if _kw:                      # 编号 / 名称 / 业主，与前端搜索同一口径
            _rows = [c for c in _rows
                     if _kw in str(c.contract_id or "").lower()
                     or _kw in str(c.name or "").lower()
                     or _kw in str(c.counterparty or "").lower()]
        if _zone:
            _rows = [c for c in _rows if str(getattr(c, "zone", "") or "").strip() == _zone]
        if _prog:
            _rows = [c for c in _rows
                     if _prog == str(getattr(c, "progress", "") or "").strip()
                     or _prog == L.classify_progress(getattr(c, "progress", ""))]
        # 排序白名单：只允许这几列，避免注入与无索引排序
        _keyf = {
            "contract_id": lambda c: str(c.contract_id or ""),
            "name": lambda c: str(c.name or ""),
            "amount": lambda c: _dec_or_zero(getattr(c, "amount", "")),
            "paid": lambda c: _dec_or_zero(getattr(c, "paid_amount", "")),
            "sign_date": lambda c: (getattr(c, "sign_date", None) or date.min),
            "seq": lambda c: _row_sort_key(c),
        }.get(_sort)
        if _keyf:
            # ⚠️ 必须带 id 兜底：同金额/同日期的行若不排序确定，翻页会重复或漏
            _rows = sorted(_rows, key=lambda c: (_keyf(c), int(getattr(c, "id", 0) or 0)),
                           reverse=_desc)
        else:
            _rows = sorted(_rows, key=_row_sort_key)
        _total = len(_rows)
        _start = (_page - 1) * _limit
        _page_rows = _rows[_start:_start + _limit]
        return {"contracts": [contract_brief(led, cfg, c, today) for c in _page_rows],
                "total": _total, "page": _page, "limit": _limit,
                "pages": (max(1, (_total + _limit - 1) // _limit) if _total else 0),
                # 分页时也给筛选选项来源，否则前端下拉只剩当前页的取值
                "facets": {"zones": sorted({str(getattr(c, "zone", "") or "").strip()
                                            for c in led.contracts
                                            if str(getattr(c, "zone", "") or "").strip()}),
                           "progress": sorted({str(getattr(c, "progress", "") or "").strip()
                                               for c in led.contracts
                                               if str(getattr(c, "progress", "") or "").strip()})},
                "extra_cols": _ext_cols_live("contracts", L.LEDGER_DIR),
                "columns": _ledger_columns_all(L.LEDGER_DIR)}
    _final_briefs = [contract_brief(led, cfg, c, today)
                     for c in sorted(led.contracts, key=_row_sort_key)
                     if _vis is None or c.contract_id in _vis]
    return {"contracts": ([_picker_row(b) for b in _final_briefs] if _want_picker else _final_briefs),
            # 动态列元信息（2026-10-20）：[{key,label,col_index}]，前端据此自动扩容展示/筛选/填充表
            # 只给**本池表里真实存在**的动态列（注册表里的幽灵列不再下发）
            "extra_cols": _ext_cols_live("contracts", L.LEDGER_DIR),
            # 表格展示列 = 本池源表表头（用户口径「一切以我导入的为主」）
            "columns": _ledger_columns_all(L.LEDGER_DIR)}


# ---------------------------------------------------------------- 晨越池合同 + 进度（2026-12-03 第十批）
# 这几个属于合同域（不是池配置）：往晨越池加一份合同、设置合同的完成进度。
def _set_contract_progress(data: dict, ledger_dir: Path) -> dict:
    """按合同编号只改 `progress` 一列（「修改项目状态」模块，2026-10-16 用户要求）。

    ⚠️ 只动 progress，其余列一律原样保留 —— 与「新增合同登记」是两个独立入口。
    ⚠️ 整段持锁 + 原子落盘：巡检子进程 / 导入可能同时写 contracts.csv。
    留空即把该合同进度清空（用户口径：不猜、留空）。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    # 🚨 2026-11-10：这里原来**没有写权限校验** —— 片区账号能直接改别的片区合同的进度
    # （实测：只授龙岗的账号成功改了光明那份）。池放开之后这行是必须的。
    deny = _guard_contract_write(cid, Path(ledger_dir), "修改")
    if deny:
        return deny
    progress = str(data.get("progress", "") or "").strip()
    path = Path(ledger_dir) / "contracts.csv"
    # 删掉「文件不存在就报错」的判断 —— 库模式下台账目录没有 CSV，
    # 这个判断让「改项目进度」在转库之后 100% 不可用（实测报"台账合同表不存在"）。
    # repo.read_table 自己会按表名读库，文件在不在都不影响。
    with L.ledger_write_lock(Path(ledger_dir)):
        rows = repo.read_table(path)
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在: {cid}"}
        for r in rows:
            if str(r.get("contract_id", "")) == hit:
                r["progress"] = progress       # 只改这一列
                break
        repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path), rows)
    return {"ok": True, "contract_id": hit, "progress": progress}


def api_set_progress(data: dict) -> dict:
    """主档「修改项目状态」入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 原来硬编码 `L.LEDGER_DIR`（池根）。数据进库后池根永远读不到行
    # （CSV 时代池根就是空表），所以「改进度」在库模式下一直报「合同不存在」。
    # 按合同实际所在的库定位，与改字段/加节点同一套。
    _cid = str(data.get("contract_id", "") or "").strip()
    _d = _pool_dir(_norm_pool(data.get("pool")))
    return _set_contract_progress(data, _d)


def api_set_pool_progress(data: dict) -> dict:
    """重名池「修改项目状态」入口（独立存档，不进主档统计）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    progress = str(data.get("progress", "") or "").strip()
    path = POOL_DIR / "contracts.csv"
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在（重名池）: {cid}"}
        for r in rows:
            if str(r.get("contract_id", "")) == hit:
                r["progress"] = progress
                break
        repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path), rows)
    return {"ok": True, "contract_id": hit, "progress": progress}


def api_contract_detail_read(q: dict | None = None) -> dict:
    """GET /api/contract_detail?pool=<key>&contract_id=<编号> —— 单合同**只读**详情。

    2026-12-10 用户口径：「开放一个显示详细合同的接口，后续 agent 也能调用」。
    台账双击行就是消费它（或等价的 edit_field_set）。设计上刻意只读：
      · 不做任何写入，不碰文件；
      · 权限与池接口同源 —— 直接复用 `api_pool_contracts_any`，
        超管看全部、片区账号只看自己 zones 内的合同（那边已做 `_visible_cids` 裁剪）。
    返回 `contract` 是完整的 contract_brief（含全部源表栏 + 节点头 + 派生金额），
    另把节点、已收/未收/回款率单独拎出来，方便 agent 少解析一层。
    """
    q = q or {}
    key = str(q.get("contract_id") or q.get("id") or "").strip()
    if not key:
        return {"ok": False, "error": "缺少 contract_id"}
    pool = str(q.get("pool") or "ledger").strip()
    try:
        d = api_pool_contracts_any({"pool": pool, "q": key, "page": 1, "limit": 50})
    except Exception as e:
        return {"ok": False, "error": f"读取失败：{e}"}
    if isinstance(d, dict) and d.get("ok") is False:
        return d                       # 池不存在 / 无权限等，原样回错误
    rows = d.get("contracts") or []
    hit = next((c for c in rows if str(c.get("contract_id") or "") == key), None)
    if hit is None:
        return {"ok": False, "error": f"合同不存在：{key}（或当前身份没有权限）"}
    return {"ok": True, "pool": d.get("pool") or pool,
            "contract": hit,
            "nodes": hit.get("nodes") or [],
            "paid": hit.get("paid_amount"), "unpaid": hit.get("unpaid"),
            "amount": hit.get("amount"), "collect_rate": hit.get("collect_rate"),
            "overdue_status": hit.get("overdue_status")}


def api_add_pool_contract(data: dict) -> dict:
    """重名池新增合同：与主档同字段；编号留空 → 自动分配纯数字（001、002…，与第一个池同一套）。"""
    # 与主档同口径，只强制「项目名称」，日期/金额填了才校验、留空放行。
    required = ["name"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if str(data.get("sign_date", "")).strip():
        try:
            date.fromisoformat(str(data["sign_date"]))
        except Exception as e:
            return {"ok": False, "error": f"日期格式错误: {e}"}
    if str(data.get("amount", "")).strip():
        try:
            Decimal(str(data["amount"]))
        except Exception as e:
            return {"ok": False, "error": f"金额格式错误: {e}"}
    # 片区改为动态字典（`_zone_values`），**任何非空值都合法** ——
    # 不再是固定 8 项，所以这里只做归一（占位写法→无片区）和长度保护，不做白名单拒绝。
    _z = L.normalize_zone(str(data.get("zone", "") or ""))
    if len(_z) > 32:
        return {"ok": False, "error": f"所属片区名太长（{len(_z)} 字），最多 32 字"}
    data = dict(data); data["zone"] = _z
    # 2026-12-04 用户口径：登记时只填了「实际合同额」、没填「合同额（元）」，
    # 台账「合同额（元）」列就一直显示 "/"（那是源表原值 amount_orig，不会跟着实际合同额走）。
    # 这里留空时用实际合同额补上：只影响这一列的显示/排序，**不动任何业务口径**
    # （基数仍是 amount＝实际合同额）。两栏都填了则尊重用户填的值。
    if not str(data.get("amount_orig", "") or "").strip() and str(data.get("amount", "") or "").strip():
        data["amount_orig"] = str(data["amount"])
    # 非经营部/超管 录入的合同**自动归到自己名下**（owner=自己），
    # 否则新建完他自己看不到这条（owner 为空只有经营部可见）。
    _s = repo.current_session()
    # 片区没填 → 用当前账号归属的片区（项目负责人/片区经理都可能是这种情形），
    # 否则片区经理看不到"片区内项目负责人写入的数据"（片区为空只对经营部可见）
    if not str(data.get("zone", "") or "").strip() and _s.zones:
        data["zone"] = _s.zones[0]
    # 用户权限口径（脑图）：「经营部 补充：新增晨越池数据【必须手动选片区】」。
    # 经营部/超管没有绑定片区（_s.zones 为空），走到这里 zone 仍为空就必须拒绝 ——
    # 片区经理取数靠「数据片区 = 我的绑定片区」，没标片区的记录他们永远看不到，
    # 等于这条数据静默只对经营部可见；与其事后发现漏了，不如提交时就拦住。
    if not str(data.get("zone", "") or "").strip():
        return {"ok": False,
                "error": f"请先选择「所属片区」—— {_pool_label('main')}数据按片区分派给片区经理，未标片区的记录他们看不到"}
    cfg_cols = L.CONTRACT_COLS
    _d_main = _pool_dir("main")
    path = _d_main / "contracts.csv"
    ext_keys = _ext_col_keys("contracts", _d_main)
    _ensure_pool_files()
    # 整段持锁 + 原子落盘（与主档 api_add_contract 同因：并发登记会丢行/写坏表）
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        typed = str(data.get("contract_id", "") or "").strip()
        # 编号与第一个池**完全同一套**（纯数字 001/002，无前缀），
        # 原来这里发 `num{n}`、docstring 还写着 `re{n}`，两套前缀一起废掉。
        _pool_ids = _pool_cid_rows("main")
        cid = typed or _next_cid([r.get(k) for r in _pool_ids
                                  for k in ("contract_id", "contract_no")])
        if not typed:
            cid = _alloc_cid(cid, {str(r.get("contract_id", "")) for r in _pool_ids})
        dup = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if dup is not None:
            if typed:
                same = "" if dup == cid else f"（池内键 {dup}）"
                return {"ok": False, "error": f"重名池编号已存在: {cid}{same}"}
            return {"ok": False, "error": f"重名池编号冲突: {cid}"}
        row = {k: str(data.get(k, "") or "") for k in cfg_cols}
        row["contract_id"] = cid
        row["amount"] = f"{Decimal(str(data['amount'])):.2f}" if str(data.get("amount", "")).strip() else ""
        for k in ext_keys:                     # 动态列：未填即空
            row[k] = str(data.get(k, "") or "")
        for nc in _AMOUNT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = f"{Decimal(_num_norm(row[nc]) or '0'):.2f}"
                except Exception:
                    row[nc] = ""
        for nc in _INT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = str(int(Decimal(_num_norm(row[nc]) or "0")))
                except Exception:
                    row[nc] = ""
        for df in _DATE_FIELDS:
            if df != "sign_date" and str(row.get(df, "")).strip():
                row[df] = _date_norm(row[df])
        row["source"] = "manual"      # 池内合同也是界面手动登记 → 序号后带「手」标（与主档一致）
        row["company_id"] = _current_company_id()   # 企业归属
        row.setdefault("dispute_clause", "LITIGATION")
        row.setdefault("status", "ACTIVE")
        if not row.get("cp_type"):
            row["cp_type"] = "ORGAN"
        rows.append(row)
        repo.write_csv(path, L.merge_ledger_header(cfg_cols, path, ext_keys), rows)
    return {"ok": True, "contract_id": cid, "auto_key": not typed}


def api_contract_delete(data: dict) -> dict:
    """删除一份合同，连同它的应收节点与收款明细（2026-12-09）。

    为什么现在才做：系统此前**根本没有删除入口** —— 录错了只能进库删
    （代码里那句"系统没有删除合同的入口，只能进数据库删"就是这个意思）。
    智能体那边因此只能说"我没有删除能力"，而那是实话。

    安全设计：
      · 有收款记录的合同**默认不删**（收款是财务流水，删了无法复原），
        真要删必须显式传 force=true，且确认卡上会把笔数写清楚；
      · 节点逐个走既有 `api_delete_receivable`（复用它的权限检查与动态列处理）；
      · 附件文件**不删**（COS 密钥没有删除权限，与节点删除同一口径），
        留成孤儿由 check_orphans.py 定期列出。
    """
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    cid = str(data.get("contract_id") or "").strip()
    ref = str(data.get("ref") or "").strip()
    if not cid and not ref:
        return {"ok": False, "error": "需要合同编号或内部 id"}

    d = _pool_dir(pool)
    path = d / "contracts.csv"
    from api.nodes import _node_rows_for, api_delete_receivable

    # ① 先找到这份合同（锁外读一遍，只为了拿 id 和统计）
    rows = repo.read_table(path, unscope=True)
    target = None
    for r in rows:
        if ref and str(r.get("id") or "") == ref:
            target = r
            break
        if not ref and cid and str(r.get("contract_id") or "") == cid:
            target = r
            break
    if target is None:
        return {"ok": False, "error": f"合同不存在：{cid or ref}"}
    _cid = str(target.get("contract_id") or "")
    _id = str(target.get("id") or "")
    _name = str(target.get("name") or "")

    # ② 统计要连带删掉的东西（确认卡要显示，用户才知道自己在删什么）
    node_rows, _npath = _node_rows_for(_cid, pool)
    mine = [n for n in node_rows
            if str(n.get("contract_ref") or "") == _id
            or (not str(n.get("contract_ref") or "") and str(n.get("contract_id") or "") == _cid)]
    paid_sum = Decimal("0")
    for n in mine:
        try:
            paid_sum += Decimal(str(n.get("paid_amount") or "0").replace(",", "") or "0")
        except Exception:
            pass
    try:
        pay_rows = repo_db.db.rows(
            "SELECT id FROM node_payment WHERE contract_ref=%s", (_id,))
    except Exception:
        pay_rows = []
    n_pay = len(pay_rows)

    if (n_pay or paid_sum > 0) and not bool(data.get("force")):
        return {"ok": False,
                "error": (f"这份合同有 {n_pay} 笔收款记录、已收合计 {paid_sum} 元，"
                          f"删除会抹掉财务流水，所以默认不删。"
                          f"确实要删（比如整份都是测试数据）请带 force=true 再调一次。")}

    # ③ 删节点（复用既有实现：权限、动态列、锁都在里面）
    deleted_nodes = 0
    for n in mine:
        nid = str(n.get("node_id") or "")
        if not nid:
            continue
        r = api_delete_receivable({"pool": pool, "contract_id": _cid, "node_id": nid})
        if r.get("ok"):
            deleted_nodes += 1

    # ④ 删收款明细 + 合同行
    # ⚠️ 不能用 `repo.write_csv(rows 少一条)` 来"删"：那条路只 UPSERT 不删
    #    （replace_scope 为 None 时按设计跳过 DELETE，防误清库），
    #    接口会返回"删除成功"而库里行还在 —— 2026-12-09 实测踩到。
    #    单行删除就是一条 DELETE，直接走存储层。
    try:
        repo_db.db.run("DELETE FROM node_payment WHERE contract_ref=%s", (_id,))
    except Exception:
        pass
    with L.ledger_write_lock():
        _n = repo_db.db.run("DELETE FROM contract WHERE id=%s AND pool_key=%s",
                            (int(_id), pool))
    if not _n:
        return {"ok": False, "error": f"合同不存在：{_cid or ref}"}

    return {"ok": True, "deleted": 1, "contract_id": _cid, "name": _name,
            "nodes_deleted": deleted_nodes, "payments_deleted": n_pay,
            "note": "附件文件未删除（与节点删除同一口径，需人工清理孤儿文件）。"}
