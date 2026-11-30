# -*- coding: utf-8 -*-
"""操作日志（2026-11-10）。

用户口径
--------
「加个全局日志到系统设置页：企管能看到自己公司下所有人的日志，管理员能看到所有公司的日志，
按公司分类好，默认只显示一个公司的日志。」

设计取舍
--------
· **在分发器统一记**，不在每个接口里各写一行 —— 与「数据一个出口」同一个思路：
  新增接口自动被记录，不会因为忘了加埋点而漏。位置：`server.Handler.do_POST`。
· 只记**改数据的动作**（POST），不记查询；登录/登出/标记已读不记（噪音）。
· 口令、token、密钥、base64 正文一律**脱敏**后才落库；正文截断保存，避免把整份 CSV 塞进来。
· 失败的动作也记（result=FAILED），用来查「谁试过改但没改成」。
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
import time

# 路径 → (动作名, 对象类型)。没列到的路径用「POST 路径」当动作名，仍然会被记录。
ACTIONS: dict[str, tuple[str, str]] = {
    "/api/contracts": ("新增合同", "contract"),
    "/api/rm_contracts": ("新增合同（池2）", "contract"),
    "/api/import": ("导入数据", "contract"),
    "/api/contract_progress": ("修改项目进度", "contract"),
    "/api/rm_contract_progress": ("修改项目进度（池2）", "contract"),
    # ⚠️ 2026-11-10 实测纠错：edit_field_set 是**读**（返回可改栏位），edit_row 才是保存。
    # 之前把读接口标成「修改字段」，打开修改卡就误记一条，已改为只记 edit_row。
    "/api/edit_row": ("保存修改（合同字段）", "contract"),
    "/api/rm_edit_row": ("保存修改（合同字段·池2）", "contract"),
    "/api/nodes_batch": ("新增/修改节点", "node"),
    "/api/node_update": ("修改节点", "node"),
    "/api/node_delete": ("删除节点", "node"),
    "/api/node_attachment_upload": ("上传收款凭证", "node"),
    "/api/node_attachment_delete": ("删除收款凭证", "node"),
    "/api/node_request_review": ("审批节点申请", "node_request"),
    "/api/actions": ("登记催收动作", "action"),
    "/api/action_delete": ("删除催收动作", "action"),
    "/api/attachment_upload": ("上传动作附件", "action"),
    "/api/attachment_delete": ("删除动作附件", "action"),
    "/api/draft": ("生成文书", "draft"),
    "/api/draft_save": ("保存文书", "draft"),
    "/api/draft_delete": ("删除文书", "draft"),
    "/api/users_save": ("新建/修改账号", "user"),
    "/api/users_delete": ("删除账号", "user"),
    "/api/company_save": ("新建/修改企业", "company"),
    "/api/company_del_request": ("申请删除企业", "company"),
    "/api/company_del_review": ("确认/取消删除企业", "company"),
    "/api/pool_save": ("新建池/改池名", "pool"),
    # 2026-11-28 用户口径「已删除的没法看」：删除类接口原来散落在 ACTIONS 外面，
    # 删了池/收款明细/我方信息，日志里一条都没有。删除必须留痕，且要能看出删的是谁。
    "/api/pool_del": ("删除池", "pool"),
    "/api/node_payment_del": ("删除收款明细", "node"),
    "/api/app_company_del": ("删除我方信息", "settings"),
    # 2026-11-28 补齐：这三条接口原来没进 ACTIONS，日志里显示成 /api/xxx 给业务人看不懂
    "/api/import_preview": ("解析导入文件", "contract"),
    "/api/node_payment_add": ("新增收款明细", "node"),
    "/api/settings/test": ("测试模型连接", "settings"),
    "/api/notice_send": ("发送通知", "notice"),
    "/api/feedback": ("反馈问题", "notice"),
    "/api/settings": ("修改系统设置", "settings"),
    "/api/app": ("修改我方信息", "settings"),
    "/api/collection_rebuild": ("重建催收队列", "system"),
    "/api/kb_rebuild": ("重建知识库", "system"),
    "/api/receivables": ("新增应收节点", "node"),
    "/api/rm_receivables": ("新增应收节点（池2）", "node"),
    "/api/dashboard_export": ("导出报表", "system"),
    "/api/patrol": ("运行巡检", "system"),
    "/api/providers": ("修改模型通道", "settings"),
}

# 不记录：登录/登出/标记已读/建首个管理员（登录行为另有会话，不算数据变更）
SKIP = {"/api/login", "/api/logout", "/api/notice_read", "/api/notices_read",
        "/api/setup", "/api/setup_state",
        "/api/chat",           # 对话：内容大且不是数据变更
        "/api/audit", "/api/audit_events", "/api/leak_audit",
        # 读接口（名字像写，其实是取可改栏位）
        "/api/edit_field_set", "/api/rm_edit_field_set"}

_SENSITIVE = re.compile(r"(pass|pwd|secret|token|api_?key|salt|authorization)", re.I)
_B64_FIELDS = {"file_b64", "content_b64", "pdf_b64"}


_DROP = object()          # 该字段整条不落日志（不是脱敏，是没价值）

# 2026-11-12：详情的键名一律转中文 —— 日志是给人看的，
# `{"node_id": "..."}` 这种只有写代码的才读得懂。
_KEY_CN = {
    "contract_id": "合同编号", "contract_name": "合同名称", "contract": "合同",
    "node_id": "节点编号", "node_name": "节点名称", "desc": "节点名称",
    "file_name": "文件名", "files": "文件", "pool": "池", "lib": "库", "libs": "库",
    "name": "名称", "key": "池标识", "id": "编号",
    "company_id": "企业", "company_name": "企业名称",
    "request_id": "申请号", "user_id": "账号ID", "account": "账号",
    "role": "身份", "roles": "身份", "zones": "片区", "zone": "片区",
    "path": "文件", "amount": "金额", "due_date": "到账日",
    "paid_amount": "已收金额", "invoice_no": "发票号",
    "changes": "改动", "text": "内容", "status": "状态",
    "q": "关键词", "limit": "条数", "company": "企业",
    "password": "口令", "phone": "电话", "email": "邮箱",
    "seed": "数据版本", "scope": "范围", "id_list": "编号清单",
}


def _cn_key(k) -> str:
    return _KEY_CN.get(str(k), str(k))


def _fmt_val(v) -> str:
    """嵌套对象/数组也展开成中文键，别把 dict 的 repr 直接塞进日志。"""
    if isinstance(v, dict):
        inner = "，".join("%s=%s" % (_cn_key(a), _fmt_val(b)) for a, b in v.items())
        return "{" + inner + "}"
    if isinstance(v, list):
        return "[" + "、".join(_fmt_val(x) for x in v) + "]"
    return str(v)


def _mask(key: str, val):
    # 2026-11-12：base64 原文和长度都**没有排查价值**，整条丢掉。
    # 原来写成 "<base64 1046 字符>"，详情里全是这种噪音，人根本读不下去。
    if key in _B64_FIELDS:
        return _DROP
    if _SENSITIVE.search(key):
        return "***"
    s = val if isinstance(val, (int, float, bool)) or val is None else str(val)
    if isinstance(s, str) and len(s) > 120:
        return s[:120] + "…"
    return s


def summarize(body, skip=()) -> str:
    """请求体摘要：键名中文 + 脱敏 + 去噪音 + 截断。

    输出形如「合同编号=CY-JL-2019-001；文件名=1.pdf；池=ledger」。
    `skip` 里的键不输出 —— 例如 `changes`，因为「改动 A → B」那段已经表达过了。
    """
    if not isinstance(body, dict):
        return ""
    try:
        parts = []
        for k, v in body.items():
            ks = str(k)
            if ks in skip:
                continue
            if ks in _B64_FIELDS:
                continue                      # base64 整条不记
            if _SENSITIVE.search(ks):
                parts.append("%s=***" % _cn_key(ks))
                continue
            if isinstance(v, (dict, list)):
                s = _fmt_val(v)
                if s in ("{}", "[]", ""):
                    continue
                parts.append("%s=%s" % (_cn_key(ks), s))
                continue
            s = str(v if v is not None else "").strip()
            if not s:
                continue                      # 空值不占篇幅
            if len(s) > 120:
                s = s[:120] + "…"
            parts.append("%s=%s" % (_cn_key(ks), s))
        txt = "；".join(parts)
    except Exception:
        return ""
    return txt[:800] + ("…" if len(txt) > 800 else "")


def _target(body: dict, result: dict) -> tuple[str, str]:
    """从入参/返回里挑出「这次动的是谁」。"""
    if not isinstance(body, dict):
        body = {}
    if not isinstance(result, dict):
        result = {}
    tid = ""
    # 2026-11-12：加 node_id —— 删凭证失败那条 body 里只有 node_id 没有 contract_id，
    # 原来「对象」列永远是空的，等于把最关键的信息丢了（节点编号本身就含合同号）。
    for k in ("contract_id", "contract", "user_id", "request_id",
              "node_id", "path", "account", "pool", "key", "id"):
        v = body.get(k)
        if v not in (None, ""):
            tid = str(v)
            break
    name = ""
    for k in ("contract_name", "name", "company_name", "title"):
        v = result.get(k) or body.get(k)
        if v not in (None, ""):
            name = str(v)
            break
    if not tid and isinstance(result.get("company"), dict):
        tid = str(result["company"].get("id") or "")
        name = name or str(result["company"].get("name") or "")
    return tid, name


def should_log(path: str, body) -> bool:
    """要不要记这条。读写双用/纯读接口一律在 SKIP 里，不靠猜请求体。"""
    return path not in SKIP


def facets(company_id: str = "", mine_user_id: str = "") -> dict:
    """表头筛选用到的可选值（2026-11-28）。

    只按企业范围取，不带 q/role/result 这些用户已选条件 —— 筛完一次下拉里
    只剩一个选项，就没法切回去了。动作按条数倒序，太多时前端自己截。
    """
    import repo_db
    where, args = [], []
    if company_id:
        where.append("company_id=%s")
        args.append(company_id)
    if mine_user_id:
        where.append("user_id=%s")
        args.append(mine_user_id)
    w = (" WHERE " + " AND ".join(where)) if where else ""
    acts = repo_db.db.rows(
        "SELECT action AS v, COUNT(*) AS n FROM audit_event" + w
        + " GROUP BY action ORDER BY n DESC", tuple(args))
    roles = repo_db.db.rows(
        "SELECT role AS v, COUNT(*) AS n FROM audit_event" + w
        + " GROUP BY role ORDER BY n DESC", tuple(args))
    tps = repo_db.db.rows(
        "SELECT target_type AS v, COUNT(*) AS n FROM audit_event" + w
        + " GROUP BY target_type ORDER BY n DESC", tuple(args))
    usrs = repo_db.db.rows(
        "SELECT user_id AS v, MAX(user_name) AS name, COUNT(*) AS n FROM audit_event" + w
        + " GROUP BY user_id ORDER BY n DESC", tuple(args))

    def _clean(rows):
        out = []
        for r in rows:
            v = str(r.get("v") or "")
            if v:
                out.append({"v": v, "n": int(r.get("n") or 0)})
        return out
    return {"actions": _clean(acts), "roles": _clean(roles),
            "targets": _clean(tps),
            "users": [{"v": str(r.get("v") or ""), "name": str(r.get("name") or ""),
                       "n": int(r.get("n") or 0)}
                      for r in usrs if str(r.get("v") or "")]}


def add(*, path: str, user: dict, body, result, company_id: str, company_name: str = "",
        ip: str = "") -> None:
    """写一条操作日志。任何异常都吞掉 —— 记日志不能影响业务。"""
    try:
        if not should_log(path, body):
            return
        action, ttype = ACTIONS.get(path, (path, ""))
        body = body if isinstance(body, dict) else {}
        ok = not (isinstance(result, dict) and result.get("ok") is False)
        tid, tname = _target(body, result if isinstance(result, dict) else {})
        _has_before = isinstance(result, dict) and isinstance(result.get("before"), dict) and bool(result["before"])
        # 有「改动 A → B」时，请求体里的 changes 就重复了，跳过不输出
        detail = summarize(body, skip=("changes",) if _has_before else ())
        # 2026-11-12：改动类操作把「原值 → 新值」放最前面 —— 详情被截断时，
        # 最有用的这段也要先看到。旧值由 _apply_edit_row 顺手带回（不额外查库）。
        if isinstance(result, dict) and isinstance(result.get("before"), dict) and result["before"]:
            _ap = result.get("applied") if isinstance(result.get("applied"), dict) else {}
            _lb = result.get("labels") if isinstance(result.get("labels"), dict) else {}
            pairs = []
            for k, ov in result["before"].items():
                pairs.append("%s: %s → %s" % (_lb.get(k) or k, ov or "(空)", _ap.get(k) or "(空)"))
            diff = "；".join(pairs)
            detail = ("改动 " + diff + (" | " + detail if detail else ""))[:800]
        if not ok and isinstance(result, dict):
            err = str(result.get("error") or "")[:200]
            detail = (detail + " | 失败：" + err) if detail else ("失败：" + err)
        row = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "company_id": str(company_id or ""),
            "company_name": str(company_name or ""),
            # 2026-11-12：操作人所属企业快照 —— 企管只看「本公司的人」时按这个过滤
            "user_company_id": str(user.get("company_id") or ""),
            "user_id": str(user.get("user_id") or ""),
            "user_name": str(user.get("name") or user.get("owner_key") or ""),
            "role": str(user.get("role") or ""),
            "action": action,
            "target_type": ttype,
            "target_id": tid[:128],
            "target_name": tname[:200],
            "detail": detail,
            "result": "OK" if ok else "FAILED",
            "ip": str(ip or "")[:64],
        }
        import repo_db
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO audit_event (ts, company_id, company_name, user_company_id, "
                    "user_id, user_name, role, action, target_type, target_id, target_name, "
                    "detail, result, ip) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (row["ts"], row["company_id"], row["company_name"], row["user_company_id"],
                     row["user_id"], row["user_name"], row["role"], row["action"],
                     row["target_type"], row["target_id"], row["target_name"],
                     row["detail"], row["result"], row["ip"]))
    except Exception:
        pass


def query(company_id: str, limit: int = 100, q: str = "",
          by_user_company: bool = False, mine_user_id: str = "",
          result: str = "", role: str = "", action: str = "",
          target_type: str = "", user_id: str = "", days: int = 0) -> list[dict]:
    """取日志（倒序）。`q` 在动作/对象/人名/详情里模糊匹配。

    `by_user_company=True`（企业管理员）→ 只看**操作人属于本企业**的记录：
    超管对本企业做的操作 `company_id` 记在本企业，但人不是本企业的，企管不该看到。
    历史行没有 `user_company_id` 快照时，退回按业务归属判断（保证老日志不消失）。

    `mine_user_id` 非空 → 再叠加「只看这个人」，配合 company_id 为空即可跨企业看自己。
    `result` = "ok" / "fail" 时只取成功 / 失败（2026-11-28 用户口径：筛选只要粗粒度，
    不要「成功-保存修改」这种细分组合）。老记录 result 为 NULL 视为成功。
    """
    import repo_db
    limit = max(1, min(int(limit or 100), 500))
    sql = ("SELECT id, ts, company_id, company_name, user_company_id, user_id, user_name, "
           "role, action, target_type, target_id, target_name, detail, result, ip "
           "FROM audit_event")
    args: list = []
    where = []
    if company_id:
        if by_user_company:
            where.append("(user_company_id=%s OR (user_company_id IS NULL AND company_id=%s))")
            args += [company_id, company_id]
        else:
            where.append("company_id=%s")
            args.append(company_id)
    if mine_user_id:
        where.append("user_id=%s")
        args.append(mine_user_id)
    if days and days > 0:
        # 2026-11-28：表头「时间」筛选 —— 1=今天 / 7=近七天 / 30=近三十天（含今天）
        where.append("ts >= %s")
        args.append((date.today() - timedelta(days=days - 1)).isoformat() + " 00:00:00")
    if role:
        where.append("role=%s")
        args.append(role)
    if action:
        # 2026-11-28：表头「操作」筛的是中文名（「删除池」），而库里老行存的是
        # /api/pool_del、新行存中文，同一个动作两种写法。这里按中文名反查出
        # 所有等价写法一起匹配，否则筛完一条都不剩。
        variants = {action}
        for _p, _meta in ACTIONS.items():
            _cn = _meta[0] if isinstance(_meta, (tuple, list)) and _meta else _meta
            if _cn == action:
                variants.add(_p)
        where.append("action IN (" + ",".join(["%s"] * len(variants)) + ")")
        args += sorted(variants)
    if target_type:
        where.append("target_type=%s")
        args.append(target_type)
    if user_id:
        where.append("user_id=%s")
        args.append(user_id)
    if result == "fail":
        where.append("result='FAILED'")
    elif result == "ok":
        where.append("(result IS NULL OR result<>'FAILED')")
    if q:
        like = f"%{q}%"
        where.append("(action LIKE %s OR target_id LIKE %s OR target_name LIKE %s "
                     "OR user_name LIKE %s OR detail LIKE %s)")
        args += [like] * 5
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT %s"
    args.append(limit)
    rows = repo_db.db.rows(sql, tuple(args))
    return [{"id": int(r.get("id") or 0), "ts": str(r.get("ts") or ""),
             "company_id": str(r.get("company_id") or ""),
             "company_name": str(r.get("company_name") or ""),
             "user_name": str(r.get("user_name") or ""),
             "role": str(r.get("role") or ""),
             "action": str(r.get("action") or ""),
             "target_type": str(r.get("target_type") or ""),
             "target_id": str(r.get("target_id") or ""),
             "target_name": str(r.get("target_name") or ""),
             "detail": str(r.get("detail") or ""),
             "result": str(r.get("result") or ""),
             "ip": str(r.get("ip") or "")} for r in rows]


def count_by_company() -> dict[str, dict]:
    """每个企业多少条 + 最后一次写入时的企业名（企业被删后仍可展示）。"""
    import repo_db
    try:
        rows = repo_db.db.rows(
            "SELECT company_id, MAX(company_name) AS nm, COUNT(*) AS n "
            "FROM audit_event GROUP BY company_id")
        return {str(r.get("company_id") or ""):
                {"count": int(r.get("n") or 0), "name": str(r.get("nm") or "")}
                for r in rows}
    except Exception:
        return {}


def purge_before(days: int = 365) -> int:
    """清理超期日志（默认一年）。暂不自动执行，留给运维脚本/以后加定时任务。"""
    import repo_db
    try:
        import datetime
        cut = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_event WHERE ts < %s", (cut,))
                return cur.rowcount or 0
    except Exception:
        return 0
