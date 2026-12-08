# -*- coding: utf-8 -*-
"""HTTP 适配器（2026-12-07）

挂在 server.py 上，四条路由：

    GET  /api/agent/tools   工具清单（给宿主/调试面板看，不含任何数据）
    GET  /api/agent/status  通道状态（走原生还是 JSON 信封、为什么降级）
    POST /api/agent/tool    {name, args, confirm_token?, idempotency_key?}
    POST /api/agent/chat    {message, history?, provider?, native?}   ← 编排器

身份沿用 `_auth_boot` 解析出的会话：Cookie（人）或 X-HTCS-Agent-Token（智能体）。
**这里不判权限** —— 判权限的只有 `dispatch.call` 里那道闸，注入的是 server 自己的
`_SCOPE_RULES`。多一道"顺手检查"就是多一个会漂移的判据。
"""
from __future__ import annotations

import auth
from .. import dispatch, identity, orchestrator, registry
from ..channel import available, probe_native
from . import mcp as _mcp


def api_agent_tools() -> dict:
    """GET /api/agent/tools —— 工具清单。按当前身份裁剪：只读身份看不到写工具。"""
    registry.load()
    sess = auth.get_request_user() or {}
    specs = registry.all_specs()
    if identity.is_read_only(sess):
        from ..contract import RISK_ORDER, RISK_READ
        specs = [s for s in specs if s.risk == RISK_READ]
    return {"ok": True,
            "tools": [s.for_llm() for s in specs],
            "count": len(specs),
            "identity": identity.describe(sess),
            "read_only": identity.is_read_only(sess)}


def api_agent_tool(body: dict) -> dict:
    """POST /api/agent/tool —— 唯一执行入口。"""
    registry.load()
    body = body or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name（要调哪个工具）"}
    args = body.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {"ok": False, "error": "args 必须是对象"}
    return dispatch.call(name, args,
                         session=auth.get_request_user() or None,
                         confirm=str(body.get("confirm_token") or ""),
                         idem=str(body.get("idempotency_key") or ""))


def api_agent_status() -> dict:
    """GET /api/agent/status —— 两条通道现在能不能用、会不会走原生工具调用。

    这个接口存在的理由：连接器是"外面那台机器"的状态，用户在设置页看到的
    只是一个开关；真正决定智能体能不能干活的是"它认不认 tools"。
    把它显式暴露出来，排查"为什么智能体只会聊天不会查数据"时不用猜。
    """
    out = {"ok": True, "channels": {}}
    for p in ("workbuddy", "deepseek"):
        ok, why = available(p)
        out["channels"][p] = {"available": ok, "reason": why,
                              "native_tools": probe_native(p) if ok else False}
    out["identity"] = identity.describe(auth.get_request_user() or {})
    out["tools"] = len(registry.names())
    return out


def api_agent_chat(body: dict) -> dict:
    """POST /api/agent/chat —— 编排器入口（plan→execute→观测→replan）。

    身份不从这里传：一律取 `_auth_boot` 解析出的会话。外部系统用令牌头调用时，
    与"这个人自己在界面上操作"完全等价。
    """
    registry.load()
    body = body or {}
    msg = str(body.get("message") or "").strip()
    if not msg:
        return {"ok": False, "error": "缺少 message"}
    hist = body.get("history")
    if hist is not None and not isinstance(hist, list):
        return {"ok": False, "error": "history 必须是数组"}
    prov = str(body.get("provider") or "workbuddy")
    if prov not in ("workbuddy", "deepseek"):
        return {"ok": False, "error": f"不支持的通道：{prov}"}
    native = body.get("native")
    return orchestrator.run(msg,
                            session=auth.get_request_user() or None,
                            provider=prov,
                            history=hist,
                            max_steps=max(1, min(int(body.get("max_steps") or 8), 20)),
                            native=(None if native is None else bool(native)))


def api_agent_mcp(body: dict) -> dict:
    """POST /api/agent/mcp —— MCP over HTTP（stateless）。

    收一段 JSON-RPC、回一段 JSON-RPC，与 stdio 走**同一个** `handle()`。
    身份来自 `_auth_boot`（Cookie 或 X-HTCS-Agent-Token），所以远程客户端
    只要带令牌，能力与 stdio 完全一致。
    """
    resp = _mcp.handle(body, session=auth.get_request_user() or None)
    if resp is None:
        # 通知不需要回；HTTP 语义下仍需给个 2xx，这里回空结果让调用方不报错
        return {"jsonrpc": "2.0", "id": None, "result": {}}
    return resp
