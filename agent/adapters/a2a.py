# -*- coding: utf-8 -*-
"""A2A 门面（2026-12-15）：Agent-to-Agent，让别的 agent（如 HR 助手平台）把**整件事**交给我。

为什么是 A2A 不是 MCP
--------------------
MCP 给的是"工具清单"，对方 agent 得自己选工具、拼参数、懂我的口径；
A2A 给的是"一个任务"：对方说"把 CY-JL-2019-001 的甲方改成 XX"，我方 agent 自己规划、查、改、回读核对。
协议层只做三件事：Agent Card（能力发现）、JSON-RPC（message/send、tasks/get、tasks/cancel）、任务状态。

身份与权限（用户口径 2026-12-15）
--------------------------------
· **按权限等级发令牌**：HR 的 A 级 → 绑我方超管账号的令牌；B 级 → 绑片区经理账号的令牌。
  身份仍由 `auth._session_of` 从令牌现读（权限改了下次调用立刻生效），
  **绝不接受请求里自报的角色**（那等于 HR 自己给自己升权）。
· `metadata.operator_id` = HR 那边的具体员工，落 `a2a_task.operator_id`，审计能追到人。

写操作的确认（用户口径：白名单自动 + 敏感人工）
----------------------------------------------
· `contract_edit` 只改了**非金额、不动口径**的白名单字段（进度、项目类型、业主类型、名称、甲方、金额性质）
  → 直接代确认执行（等同人点了确认，任务记录里标 auto）；
· 其余一律 `input-required`：把改动内容（pending）返回给 HR 界面，由**人**点确认后，
  HR 再用同一 task/context 发一句"确认"，我们凭票据执行；
· 删除合同 / 节点批量 / 删凭证 永远不自动，必须人点。
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime

import repo_db

A2A_VERSION = "1.0"
SERVER_NAME = "htcs-contracts"

# 可自动执行（免人工点确认）的 contract_edit 字段：非金额、不触发口径重算
AUTO_EDIT_FIELDS = frozenset({
    "progress",      # 项目进度
    "proj_type",     # 项目类型
    "cp_type",       # 业主类型
    "name",          # 项目名称
    "counterparty",  # 甲方（业主）
    "amount_type",   # 金额性质
})

_ENSURED = False


# ------------------------------------------------------------------ 存储
def _ensure_table() -> None:
    """从 `sql/01_schema.sql` 取 `a2a_task` 的建表语句（表结构单源，不在这另写 DDL）。"""
    global _ENSURED
    if _ENSURED:
        return
    from api_base import ROOT
    s = (ROOT / "sql" / "01_schema.sql").read_text(encoding="utf-8")
    i = s.find("CREATE TABLE IF NOT EXISTS a2a_task")
    if i < 0:
        raise RuntimeError("sql/01_schema.sql 里找不到 a2a_task 建表语句")
    j = s.find(";", i)
    repo_db.db.run(s[i:j + 1])
    _ENSURED = True


def _new_task_id() -> str:
    return "t-" + secrets.token_hex(8)


def _save(task: dict) -> None:
    _ensure_table()
    repo_db.db.run(
        "INSERT INTO a2a_task (id, context_id, caller, operator_id, state, message, "
        "result_text, result_json, confirm_token, pending_json) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE state=%s, result_text=%s, result_json=%s, "
        "confirm_token=%s, pending_json=%s",
        (task["id"], task.get("context_id"), task.get("caller"), task.get("operator_id"),
         task["state"], task.get("message"), task.get("result_text"),
         json.dumps(task.get("result_json") or {}, ensure_ascii=False),
         task.get("confirm_token"), json.dumps(task.get("pending") or {}, ensure_ascii=False),
         task["state"], task.get("result_text"),
         json.dumps(task.get("result_json") or {}, ensure_ascii=False),
         task.get("confirm_token"), json.dumps(task.get("pending") or {}, ensure_ascii=False)))


def _load(task_id: str) -> dict | None:
    _ensure_table()
    rows = repo_db.db.rows("SELECT * FROM a2a_task WHERE id=%s", (task_id,))
    return rows[0] if rows else None


# ------------------------------------------------------------------ Agent Card
def agent_card(base_url: str = "") -> dict:
    """能力发现：HR 平台的 agent 先读这张卡，知道能委托什么、怎么鉴权。"""
    url = (base_url.rstrip("/") + "/api/a2a") if base_url else "https://<域名>/api/a2a"
    return {
        "name": SERVER_NAME,
        "description": ("合同催收管理系统智能体：查合同、看单份详情、片区统计、导出清单、"
                        "修改台账（非金额字段可直接改，金额/删除需人工确认）。"),
        "url": url,
        "version": "1.0.0",
        "protocolVersion": A2A_VERSION,
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "capabilities": {"streaming": True, "pushNotifications": False,
                         "stateTransitionHistory": True},
        "securitySchemes": {
            "agentToken": {"type": "apiKey", "in": "header",
                           "name": "X-HTCS-Agent-Token"},
        },
        "skills": [
            {"id": "contract_query", "name": "查合同",
             "description": ("查询台账、片区统计、单份合同详情、逾期/告警、催收动作、导出 xlsx。"
                             "只读，任何等级令牌都可用。"),
             "tags": ["query", "contract", "ledger"]},
            {"id": "contract_update", "name": "改合同",
             "description": ("修改台账字段。非金额字段（进度/项目类型/业主类型/项目名称/甲方/金额性质）"
                             "直接执行；金额、已回款、节点、删除必须人工确认（返回 input-required）。"),
             "tags": ["update", "contract"]},
        ],
    }


# ------------------------------------------------------------------ JSON-RPC
def _err(rid, code: int, msg: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def _ok(rid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _text_of(message: dict) -> str:
    if not isinstance(message, dict):
        return ""
    parts = message.get("parts") or []
    if not isinstance(parts, list):
        return ""
    return " ".join(str(p.get("text") or "") for p in parts
                    if isinstance(p, dict) and p.get("type") in (None, "text")).strip()


def _task_out(t: dict) -> dict:
    """DB 行 → A2A Task 形状。"""
    state = str(t.get("state") or "failed")
    try:
        rj = json.loads(t.get("result_json") or "{}")
    except Exception:
        rj = {}
    try:
        pj = json.loads(t.get("pending_json") or "{}")
    except Exception:
        pj = {}
    out = {"id": t["id"], "contextId": t.get("context_id") or "",
           "status": {"state": state}}
    arts = []
    if t.get("result_text"):
        arts.append({"artifactId": t["id"] + "-text", "parts": [
            {"type": "text", "text": t["result_text"]}]})
    if rj.get("rows"):
        arts.append({"artifactId": t["id"] + "-data", "parts": [
            {"type": "data", "data": {"rows": rj["rows"], "total": rj.get("total")}}]})
    if rj.get("file"):
        arts.append({"artifactId": t["id"] + "-file", "parts": [
            {"type": "text", "text": "下载：" + str(rj["file"])}]})
    if arts:
        out["artifacts"] = arts
    if state == "input-required" and pj:
        out["metadata"] = {"pending": pj, "need": "human_confirm"}
        out["status"]["message"] = {"role": "agent", "parts": [{
            "type": "text",
            "text": str(pj.get("summary") or "这次改动需要人工确认后才会执行。")}]}
    return out


def _is_affirmative(text: str) -> bool:
    t = str(text or "").strip().lower()
    return t in ("确认", "确认执行", "同意", "可以", "是", "yes", "ok", "confirm",
                 "确认删除", "执行") or t.startswith("确认")


def _auto_ok(tool: str, pending: dict) -> bool:
    """白名单：只有 contract_edit 且改动字段全在非金额白名单里才自动执行。"""
    if tool != "contract_edit":
        return False
    changes = ((pending or {}).get("args") or {}).get("changes") or {}
    if not isinstance(changes, dict) or not changes:
        return False
    return all(str(k) in AUTO_EDIT_FIELDS for k in changes)


def _summarize_pending(pending: dict) -> str:
    """把待确认的改动写成人话，给 HR 界面直接展示。"""
    tool = str((pending or {}).get("tool") or "")
    args = (pending or {}).get("args") or {}
    if tool == "contract_edit":
        ch = args.get("changes") or {}
        pairs = "；".join(f"{k} → {v}" for k, v in ch.items())
        return f"改合同 {args.get('contract_id') or args.get('ref') or ''}：{pairs}。需要人工确认。"
    if tool == "contract_delete":
        return f"删除合同 {args.get('contract_id') or args.get('ref') or ''}（连同节点与收款）。不可恢复，需要人工确认。"
    if tool == "nodes_set":
        return f"登记/修改节点（合同 {args.get('contract_id') or ''}，{len(args.get('nodes') or [])} 个）。需要人工确认。"
    return f"操作「{pending.get('title') or tool}」需要人工确认。"


def _run_core(text: str, sess: dict, emit=None) -> dict:
    """跑一次智能体（不流式），收事件。返回 {ok,text,needs_confirmation,...}。"""
    from .. import orchestrator
    rows: list = []
    total = None
    files: list = []

    def on_event(e: dict) -> None:
        nonlocal total
        if emit:
            try:
                emit(e)
            except Exception:
                pass
        t = e.get("type")
        if t == "rows":
            rows.extend(e.get("rows") or [])
            total = e.get("total")
        elif t == "result" and e.get("rows"):
            rows.extend(e.get("rows") or [])
        elif t == "file":
            files.append({"url": e.get("url"), "filename": e.get("filename")})

    r = orchestrator.run(text, session=sess, provider="deepseek", history=[], on_event=on_event)
    r["_rows"] = rows
    r["_total"] = total
    r["_files"] = files
    return r


def _finish_from_run(task: dict, r: dict, sess: dict) -> dict:
    """把 orchestrator.run 的结果转成 task 状态。"""
    if r.get("needs_confirmation"):
        pending = r.get("pending") or {}
        tool = str(r.get("tool") or pending.get("tool") or "")
        if _auto_ok(tool, pending):
            # 白名单自动确认：这是"按策略代点了确认"，task 里标 auto 留痕
            from .. import dispatch
            res = dispatch.confirm_and_run(r.get("confirm_token") or "", session=sess)
            task["state"] = "completed" if res.get("ok") else "failed"
            task["result_text"] = ("已执行并回读核对：" + str(res.get("note") or "完成"))
            task["result_json"] = {}
            return task
        pending = dict(pending)
        pending["summary"] = _summarize_pending(pending)
        task["state"] = "input-required"
        task["confirm_token"] = r.get("confirm_token") or ""
        task["pending"] = pending
        task["result_text"] = ""
        return task
    if r.get("needs_choice"):
        task["state"] = "input-required"
        task["result_text"] = str(r.get("text") or "有多份匹配，请说明是哪一份。")
        task["result_json"] = {"candidates": r.get("candidates") or []}
        return task
    if not r.get("ok"):
        task["state"] = "failed"
        task["result_text"] = str(r.get("error") or r.get("text") or "任务没完成")
        return task
    task["state"] = "completed"
    task["result_text"] = str(r.get("text") or "")
    rj = {}
    if r.get("_rows"):
        rj["rows"] = r["_rows"]
        rj["total"] = r.get("_total")
    if r.get("_files"):
        rj["file"] = r["_files"][0].get("url") or ""
    task["result_json"] = rj
    return task


# ------------------------------------------------------------------ SSE 流式
# A2A 的 message/stream：SSE 里每条 data 是一个 JSON-RPC 响应，result 为事件：
#   {"type":"status","taskId","contextId","status":{"state":...},"final":bool}
#   {"type":"artifact","taskId","contextId","artifact":{...}}
# 中间每 15 秒发一行 SSE 注释 `: ping` 顶住代理空闲超时。
STREAM_DEADLINE = 240
_TICK = 15


def _sse(obj: dict) -> bytes:
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


def _ev(rid, result: dict) -> bytes:
    return _sse({"jsonrpc": "2.0", "id": rid, "result": result})


def _ev_status(rid, task, state: str, text: str = "", final: bool = False, extra: dict | None = None) -> bytes:
    st: dict = {"state": state}
    if text:
        st["message"] = {"role": "agent", "parts": [{"type": "text", "text": text}]}
    ev: dict = {"type": "status", "taskId": task["id"], "contextId": task.get("context_id") or "",
                "status": st, "final": bool(final)}
    if extra:
        ev["metadata"] = extra
    return _ev(rid, ev)


def _ev_artifact(rid, task, artifact: dict) -> bytes:
    return _ev(rid, {"type": "artifact", "taskId": task["id"],
                     "contextId": task.get("context_id") or "", "artifact": artifact,
                     "append": False, "lastChunk": True})


def _artifact_of(task: dict) -> dict | None:
    if not task.get("result_text"):
        return None
    return {"artifactId": task["id"] + "-text",
            "parts": [{"type": "text", "text": task["result_text"]}]}


def _a2a_stream(rid, task: dict, text: str, sess: dict):
    """跑 orchestrator（工作线程），把事件翻成 A2A SSE。"""
    import contextvars
    import queue
    import threading
    import time

    from .. import audit

    q: queue.Queue = queue.Queue()

    def work():
        try:
            r = _run_core(text, sess, emit=q.put)
        except Exception as e:
            r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        q.put({"_final_run": r})
        q.put(None)

    _ctx = contextvars.copy_context()
    threading.Thread(target=_ctx.run, args=(work,), daemon=True, name="a2a-stream").start()
    yield _ev_status(rid, task, "working", "正在处理你的请求…")

    t0 = time.time()
    while True:
        try:
            ev = q.get(timeout=_TICK)
        except queue.Empty:
            if time.time() - t0 > STREAM_DEADLINE:
                task["state"] = "failed"
                task["result_text"] = f"模型 {STREAM_DEADLINE} 秒没有返回，任务已终止"
                _save(task)
                yield _ev_status(rid, task, "failed", task["result_text"], final=True)
                break
            yield b": ping\n\n"
            continue
        if ev is None:
            break
        if "_final_run" in ev:
            r = ev["_final_run"]
            _finish_from_run(task, r, sess)
            _save(task)
            art = _artifact_of(task)
            if art:
                yield _ev_artifact(rid, task, art)
            if task.get("state") == "input-required" and task.get("pending"):
                yield _ev_status(rid, task, "input-required",
                                 str(task["pending"].get("summary") or ""), final=True,
                                 extra={"pending": task["pending"]})
            else:
                yield _ev_status(rid, task, str(task.get("state") or "completed"), "", final=True)
            break
        if ev.get("type") == "call":
            yield _ev_status(rid, task, "working", "调用「" + str(ev.get("tool") or "") + "」…")
    audit.clear_source()


def api_a2a(body: dict) -> dict:
    """A2A 入口（外壳：设审计 source/operator，再走 _api_a2a）。"""
    from .. import audit as _audit
    params = (body or {}).get("params") or {}
    meta = params.get("metadata") or (params.get("message") or {}).get("metadata") or {}
    _audit.set_source("a2a", str(meta.get("operator_id") or ""))
    try:
        return _api_a2a(body)
    finally:
        _audit.clear_source()


def _api_a2a(body: dict) -> dict:
    """POST /api/a2a —— JSON-RPC 2.0。身份取 auth.get_request_user()（由令牌解析）。"""
    import auth
    from .. import dispatch
    req = body if isinstance(body, dict) else {}
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") or {}
    sess = auth.get_request_user() or None
    if not sess:
        return _err(rid, -32001, "未提供智能体令牌（X-HTCS-Agent-Token）")

    if method == "tasks/get":
        tid = str(params.get("id") or "")
        t = _load(tid)
        if not t:
            return _err(rid, -32004, f"任务不存在：{tid}")
        return _ok(rid, {"task": _task_out(t)})

    if method == "tasks/cancel":
        tid = str(params.get("id") or "")
        t = _load(tid)
        if not t:
            return _err(rid, -32004, f"任务不存在：{tid}")
        if t.get("state") in ("completed", "failed", "canceled"):
            return _ok(rid, {"task": _task_out(t)})
        t["state"] = "canceled"
        _save({**t, "result_json": None, "pending_json": None})
        return _ok(rid, {"task": _task_out(_load(tid) or t)})

    if method not in ("message/send", "message/stream"):
        return _err(rid, -32601, f"不支持的方法：{method}")

    msg = params.get("message") or {}
    text = _text_of(msg)
    if not text:
        return _err(rid, -32602, "message.parts 里没有文本")
    meta = params.get("metadata") or msg.get("metadata") or {}
    operator_id = str(meta.get("operator_id") or "")
    context_id = str(msg.get("contextId") or "")
    task_id = str(msg.get("taskId") or "")

    # 续跑：带 taskId（或 contextId 命中 input-required 任务）且说了确认 → 凭票据执行
    pending_task = None
    if task_id:
        pending_task = _load(task_id)
    elif context_id:
        _ensure_table()
        rr = repo_db.db.rows(
            "SELECT * FROM a2a_task WHERE context_id=%s AND state='input-required' "
            "ORDER BY created_at DESC LIMIT 1", (context_id,))
        pending_task = rr[0] if rr else None

    if pending_task and pending_task.get("state") == "input-required" and _is_affirmative(text):
        tok = str(pending_task.get("confirm_token") or "")
        res = dispatch.confirm_and_run(tok, session=sess) if tok else {"ok": False, "error": "没有待确认的票据"}
        task = {"id": pending_task["id"], "context_id": pending_task.get("context_id") or context_id,
                "caller": pending_task.get("caller"), "operator_id": pending_task.get("operator_id") or operator_id,
                "message": pending_task.get("message"),
                "state": "completed" if res.get("ok") else "failed",
                "result_text": ("已执行并回读核对：" + str(res.get("note") or "完成")) if res.get("ok")
                               else ("执行失败：" + str(res.get("error") or "未知原因")),
                "result_json": {}, "confirm_token": None, "pending": {}}
        _save(task)
        if method == "message/stream":
            def _one_shot(task=task):
                art = _artifact_of(task)
                if art:
                    yield _ev_artifact(rid, task, art)
                yield _ev_status(rid, task, str(task.get("state") or "completed"), "", final=True)
            return {"__stream__": _one_shot(), "ctype": "text/event-stream; charset=utf-8"}
        return _ok(rid, {"task": _task_out(_load(task["id"]) or task)})

    # 新任务
    task = {"id": _new_task_id(), "context_id": context_id or ("ctx-" + secrets.token_hex(6)),
            "caller": str(meta.get("caller") or sess.get("account") or ""),
            "operator_id": operator_id, "state": "failed", "message": text,
            "result_text": "", "result_json": None, "confirm_token": None, "pending": {}}
    if method == "message/stream":
        # SSE：工作线程跑，事件按 A2A status/artifact 推
        return {"__stream__": _a2a_stream(rid, task, text, sess),
                "ctype": "text/event-stream; charset=utf-8"}
    r = _run_core(text, sess)
    _finish_from_run(task, r, sess)
    _save(task)
    return _ok(rid, {"task": _task_out(_load(task["id"]) or task)})
