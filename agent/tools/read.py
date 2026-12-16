# -*- coding: utf-8 -*-
"""只读工具（2026-12-07）

口径写死在说明书里，不给模型自由发挥的余地：
· 金额单位一律**元**（系统里没有"万"，让模型换算必然出错）；
· 基数一律**实际合同额**（不是"合同额（元）"列，两者差 1 万倍）；
· 汇总一律走 `overview`，**禁止**模型拿列表自己加总
  （实测过：问"逾期 300 天以上几份"，模型数清单答 14，实际 24）。
"""
from __future__ import annotations

from ..contract import RISK_READ
from ..registry import tool

_SCOPE_LOGIN = "login"


@tool(
    name="pools",
    title="池清单",
    desc=("本企业的台账池清单（key + 显示名）。池名是数据不是常量，随时可能被管理员改名；"
          "用户说「润达池」「晨越池」时先调这个换算成 key，别自己猜。"
          "两个池各存一份同名台账，编号会重号，所以按池区分是必须的。"),
    schema={"type": "object", "properties": {}, "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/pools"),
    tags=("base",),
)
def _pools(args: dict) -> dict:
    from api.settings import api_pools
    return api_pools()


@tool(
    name="overview",
    title="首页态势",
    desc=("首页 KPI：合同数、合同额合计、已收、未收、逾期未付金额、告警数。"
          "这是全系统唯一的汇总口径（与首页 KPI、驾驶舱同一函数），"
          "**凡是「总共多少份 / 多少钱 / 多少份逾期 / 告警多少」都走这里，禁止拿列表自己加总**。"
          "金额单位是元。scope：all=两池合算（默认）、ledger=润达池、main=晨越池。"
          "⚠️ 「逾期」严格指欠款满两年（overdue_status=逾期）；欠钱不满两年的在告警里，"
          "不要把两者混为一谈，也不要用「有逾期节点」去代替。"),
    schema={"type": "object",
            "properties": {"scope": {"type": "string", "enum": ["all", "ledger", "main"],
                                     "default": "all",
                                     "description": "统计口径；不确定就用 all"}},
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/overview"),
    tags=("base", "stats"),
)
def _overview(args: dict) -> dict:
    """首页 KPI 的**汇总字段**——不给 contracts / alerts 两个长列表。

    2026-12-16 线上实测：原来的 overview 把首页自用的全量 contracts（500+）和
    alerts（300+）一并交出去，造成两个事故：
      ① 问「有多少份逾期合同」时，_trim_for_model 把 contracts 截成 20 行交给模型，
         模型照着列了 10 几个合同编号——用户只要总数；
      ② 登记合同前模型调 overview "看片区写法"，界面按 contracts 又画了 20 行表。
    要列表有 ledger_list / alerts 工具，overview 只该回答"多少"。
    """
    from api.dashboard import api_overview
    r = api_overview({"scope": args.get("scope") or "all"})
    if isinstance(r, dict):
        r = {k: v for k, v in r.items() if k not in ("contracts", "alerts")}
    return r


@tool(
    name="ledger_list",
    title="台账列表",
    desc=("查台账合同列表（分页，每页最多 500，默认 100）。返回的每一行是界面台账上的一行，"
          "金额单位是元。行已按该身份的可见范围裁剪（片区 / 企业），看不到的合同不会出现。"
          "用法：用户说某个项目/某个片区/某个状态时，用 q / zone / progress 缩小范围。"
          "⚠️ **必须分页**（page 不传按 1 算）。既有接口在不分页时会**静默忽略** "
          "q/zone/progress，返回整池 —— 那是产品侧的已知坑，工具这里用默认 page=1 堵住它。"
          "⚠️ **不传 pool 时只查润达池**。用户问「某片区一共多少份」而没说池时，绝不能把这个"
          "数字说成全量 —— 要么明说是润达池、要么先问池，要么用 overview 拿两池合计。"
          "（这里**故意不写任何具体数字**：工具描述也在模型上下文里，写了就会被照抄进回答。"
          "2026-12-10 实测：描述里的旧数字被模型原样当成结论报出去，和接口返回的对不上。）"
          "⚠️ 两池编号会重号，用户明确说了池就带 pool；不确定先调 pools。"
          "⚠️ **要总数看返回体里的 total，不许数 contracts 的行数** —— 那是当前页（默认 100 条/页），"
          "数出来必然偏小（2026-12-10 实测：某片区真实 115 份，模型数了一页 20 行答成 20 份）。"
          "问「某片区一共多少份」优先用 zone_stats；问全池合计用 overview。"),
    schema={"type": "object",
            "properties": {
                "pool": {"type": "string",
                         "description": "池 key（从 pools 工具取）；不传=润达池（默认台账）"},
                "q": {"type": "string", "maxLength": 60,
                      "description": "关键字：合同编号 / 项目名称 / 业主，三者模糊匹配"},
                "zone": {"type": "string", "maxLength": 30, "description": "片区，精确匹配"},
                "progress": {"type": "string", "maxLength": 20,
                             "description": "项目状态（如 已完成 / 在建），精确或归类匹配"},
                "page": {"type": "integer", "minimum": 1, "maximum": 10000, "default": 1,
                         "description": "页码，从 1 开始；默认 1（必须分页，否则筛选不生效）"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100,
                          "description": "返回条数。**用户明确说要 N 条/前 N 个就传 N**（界面表格按返回行数画，"
                                         "最多展示 20 条）；不传默认 100（界面仍只画前 20）。"},
                "sort": {"type": "string", "enum": ["contract_id", "name", "amount", "paid",
                                                   "sign_date", "seq"],
                         "description": "排序字段；不传按台账原始顺序"},
                "desc": {"type": "boolean", "description": "是否倒序"},
            },
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/contracts"),
    tags=("ledger",),
)
def _ledger_list(args: dict) -> dict:
    from api.contracts import _api_contracts, api_pool_contracts_any
    q = {k: v for k, v in args.items() if v not in (None, "")}
    pool = str(q.get("pool") or "").strip()
    # 2026-12-16 用户口径「问 5/10/15 条总是画 20 条」：接口两处分页都把 limit 抬到 max(20,·)，
    # 所以用户要的 N<20 在这里自己切片（接口仍按 20 取，保证 total/排序与台账一致）。
    try:
        _want = int(q.get("limit")) if q.get("limit") is not None else 0
    except Exception:
        _want = 0
    q_call = dict(q)
    if 0 < _want < 20:
        q_call["limit"] = 20
    # 润达池（含不传 pool）走既有分页实现 —— 那里 q/zone/progress/排序全生效。
    if not pool or pool == "ledger":
        q_call.pop("pool", None)
        res = _api_contracts(q_call)
    else:
        # 其它池：`api_pool_contracts_any` 只认 q，不认 zone/progress，也不分页。
        # 这里按**台账同一套规则**补上（片区精确、状态精确或归类、编号/名称/业主模糊），
        # 再切片。规则逐字对齐 `_api_contracts` 的分页分支，并用 parity 证明两边结果相等。
        res = _pool_page(api_pool_contracts_any({"pool": pool}), q_call)
    if 0 < _want < 20 and isinstance(res, dict) and isinstance(res.get("contracts"), list) \
            and len(res["contracts"]) > _want:
        res = dict(res)
        res["contracts"] = res["contracts"][:_want]
        res["limit"] = _want
    return res


def _pool_page(base: dict, q: dict) -> dict:
    import ledger as L

    if not base.get("ok", True):
        return base
    rows = list(base.get("contracts") or [])
    kw = str(q.get("q") or "").strip().lower()
    zone = str(q.get("zone") or "").strip()
    prog = str(q.get("progress") or "").strip()
    if kw:
        rows = [r for r in rows
                if kw in str(r.get("contract_id") or "").lower()
                or kw in str(r.get("name") or "").lower()
                or kw in str(r.get("counterparty") or "").lower()]
    if zone:
        rows = [r for r in rows if str(r.get("zone") or "").strip() == zone]
    if prog:
        rows = [r for r in rows
                if prog == str(r.get("progress") or "").strip()
                or prog == L.classify_progress(str(r.get("progress") or ""))]
    try:
        page = max(1, int(q.get("page") or 1))
        limit = max(20, min(int(q.get("limit") or 100), 500))
    except Exception:
        page, limit = 1, 100
    total = len(rows)
    start = (page - 1) * limit
    return {**base,
            "contracts": rows[start:start + limit],
            "total": total, "page": page, "limit": limit,
            "pages": (max(1, (total + limit - 1) // limit) if total else 0)}


@tool(
    name="contract_detail",
    title="合同详情",
    desc=("打开一份合同的全部内容：台账行（含金额四列、逾期状态、节点列表）、"
          "每个节点的收款明细、催收动作流水。这是界面上「点开一份合同」看到的同一份数据，"
          "由界面那三次请求原样拼起来，不是另算一套。"
          "contract_id 是**显示编号**（如 001）；pool 不传时两池都搜，"
          "命中多份会返回 candidates 让你选，**不要自己挑一个**。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60,
                                "description": "显示编号（001）或项目名称，可用片段"},
                "pool": {"type": "string",
                         "description": "池 key（从 pools 取）；两池同编号时必须给"},
            },
            "required": ["contract_id"]},
    scope=_SCOPE_LOGIN, risk=RISK_READ,
    route=("GET", "/api/pool_contracts"),
    also_routes=(("GET", "/api/node_payments"), ("GET", "/api/actions")),
    composite=True, tags=("ledger",),
)
def _contract_detail(args: dict) -> dict:
    from .. import resolve
    got = resolve.candidates(pool=str(args.get("pool") or ""),
                             q=str(args.get("contract_id") or ""))
    if not got.get("ok"):
        return got
    return _compose_detail(got["match"])


def _compose_detail(match: dict) -> dict:
    """按（池, 内部主键）拼出详情。三个部件都取自界面用的**同一个** api 函数。"""
    from api.actions import _api_actions
    from api.contracts import api_pool_contracts_any
    from api.nodes import api_node_payments

    pool = str(match.get("pool") or "")
    ref = int(match.get("ref") or 0)
    cid = str(match.get("contract_id") or "")

    row = None
    r1 = api_pool_contracts_any({"pool": pool})
    for c in r1.get("contracts") or []:
        if int(c.get("id") or 0) == ref:
            row = c
            break
    pay = api_node_payments({"contract": cid, "ref": ref})
    act = _api_actions({"pool": pool, "contract": cid})
    return {"ok": True, "match": match, "contract": row,
            "labels": _field_labels(pool),
            "node_index": _node_index(row), "payments": pay, "actions": act}


def _field_labels(pool: str) -> dict:
    """字段 key → 中文列名（含动态列）。

    2026-12-10：界面要把一份合同的**全部字段**原样展示，不能拿 `x7`、`amount_orig`
    这种内部键给用户看。标签直接取导入字段表（与「台账修改」表单同一份来源），
    不另建一份映射。
    """
    try:
        from api.imports import api_import_fields
        fs = (api_import_fields({"pool": pool}) or {}).get("fields") or []
        return {str(f.get("key")): str(f.get("label")) for f in fs
                if f.get("key") and f.get("label")}
    except Exception:
        return {}


def _node_index(row: dict | None) -> list[dict]:
    """给模型一份「干净」的节点索引：**显示编号** + 名称 + 金额。

    台账里 `node_id` 存的是 `001#767-01`（`#合同id` 是内部键，一律不对外露）。
    模型拿到内部串就会原样念给用户，用户看不懂。这里额外给 `node_no`（`001-01`），
    写工具也认这种写法。**只加在组合结果的顶层**，不动 `contract` 那一份，
    所以和台账逐字对账仍然成立。
    """
    from compute import disp_node_no
    out = []
    for n in (row or {}).get("nodes") or []:
        n = n or {}
        nid = str(n.get("node_id") or "")
        from api.attachments import _attach_names
        files = _attach_names(n.get("paid_attachment") or "")
        out.append({"node_no": disp_node_no(nid), "node_id": nid,
                    "desc": n.get("desc") or "", "amount": n.get("amount") or "",
                    "paid_amount": n.get("paid_amount") or "",
                    "due_date": n.get("due_date") or "", "status": n.get("status") or "",
                    "files": files, "file_count": len(files)})
    return out


@tool(
    name="contract_payments",
    title="收款明细",
    desc=("一份合同的收款明细（按节点分组）。每个开票节点可以挂多笔收款，"
          "节点已收金额就是它们之和。金额单位是元。"),
    schema={"type": "object",
            "properties": {"contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                           "pool": {"type": "string"}},
            "required": ["contract_id"]},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/node_payments"),
    tags=("ledger",),
)
def _contract_payments(args: dict) -> dict:
    from api.nodes import api_node_payments
    from .. import resolve
    got = resolve.candidates(pool=str(args.get("pool") or ""),
                             q=str(args.get("contract_id") or ""))
    if not got.get("ok"):
        return got
    m = got["match"]
    return api_node_payments({"contract": m["contract_id"], "ref": m["ref"]})


@tool(
    name="contract_actions",
    title="催收动作流水",
    desc=("一份合同的催收动作（函件/上门/律师函等）与时效中断情况，按日期倒序。"
          "用于回答「这单催到哪一步了」「有没有中断过时效」这类问题。"),
    schema={"type": "object",
            "properties": {"contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                           "pool": {"type": "string"}},
            "required": ["contract_id"]},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/actions"),
    tags=("ledger",),
)
def _contract_actions(args: dict) -> dict:
    from api.actions import _api_actions
    from .. import resolve
    got = resolve.candidates(pool=str(args.get("pool") or ""),
                             q=str(args.get("contract_id") or ""))
    if not got.get("ok"):
        return got
    m = got["match"]
    return _api_actions({"pool": m["pool"], "contract": m["contract_id"]})


@tool(
    name="contract_search",
    title="搜合同",
    desc=("按编号或名称搜合同，最多回 20 条，**只搜得到你有权限的项目**。"
          "用于「用户提的那个项目编号是多少」「有没有叫 XX 的合同」这类指认问题。"
          "如果搜出两条同编号的，说明两个池各一份，要问用户改哪一份。"),
    schema={"type": "object",
            "properties": {"q": {"type": "string", "minLength": 1, "maxLength": 60,
                                 "description": "编号或名称片段"}},
            "required": ["q"]},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/contract_search"),
    tags=("ledger",),
)
def _contract_search(args: dict) -> dict:
    from api.contracts import api_contract_search
    return api_contract_search({"q": str(args.get("q") or "")})


@tool(
    name="alerts",
    title="告警清单",
    desc=("当前告警：时效将过 / 已过时效 / 长期未跟进 / 质保金到期等，实时现算（不是快照）。"
          "用于「有哪些要盯的」「为什么这个亮了红灯」。"
          "⚠️ 告警 ≠ 逾期：告警是各类风险提示，逾期专指欠款满两年。别混着说。"),
    schema={"type": "object",
            "properties": {"scope": {"type": "string", "enum": ["all", "ledger", "main"],
                                     "default": "all"},
                           "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                                     "description": "返回条数。用户明确要 N 条就传 N；不传=全部"}},
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/alerts"),
    tags=("stats",),
)
def _alerts(args: dict) -> dict:
    from api.dashboard import alerts_dicts
    rows = alerts_dicts(args.get("scope") or "all")
    total = len(rows)
    try:
        lim = int(args.get("limit")) if args.get("limit") is not None else 0
    except Exception:
        lim = 0
    if 0 < lim < len(rows):
        rows = rows[:lim]
    return {"alerts": rows, "total": total}


@tool(
    name="dashboard",
    title="驾驶舱",
    desc=("驾驶舱：金额分布、回款率、时效分档、逾期结构等图表数据（只读投影）。"
          "用于「按片区/状态拆一下」「钱集中在哪些片区」这类结构性问题。"
          "要总数和合计仍然优先用 overview，两者同源但 overview 更轻。"),
    schema={"type": "object",
            "properties": {"scope": {"type": "string", "enum": ["all", "ledger", "main"],
                                     "default": "all"}},
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/dashboard"),
    tags=("stats",),
)
def _dashboard(args: dict) -> dict:
    from api.dashboard import api_dashboard
    return api_dashboard({"scope": args.get("scope") or "all"})


@tool(
    name="collection_queue",
    title="催收队列",
    desc=("催收队列（只读）：财务给的待催清单投影，按池区分。"
          "润达池读财务报告快照，晨越池按合同数据实时投影。"
          "不参与任何逾期/时效判定，不要拿它当逾期结论。"),
    schema={"type": "object",
            "properties": {"pool": {"type": "string", "description": "池 key；不传=润达池"}},
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/collection_queue"),
    tags=("stats",),
)
def _collection_queue(args: dict) -> dict:
    from api.dashboard import api_collection_queue
    return api_collection_queue({"pool": args.get("pool") or ""})


@tool(
    name="import_fields",
    title="导入字段表",
    desc=("某个池的导入表全量表头（字段 key / 中文名 / 是否可编辑 / 可选值）。"
          "只有用户要在智能体里登记新合同或核对表头时才用；"
          "它不返回任何业务数据，只返回字段定义。"),
    schema={"type": "object",
            "properties": {"pool": {"type": "string", "description": "池 key；不传=润达池"}},
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/import_fields"),
    tags=("meta",),
)
def _import_fields(args: dict) -> dict:
    from api.imports import api_import_fields
    return api_import_fields({"pool": args.get("pool") or ""})


@tool(
    name="kb_search",
    title="知识库检索",
    desc=("检索系统知识库：催收 SOP、文书模板、操作手册、法律法规（公共段），"
          "以及本企业自己的资料（按企业隔离）。返回的是资料片段，不是台账数字。"
          "回答「流程怎么走」「这条法规怎么规定」「模板怎么写」先查这里，再结合台账。"),
    schema={"type": "object",
            "properties": {
                "q": {"type": "string", "minLength": 1, "maxLength": 200,
                      "description": "检索词，用业务语言；不要只给一个合同编号"},
                "top": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
            },
            "required": ["q"]},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/kb_search"),
    tags=("kb",),
)
def _kb_search(args: dict) -> dict:
    from api.kb import api_kb_search
    return api_kb_search(str(args.get("q") or ""), int(args.get("top") or 4))


@tool(
    name="zone_stats",
    title="片区分布",
    desc=("按**片区**统计合同份数与风险份数。"
          "⚠️⚠️ 只要问题里出现「某片区 + 多少份 / 多少逾期 / 多少告警」，**必须先用这个工具**。"
          "**不要**用 ledger_list 返回的行去数 —— 一页只有 20 行，数出来的数一定是错的"
          "（2026-12-09 实测：模型拿一页 20 行数出「龙岗区逾期 0 份」，实际 5 份）。"
          "数据来源与台账同一份行（`/api/pool_contracts`），只是按 `zone` 分组数一数 —— "
          "**不是另一套口径**。"
          "⚠️ 只给**份数**，不给金额：逾期未付金额请用 overview（全池口径，唯一来源），"
          "别把本工具的分组数相加去凑金额。"
          "⚠️ 片区名照抄返回里的 `zone`（台账写作「龙岗区」，不是「龙岗片区」）。"
          "不传 pool 时两池各算一遍。"),
    schema={"type": "object",
            "properties": {
                "pool": {"type": "string",
                         "description": "池 key（从 pools 取）；不传=两个池都算"},
            },
            "required": []},
    scope=_SCOPE_LOGIN, risk=RISK_READ, route=("GET", "/api/pool_contracts"),
    tags=("stats",), composite=True,
)
def _zone_stats(args: dict) -> dict:
    """按片区分组数份数。

    为什么需要它（2026-12-09 实测）：问「某片区有多少份逾期」，模型没有任何工具能直接答，
    于是反复调 contract_search 同参数，被循环保护掐断。
    这里只做**计数**（`overdue_status == "逾期"` 是铁律 15 的唯一判据），
    金额一概不算 —— 金额有 overview 这一个来源，多算一处就是第二套口径。
    """
    from api.contracts import api_pool_contracts_any
    want = str(args.get("pool") or "").strip()
    pools = [want] if want else ["ledger", "main"]
    out = []
    for p in pools:
        try:
            rows = api_pool_contracts_any({"pool": p}).get("contracts") or []
        except Exception as e:
            out.append({"pool": p, "error": f"{type(e).__name__}: {e}", "zones": []})
            continue
        by: dict[str, dict] = {}
        for c in rows:
            if not isinstance(c, dict):
                continue
            z = str(c.get("zone") or "").strip() or "（无片区）"
            d = by.setdefault(z, {"zone": z, "contracts": 0,
                                  "overdue": 0, "warning": 0, "retention": 0})
            d["contracts"] += 1
            st = str(c.get("overdue_status") or "")
            if st == "逾期":
                d["overdue"] += 1
            elif st == "逾期预警":
                d["warning"] += 1
            elif st == "质保金延期":
                d["retention"] += 1
        zones = sorted(by.values(), key=lambda x: (-x["overdue"], -x["contracts"]))
        out.append({"pool": p, "total": len(rows),
                    "overdue_total": sum(z["overdue"] for z in zones),
                    "zones": zones})
    return {"ok": True, "pools": out,
            "note": "只统计份数；金额请用 overview（全池口径）。"}
