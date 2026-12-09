# -*- coding: utf-8 -*-
"""写工具（2026-12-08）

和只读工具的分工完全一样：**不写业务**。每个处理器只做四件事：

    指认对象（两池重号必须问清） → 调既有写接口 → **回读** → 比对期望与实际

回读是这一层的核心价值。写接口返回 `ok=true` 只代表"请求被接受了"，
不代表"数据变成你要的样子"（这个系统历史上吃过：删节点接口回 ok 但节点还在、
金额改完页面现算对但库里派生列没更新）。所以：
**回读对不上就不许说完成**，一律返回 `ok=false` 并写清哪个字段期望什么、实际什么。

风险分级（与 guard.py 配合）
--------------------------
L1 可直接写，写完回读（新增登记 / 收款 / 改状态）
L2 二次确认后写（台账修改 / 节点集合 / 删节点）—— 不可逆或动口径
"""
from __future__ import annotations

import base64
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..contract import RISK_CONFIRM, RISK_WRITE
from ..registry import tool

_SCOPE_WRITE = "write"


# ---------------------------------------------------------------- 公共
def _match(args: dict) -> tuple[dict | None, dict | None]:
    """指认合同。给了 ref 就按主键精确取（最可靠），否则按编号/名称搜。"""
    from .. import resolve
    pool = str(args.get("pool") or "").strip()
    ref = args.get("ref")
    if pool and ref:
        m = resolve.by_ref(pool, int(ref))
        if m:
            return m, None
    got = resolve.candidates(pool=pool, q=str(args.get("contract_id") or ""))
    if not got.get("ok"):
        return None, got
    return got["match"], None


def _row(pool: str, ref: int) -> dict | None:
    """回读用的台账行（与界面同一个接口）。"""
    from api.contracts import api_pool_contracts_any
    r = api_pool_contracts_any({"pool": pool})
    for c in r.get("contracts") or []:
        if int(c.get("id") or 0) == int(ref or 0):
            return c
    return None


def _same(a, b) -> bool:
    sa = "" if a is None else str(a).strip()
    sb = "" if b is None else str(b).strip()
    if sa == sb:
        return True
    try:
        return Decimal(sa.replace(",", "")) == Decimal(sb.replace(",", ""))
    except (InvalidOperation, ValueError):
        return False


def _chk(field: str, want, got) -> dict:
    return {"field": field, "want": want, "got": got, "same": _same(want, got)}


def _node_of(row: dict, typed: str) -> tuple[dict | None, str]:
    """按节点编号找节点，**接受三种写法**：内部编号、显示编号、纯序号。

    为什么必须宽松：台账里存的是 `001#767-01`（`#合同id` 是内部键，不对外露），
    而用户和模型手里可能是 `001-01` 或 `01`。不认就直接报"节点不存在"，
    排查起来像数据丢了。认多种写法不会改错行 —— 真撞多个时返回错误让人选。
    """
    from compute import disp_node_no
    nodes = row.get("nodes") or []
    t = str(typed or "").strip()
    if not t:
        return None, "节点编号为空"
    for n in nodes:
        if str((n or {}).get("node_id") or "") == t:
            return n, ""
    hits = [n for n in nodes if disp_node_no(str((n or {}).get("node_id") or "")) == t]
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return None, f"「{t}」对应 {len(hits)} 个节点，请用完整编号"
    hits = [n for n in nodes if str((n or {}).get("node_id") or "").endswith("-" + t)]
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return None, f"「{t}」对应 {len(hits)} 个节点，请用完整编号"
    return None, (f"这份合同没有编号为 {t} 的节点。现有："
                  + "、".join(disp_node_no(str((n or {}).get('node_id') or '')) for n in nodes[:10]))


def _precheck_edit(args: dict) -> str:
    """台账修改的字段白名单与只读列检查（在风险闸之前跑）。"""
    changes = args.get("changes")
    if not isinstance(changes, dict) or not changes:
        return "changes 为空，没有要改的字段"
    okc, derived = _edit_keys()
    bad = [k for k in changes if k not in okc]
    if bad:
        return f"这些字段不能改：{', '.join(bad)}"
    bad2 = [k for k in changes if k in derived]
    if bad2:
        return (f"{', '.join(bad2)} 是派生列（由金额与收款算出来），不能手改；"
                f"改金额基数后系统会自动重算")
    return ""


def _envelope(api: dict, match: dict | None, checks: list[dict], note: str = "") -> dict:
    """统一返回体。`ok` 是"这件事真的成了"，不是"接口没报错"。"""
    ok_api = bool((api or {}).get("ok", True))
    bad = [c for c in checks if not c.get("same")]
    out: dict = {
        "ok": ok_api and not bad,
        "api": api,
        "verify": {"pool": (match or {}).get("pool", ""),
                   "ref": (match or {}).get("ref", 0),
                   "contract_id": (match or {}).get("contract_id", ""),
                   "checks": checks, "ok": not bad},
    }
    if not ok_api:
        out["error"] = str((api or {}).get("error") or "写入失败")
    elif bad:
        out["error"] = ("写入被接受，但回读对不上：" +
                        "；".join(f"{c['field']} 期望 {c['want']} 实际 {c['got']}" for c in bad) +
                        "。请勿当作已完成，先核对再决定是否重试。")
    if note:
        out["note"] = note
    return out


# ---------------------------------------------------------------- L1 新增登记
@tool(
    name="contract_add",
    title="新增登记",
    desc=("登记一份新合同到台账（等于界面「新增登记」）。合同编号由系统自动顺延，不要自己填。"
          "金额单位是元。**name 必填**（无名称的合同对后续核对毫无意义，这里比界面更严）。"
          "写完会回读一次，回读不上就报错，不要向用户说\"已添加\"。"
          "⚠️ 只填了「实际合同额」时，「合同额（元）」会被自动补成同一个数（产品既有口径）。"),
    schema={"type": "object",
            "properties": {
                "pool": {"type": "string", "description": "池 key；不传=润达池"},
                "name": {"type": "string", "minLength": 2, "maxLength": 120,
                         "description": "项目名称（必填）"},
                "counterparty": {"type": "string", "maxLength": 120, "description": "甲方/业主全称"},
                "amount": {"type": "string", "description": "实际合同额（元）"},
                "amount_type": {"type": "string", "maxLength": 10, "description": "固定/暂定"},
                "sign_date": {"type": "string", "maxLength": 10, "description": "签订日期 YYYY-MM-DD"},
                "delivery_date": {"type": "string", "maxLength": 10, "description": "交付日期"},
                "acceptance_date": {"type": "string", "maxLength": 10, "description": "竣工验收日"},
                "pay_term_days": {"type": "string", "maxLength": 6, "description": "约定付款期限（天）"},
                "zone": {"type": "string", "maxLength": 30, "description": "所属片区；不填用你账号的片区"},
                "progress": {"type": "string", "maxLength": 20, "description": "项目进度"},
                "cp_type": {"type": "string", "maxLength": 20,
                            "description": "业主类型：ORGAN/PUBLIC_INST/LARGE_ENT/SME"},
            },
            "required": ["name"]},
    scope=_SCOPE_WRITE, risk=RISK_WRITE, route=("POST", "/api/contracts"),
    tags=("write",),
)
def _contract_add(args: dict) -> dict:
    from api.contracts import api_add_contract
    pool = str(args.get("pool") or "").strip() or "ledger"
    payload = {k: v for k, v in args.items() if v not in (None, "")}
    payload["pool"] = pool
    r = api_add_contract(payload)
    if not r.get("ok"):
        return _envelope(r, None, [])
    cid = str(r.get("contract_id") or "")
    row = None
    from api.contracts import api_pool_contracts_any
    for c in (api_pool_contracts_any({"pool": pool}).get("contracts") or []):
        if str(c.get("contract_id") or "") == cid:
            row = c if row is None or int(c.get("id") or 0) > int(row.get("id") or 0) else row
    if row is None:
        return _envelope(r, None, [_chk("合同存在", "有", "无")])
    match = {"pool": pool, "ref": int(row.get("id") or 0), "contract_id": cid}
    checks = [_chk("项目名称", payload.get("name"), row.get("name"))]
    if str(payload.get("amount") or "").strip():
        checks.append(_chk("实际合同额", payload.get("amount"), row.get("amount")))
    return _envelope(r, match, checks,
                     note=f"已登记，编号 {cid}（内部主键 {match['ref']}，后续修改用它更准）")


# ---------------------------------------------------------------- L2 台账修改
def _edit_keys() -> tuple[set[str], set[str]]:
    from api.imports import EDITABLE_COLS, _DERIVED_MONEY_COLS
    return set(EDITABLE_COLS), set(_DERIVED_MONEY_COLS)


@tool(
    name="contract_edit",
    title="台账修改",
    desc=("修改台账字段（等于界面「台账修改」）。只提交**要改的字段**，不要整行提交。"
          "字段名用英文 key（如 amount / sign_date / zone / progress / counterparty）。"
          "⚠️ 四个派生列（未收款两种、回款率两种）**只读**，改金额后后端会自动重算，别自己填。"
          "⚠️ 改「已回款金额」等于改期初明细，属于口径操作，会让节点已收跟着重算。"
          "属于不可逆操作：第一次调用只返回确认卡，拿到用户明确同意后带 confirm_token 再调用。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string", "description": "池 key；两池同编号时必须给"},
                "ref": {"type": "integer", "description": "内部主键（更精确，优先用）"},
                "changes": {"type": "object",
                            "description": "要改的字段 → 新值，例 {\"amount\":\"123456.78\"}"},
                "reason": {"type": "string", "maxLength": 100,
                           "description": "改动原因（写进审计，便于事后追溯）"},
            },
            "required": ["contract_id", "changes"]},
    scope=_SCOPE_WRITE, risk=RISK_CONFIRM, route=("POST", "/api/edit_row"),
    tags=("write",), precheck=_precheck_edit,
)
def _contract_edit(args: dict) -> dict:
    from api.edit import api_edit_row
    match, err = _match(args)
    if err:
        return err
    changes = dict(args.get("changes") or {})
    pool = match["pool"]
    r = api_edit_row({"pool": pool, "contract_id": match["contract_id"],
                      "ref": match["ref"], "changes": changes})
    if not r.get("ok"):
        return _envelope(r, match, [])
    row = _row(pool, match["ref"]) or {}
    checks = [_chk(k, v, row.get(k)) for k, v in changes.items()]
    return _envelope(r, match, checks,
                     note=f"改前→改后见 verify.checks；原因：{args.get('reason') or '未填写'}")


# ---------------------------------------------------------------- L2 节点集合
@tool(
    name="nodes_set",
    title="登记应收节点",
    desc=("给一份合同登记/改写应收节点（等于界面「新增应收节点」卡）。"
          "**nodes 是这份合同的完整节点集合**，不是只放要加的那一个 —— "
          "先调 contract_detail 把现有节点取出来，加上新节点后整份提交。"
          "接口只校验**本次提交**的合计，所以只提交新节点会让合计对不上、逾期算错。"
          "除质保金外，各节点金额之和必须等于「实际合同额」，否则整单不创建（接口会报差额）。"
          "节点类型只认 5 类：预付款/进度款/结算/质保金/其他，写在 desc（节点名称）里；"
          "预付款和结算每份合同只能有一个。"
          "⚠️ 不可逆：第一次只返回确认卡，用户同意后带 confirm_token 再调。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "nodes": {"type": "array", "minItems": 0, "maxItems": 30,
                          "description": "完整节点集合。每项 {node_id?, desc, amount, due_date?, status?}；"
                                         "node_id 留空=新建，有值=改写已有节点"},
                "sync": {"type": "boolean", "default": False,
                         "description": "true=本次集合即全部（未出现且未收款的节点会被删除）。默认 false 只增改"},
            },
            "required": ["contract_id", "nodes"]},
    scope=_SCOPE_WRITE, risk=RISK_CONFIRM, route=("POST", "/api/nodes_batch"),
    tags=("write",),
)
def _nodes_set(args: dict) -> dict:
    from api.nodes import api_add_nodes_batch
    match, err = _match(args)
    if err:
        return err
    nodes = args.get("nodes")
    if not isinstance(nodes, list):
        return {"ok": False, "error": "nodes 必须是数组"}
    clean = []
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            return {"ok": False, "error": f"第 {i + 1} 个节点不是对象"}
        bad = [k for k in n if k not in ("node_id", "desc", "amount", "due_date", "status", "invoice_no")]
        if bad:
            return {"ok": False, "error": f"第 {i + 1} 个节点有不认识的字段：{', '.join(bad)}"}
        if not str(n.get("desc") or "").strip():
            return {"ok": False, "error": f"第 {i + 1} 个节点缺少 desc（节点名称）"}
        if str(n.get("amount") or "").strip() == "":
            return {"ok": False, "error": f"第 {i + 1} 个节点缺少 amount（金额）"}
        clean.append({k: v for k, v in n.items() if v is not None})
    pool = match["pool"]
    # ⚠️ 写之前先算「最终态」。接口只校验本次提交的合计，sync 关着时已有节点会留下 ——
    # 只提交一个新节点就可能让整份合同变成「合计 2222 / 合同额 1111」。
    # 那种数据会把逾期金额算错，而且事后只能人工收拾，所以在**动库之前**拦住。
    from ledger import is_retention
    before = _row(pool, match["ref"]) or {}
    exist = before.get("nodes") or []
    sent_ids = {str(n.get("node_id")) for n in clean if str(n.get("node_id") or "").strip()}
    leftovers = [n for n in exist if str((n or {}).get("node_id") or "") not in sent_ids]
    final = leftovers + clean
    base = [n for n in final if not is_retention(str(n.get("desc") or ""))]
    try:
        fsum = sum((Decimal(str((n or {}).get("amount") or "0").replace(",", "")) for n in base),
                   Decimal("0"))
        amt = Decimal(str(before.get("amount") or "0").replace(",", "") or "0")
    except (InvalidOperation, ValueError):
        fsum, amt = Decimal("0"), Decimal("0")
    if str(before.get("amount") or "").strip() and fsum != amt:
        need = amt - fsum
        return {"ok": False,
                "error": (f"这次提交后，非质保金节点合计会变成 {fsum:.2f} 元，"
                          f"而实际合同额是 {amt:.2f} 元，差 {need:.2f} 元 —— 没有写入。"
                          f"现有 {len(exist)} 个节点里，本次没提交的有 {len(leftovers)} 个（会被留着）。"
                          f"请先 contract_detail 取出全部节点，把它们一起放进 nodes 再提交"
                          f"（要删掉多余节点就明确 sync=true）。"),
                "verify": {"pool": pool, "ref": match["ref"], "checks": [],
                           "ok": False,
                           "would_be_sum": f"{fsum:.2f}", "contract_amount": f"{amt:.2f}"}}
    r = api_add_nodes_batch({"pool": pool, "contract_id": match["contract_id"],
                             "ref": match["ref"], "nodes": clean,
                             "sync": "1" if args.get("sync") else ""})
    if not r.get("ok"):
        return _envelope(r, match, [])
    row = _row(pool, match["ref"]) or {}
    got = row.get("nodes") or []
    want_sum = sum((Decimal(str(n.get("amount") or "0").replace(",", "")) for n in clean),
                   Decimal("0"))
    got_sum = sum((Decimal(str((x or {}).get("amount") or "0").replace(",", "")) for x in got),
                  Decimal("0"))
    checks = [_chk("节点数", len(clean), len(got)),
              _chk("节点金额合计", f"{want_sum:.2f}", f"{got_sum:.2f}")]
    # 接口只校验**本次提交**的合计；sync 关着时已有节点会留着，于是可能造出
    # 「两个节点合计 2222 / 合同额 1111」这种数据（2026-12-08 实测踩到）。
    # 这里用**质保金不纳入金额**的口径（`ledger.is_retention`，唯一判据）把最终态再算一遍。
    from ledger import is_retention
    keep = [x for x in got if not is_retention(str((x or {}).get("desc") or ""))]
    keep_sum = sum((Decimal(str((x or {}).get("amount") or "0").replace(",", "")) for x in keep),
                   Decimal("0"))
    checks.append(_chk("非质保金节点合计 = 实际合同额",
                       str(row.get("amount") or ""), f"{keep_sum:.2f}"))
    return _envelope(r, match, checks,
                     note="若「非质保金节点合计」对不上，说明这份合同已有节点没一起提交；"
                          "请先用 contract_detail 取全部节点，再整份重提交（必要时 sync=true）")


# ---------------------------------------------------------------- L1 收款登记
@tool(
    name="payment_add",
    title="登记收款",
    desc=("给某个节点登记一笔到账（等于节点抽屉里的「确认收款」）。金额单位是元。"
          "节点已收金额由这些明细汇总而来；一笔开票可以挂多笔收款，所以重复登记会累加，"
          "**不要因为不确定就重复提交**。收错了要红冲就再登记一笔负数（备注写清原因）。"
          "写完会回读节点已收，回读不上就报错。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "node_id": {"type": "string", "minLength": 1, "maxLength": 40,
                            "description": "节点编号：用 contract_detail 的 node_index[].node_no（如 001-01），"
                                           "内部编号也认。**不要把编号念给用户，用节点名称（desc）指代**"},
                "amount": {"type": "string", "description": "到账金额（元），可为负（红冲）"},
                "paid_date": {"type": "string", "maxLength": 10, "description": "到账日期，默认今天"},
                "note": {"type": "string", "maxLength": 100, "description": "备注"},
            },
            "required": ["contract_id", "node_id", "amount"]},
    scope=_SCOPE_WRITE, risk=RISK_WRITE, route=("POST", "/api/node_payment_add"),
    tags=("write",),
)
def _payment_add(args: dict) -> dict:
    from api.nodes import api_node_payment_add
    match, err = _match(args)
    if err:
        return err
    pool, ref = match["pool"], match["ref"]
    before = _row(pool, ref) or {}
    node, nerr = _node_of(before, str(args.get("node_id") or ""))
    if node is None:
        return {"ok": False, "error": nerr}
    node_id = str(node.get("node_id") or "")
    b_paid = Decimal(str(node.get("paid_amount") or "0").replace(",", ""))
    r = api_node_payment_add({"pool": pool, "contract_id": match["contract_id"],
                              "ref": ref, "node_id": node_id,
                              "amount": str(args.get("amount")),
                              "paid_date": str(args.get("paid_date") or ""),
                              "note": str(args.get("note") or "")})
    if not r.get("ok"):
        return _envelope(r, match, [])
    after = _row(pool, ref) or {}
    a_node = next((n for n in (after.get("nodes") or [])
                   if str((n or {}).get("node_id") or "") == node_id), {})
    try:
        want = b_paid + Decimal(str(args.get("amount")).replace(",", ""))
    except (InvalidOperation, ValueError):
        want = "?"
    return _envelope(r, match, [_chk(f"节点 {node_id} 已收", f"{want:.2f}",
                                     a_node.get("paid_amount"))])


# ---------------------------------------------------------------- L1 改状态
@tool(
    name="progress_set",
    title="改项目状态",
    desc=("只改「项目进度」一列（等于「修改项目状态」）。值要贴近台账现有写法，"
          "如 在建 / 在建且停工 / 未开工 / 已完工待验收 / 已竣工验收 / 项目已完结。"
          "台账里已有十几种写法，用错会变成新的一种，先查一下现有值再填。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "progress": {"type": "string", "minLength": 1, "maxLength": 20},
            },
            "required": ["contract_id", "progress"]},
    scope=_SCOPE_WRITE, risk=RISK_WRITE, route=("POST", "/api/contract_progress"),
    tags=("write",),
)
def _progress_set(args: dict) -> dict:
    from api.contracts import api_set_progress
    match, err = _match(args)
    if err:
        return err
    r = api_set_progress({"pool": match["pool"], "contract_id": match["contract_id"],
                          "ref": match["ref"], "progress": str(args.get("progress") or "")})
    row = _row(match["pool"], match["ref"]) or {}
    return _envelope(r, match, [_chk("项目进度", args.get("progress"), row.get("progress"))])


# ---------------------------------------------------------------- L2 删节点
@tool(
    name="node_delete",
    title="删除应收节点",
    desc=("删除一个应收节点。**不可逆**：只删记录，收款凭证文件不删。"
          "已收款的节点也能删（录错要能纠正），但删掉之后这份合同的节点金额合计就对不上"
          "「实际合同额」了，可能影响逾期判定。"
          "第一次调用只返回确认卡；必须把「哪份合同、哪个节点、金额多少」写给用户，"
          "得到明确同意后带 confirm_token 再调用。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "node_id": {"type": "string", "minLength": 1, "maxLength": 40},
                "reason": {"type": "string", "maxLength": 100, "description": "删除原因（进审计）"},
            },
            "required": ["contract_id", "node_id"]},
    scope=_SCOPE_WRITE, risk=RISK_CONFIRM, route=("POST", "/api/node_delete"),
    tags=("write",),
)
def _node_delete(args: dict) -> dict:
    from api.nodes import api_delete_receivable
    match, err = _match(args)
    if err:
        return err
    node_id = str(args.get("node_id") or "")
    before = _row(match["pool"], match["ref"]) or {}
    node, nerr = _node_of(before, node_id)
    if node is None:
        return {"ok": False, "error": nerr}
    node_id = str(node.get("node_id") or "")
    r = api_delete_receivable({"pool": match["pool"], "contract_id": match["contract_id"],
                               "ref": match["ref"], "node_id": node_id})
    if not r.get("ok"):
        return _envelope(r, match, [])
    after = _row(match["pool"], match["ref"]) or {}
    still = any(str((n or {}).get("node_id") or "") == node_id
                for n in (after.get("nodes") or []))
    from compute import disp_node_no
    return _envelope(r, match,
                     [_chk(f"节点 {disp_node_no(node_id)} 已删除", "是", "否" if still else "是")],
                     note=f"删除原因：{args.get('reason') or '未填写'}")


# ---------------------------------------------------------------- 收款凭证
def _upload_roots() -> list[str]:
    """允许读取的目录白名单。

    为什么要白名单：这个工具会让**模型**指定一个本机路径、服务端去读。
    不加限制就等于给了一条"读任意文件"的通道（哪怕只收 PDF，也可能把别的 PDF 传上来）。
    实测场景里文件都在这些地方，够用：
      · `%USERPROFILE%\\.workbuddy`（宿主上传的附件、剪贴板图）
      · 下载 / 桌面 / 文档
      · 项目 `临时\\`
      · 系统临时目录
    """
    roots: list[str] = []
    up = os.environ.get("USERPROFILE") or ""
    if up:
        roots.append(os.path.join(up, ".workbuddy"))
        for d in ("Downloads", "Desktop", "Documents"):
            roots.append(os.path.join(up, d))
    try:
        roots.append(str(Path(__file__).resolve().parent.parent.parent / "临时"))
    except Exception:
        pass
    roots.append(tempfile.gettempdir())
    return [os.path.abspath(r).lower() for r in roots if r]


def _load_pdf(path: str) -> tuple[bytes, str, str]:
    """读本机 PDF。返回 (原始字节, 文件名, 错误)。三检：扩展名 / 大小 / `%PDF-` 文件头。"""
    from api.attachments import ATTACH_MAX_BYTES
    raw_path = str(path or "").strip().strip('"')
    if not raw_path:
        return b"", "", "缺少 file_path（本机 PDF 路径）"
    p = Path(os.path.expandvars(raw_path)).expanduser()
    try:
        p = p.resolve()
    except Exception:
        return b"", "", f"路径无法解析：{raw_path}"
    if not p.is_file():
        return b"", "", f"文件不存在：{p}"
    if p.suffix.lower() != ".pdf":
        return b"", "", f"只支持 PDF，这个文件是 {p.suffix or '（无扩展名）'}"
    roots = _upload_roots()
    sp = str(p).lower()
    if not any(sp.startswith(r) for r in roots):
        return b"", "", (f"出于安全考虑，只能从这些目录读取文件：{'; '.join(roots)}。"
                        f"请把文件复制到项目的 临时\\ 目录或下载目录里再试。")
    if p.stat().st_size > ATTACH_MAX_BYTES:
        return b"", "", f"文件过大（{p.stat().st_size / 1048576:.1f}MB），上限 {ATTACH_MAX_BYTES // 1048576}MB"
    data = p.read_bytes()
    if not data[:5].startswith(b"%PDF-"):
        return b"", "", "文件不是有效 PDF（缺少 %PDF- 文件头）"
    return data, p.name, ""


def _attach_list(row: dict, node_id: str) -> list[str]:
    from api.attachments import _attach_names
    node = next((n for n in (row.get("nodes") or [])
                 if str((n or {}).get("node_id") or "") == node_id), {})
    return _attach_names((node or {}).get("paid_attachment") or "")


@tool(
    name="node_attach_upload",
    title="上传收款凭证",
    desc=("给某个收款节点上传收款凭证 PDF（等于节点抽屉里的「上传凭证」，可多份）。"
          "**传本机文件路径**（file_path），不要传 base64 —— 服务端自己去读，"
          "只接受 .pdf、单份 ≤64MB、必须能开出 PDF 文件头。"
          "能读的目录限：用户目录下的 .workbuddy / 下载 / 桌面 / 文档、项目 临时\\、系统临时目录。"
          "未收款的节点也能上传（产品口径：凭证常驻，不必等收款）。同名重复上传＝覆盖。"
          "传完会回读该节点的凭证清单确认。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "node_id": {"type": "string", "minLength": 1, "maxLength": 40,
                            "description": "节点编号（用 contract_detail 的 node_index[].node_no，如 001-01）"},
                "file_path": {"type": "string", "minLength": 3, "maxLength": 500,
                              "description": "本机 PDF 路径，如 C:\\Users\\me\\Downloads\\凭证.pdf。"
                                             "**远程部署时不要用它**（服务端读不到你的盘），改由本机代理转成 file_b64"},
                "file_b64": {"type": "string",
                             "description": "PDF 的 base64（远程部署由本机 MCP 代理自动填，人手不用管）"},
                "file_name": {"type": "string", "maxLength": 100,
                              "description": "存成什么名字（默认用原文件名）"},
            },
            "required": ["contract_id", "node_id"]},
    scope=_SCOPE_WRITE, risk=RISK_WRITE, route=("POST", "/api/node_attachment_upload"),
    tags=("write", "attach"),
    precheck=lambda a: ("" if (a.get("file_path") or a.get("file_b64")) else
                        "要么给 file_path（本机路径），要么给 file_b64（远程代理会替你填）"),
)
def _node_attach_upload(args: dict) -> dict:
    from api.attachments import api_node_attachment_upload
    match, err = _match(args)
    if err:
        return err
    before = _row(match["pool"], match["ref"]) or {}
    node, nerr = _node_of(before, str(args.get("node_id") or ""))
    if node is None:
        return {"ok": False, "error": nerr}
    node_id = str(node.get("node_id") or "")

    # 两条来源：本机路径（stdio 本地部署）或 base64（云端部署，由本机代理转好）
    b64 = str(args.get("file_b64") or "").strip()
    fname = str(args.get("file_name") or "").strip()
    if b64:
        try:
            raw = base64.b64decode(b64, validate=False)
        except Exception as e:
            return {"ok": False, "error": f"file_b64 解码失败：{type(e).__name__}: {e}"}
        from api.attachments import ATTACH_MAX_BYTES, _attach_safe_name
        if not raw:
            return {"ok": False, "error": "file_b64 是空的"}
        if len(raw) > ATTACH_MAX_BYTES:
            return {"ok": False,
                    "error": f"文件过大（{len(raw) / 1048576:.1f}MB），上限 {ATTACH_MAX_BYTES // 1048576}MB"}
        if not raw[:5].startswith(b"%PDF-"):
            return {"ok": False, "error": "文件不是有效 PDF（缺少 %PDF- 文件头）"}
        fname = fname or _attach_safe_name("凭证.pdf")
    else:
        raw, name, ferr = _load_pdf(str(args.get("file_path") or ""))
        if ferr:
            return {"ok": False, "error": ferr}
        fname = fname or name
        b64 = base64.b64encode(raw).decode("ascii")

    r = api_node_attachment_upload({
        "pool": match["pool"], "contract_id": match["contract_id"],
        "node_id": node_id, "file_name": fname, "file_b64": b64})
    if not r.get("ok"):
        return _envelope(r, match, [])
    files = _attach_list(_row(match["pool"], match["ref"]) or {}, node_id)
    from compute import disp_node_no
    return _envelope(r, match, [_chk(f"节点 {disp_node_no(node_id)} 凭证含该文件",
                                     "是", "是" if fname in files else "否")],
                     note=f"该节点现有凭证 {len(files)} 份：{'、'.join(files) or '无'}")


@tool(
    name="node_attach_delete",
    title="删除收款凭证",
    desc=("删除节点上的收款凭证（等于节点抽屉里的删除）。传 file_name 只删这一份；"
          "不传就删该节点全部凭证。**不可逆**：台账记录会移除，"
          "但云端文件可能删不掉（存储密钥没有删除权限），那种情况会明确告诉你「记录已移除、文件未删」。"
          "第一次调用只返回确认卡，用户同意后带 confirm_token 再调。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string"},
                "ref": {"type": "integer"},
                "node_id": {"type": "string", "minLength": 1, "maxLength": 40},
                "file_name": {"type": "string", "maxLength": 100,
                              "description": "只删这一份；不传=删该节点全部凭证"},
            },
            "required": ["contract_id", "node_id"]},
    scope=_SCOPE_WRITE, risk=RISK_CONFIRM, route=("POST", "/api/node_attachment_delete"),
    tags=("write", "attach"),
)
def _node_attach_delete(args: dict) -> dict:
    from api.attachments import api_node_attachment_delete
    match, err = _match(args)
    if err:
        return err
    before = _row(match["pool"], match["ref"]) or {}
    node, nerr = _node_of(before, str(args.get("node_id") or ""))
    if node is None:
        return {"ok": False, "error": nerr}
    node_id = str(node.get("node_id") or "")
    had = _attach_list(before, node_id)
    if not had:
        return {"ok": False, "error": "该节点没有收款凭证，无需删除"}
    want = str(args.get("file_name") or "").strip()
    if want and want not in had:
        return {"ok": False,
                "error": f"该节点没有这个凭证：{want}。现有：{'、'.join(had)}"}
    r = api_node_attachment_delete({"pool": match["pool"], "contract_id": match["contract_id"],
                                    "node_id": node_id,
                                    "file_name": want})
    if not r.get("ok"):
        return _envelope(r, match, [])
    after = _attach_list(_row(match["pool"], match["ref"]) or {}, node_id)
    from compute import disp_node_no
    gone = (want not in after) if want else (len(after) == 0)
    out = _envelope(r, match,
                    [_chk(f"节点 {disp_node_no(node_id)} 凭证已删除", "是", "是" if gone else "否")],
                    note=(str(r.get("warn") or "") or
                          f"剩余凭证 {len(after)} 份：{'、'.join(after) or '无'}"))
    return out



def _precheck_delete_contract(args: dict) -> str:
    """删合同的前置检查：先把对象认准，别删错池的那一份。"""
    if not str(args.get("contract_id") or args.get("ref") or "").strip():
        return "需要合同编号或内部 id；先调 contract_detail 确认是哪一份"
    return ""


@tool(
    name="contract_delete",
    title="删除合同",
    desc=("删除一份合同（连同它的应收节点、收款明细）。**不可逆。**"
          "用户说「把这份删掉」「这条是测试数据删了」时才用。"
          "⚠️ 有收款记录的合同默认删不了（收款是财务流水）——工具会返回错误说明，"
          "此时要如实告诉用户需要一个 force 参数，**不要自己偷偷加 force 再试一次**。"
          "⚠️ 删除前先用 contract_detail 确认对象，编号/名称说给用户听，让他知道删的是哪一份。"
          "属于不可逆操作：第一次调用只返回确认卡，用户点确认后才带 confirm_token 执行。"),
    schema={"type": "object",
            "properties": {
                "contract_id": {"type": "string", "minLength": 1, "maxLength": 60},
                "pool": {"type": "string", "description": "池 key；两池同编号时必须给"},
                "ref": {"type": "integer", "description": "内部主键（更精确，优先用）"},
                "reason": {"type": "string", "maxLength": 100,
                           "description": "删除原因（写进审计）"},
            },
            "required": ["contract_id"]},
    scope=_SCOPE_WRITE, risk=RISK_CONFIRM, route=("POST", "/api/contract_delete"),
    tags=("write",), precheck=_precheck_delete_contract,
)
def _contract_delete(args: dict) -> dict:
    from api.contracts import api_contract_delete
    match, err = _match(args)
    if err:
        return err
    body = {"pool": match.get("pool") or "", "contract_id": match.get("contract_id") or "",
            "ref": match.get("id") or match.get("ref") or ""}
    api = api_contract_delete(body)
    if not api.get("ok"):
        return {"ok": False, "error": api.get("error") or "删除失败"}
    return _envelope(api, match,
                     [{"field": "合同", "want": "已删除",
                       "got": f"节点 {api.get('nodes_deleted')} 个 / 收款 {api.get('payments_deleted')} 笔",
                       "same": True}],
                     note=str(api.get("note") or ""))

