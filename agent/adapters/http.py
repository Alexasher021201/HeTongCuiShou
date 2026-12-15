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

import time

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
    from .. import audit
    audit.set_source("agent-tool")
    try:
        return dispatch.call(name, args,
                             session=auth.get_request_user() or None,
                             confirm=str(body.get("confirm_token") or ""),
                             idem=str(body.get("idempotency_key") or ""))
    finally:
        audit.clear_source()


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
    # 默认走 DeepSeek：智能体**依赖原生工具调用**，而 WorkBuddy 连接器通道
    # 不一定支持 function calling（2026-12-09 实测：用连接器时模型一次工具都没调，
    # 却回「文件已生成，点上面的卡片下载」——纯编造）。要连接器就显式传 provider。
    prov = str(body.get("provider") or "deepseek")
    if prov not in ("workbuddy", "deepseek"):
        return {"ok": False, "error": f"不支持的通道：{prov}"}
    native = body.get("native")
    common = dict(session=auth.get_request_user() or None, provider=prov,
                  history=hist, native=(None if native is None else bool(native)),
                  max_steps=max(1, min(int(body.get("max_steps") or 8), 20)))
    # stream=1 → 边跑边推送（NDJSON，一行一条）。界面必须用它：
    # 一次问答要 3–8 步、十几秒，阻塞式只有白屏。
    if bool(body.get("stream")):
        return {"__stream__": _chat_stream(msg, **common),
                "ctype": "application/x-ndjson; charset=utf-8"}
    from .. import audit
    audit.set_source("agent-chat")
    try:
        return orchestrator.run(msg, **common)
    finally:
        audit.clear_source()


# 心跳间隔 / 单次问答的总时限（秒）。模型正常 3~10 秒；15 秒一次心跳足够顶住
# nginx 默认 60s 的 proxy_read_timeout；240 秒还没结果就认输，别让用户干等。
_STREAM_TICK = 15
_STREAM_DEADLINE = 240


def _chat_stream(msg: str, **kw):
    """把编排器的进度事件转成流。模型跑在**工作线程**里，HTTP 线程只管往外写。

    为什么用线程 + 队列：编排器是同步阻塞的（一次模型调用可能几十秒），
    不放到别的线程里就没法边算边推。
    注意 `auth._ctx` 是 threading.local —— 身份由 `session=...` 显式传入，
    dispatch 执行前会自己 set，所以换线程不会串身份。
    """
    import contextvars
    import queue
    import threading

    from .. import audit
    # 来源＝界面/AI 面板；工作线程用 copy_context 继承（threading.local 带不过去）
    audit.set_source("agent-chat")
    q: queue.Queue = queue.Queue()

    def work():
        try:
            r = orchestrator.run(msg, on_event=lambda e: q.put(e), **kw)
        except Exception as e:
            r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        q.put({"type": "final", "data": r})
        q.put(None)

    _ctx = contextvars.copy_context()
    threading.Thread(target=_ctx.run, args=(work,), daemon=True, name="agent-chat").start()
    yield {"type": "start"}
    # 2026-12-10 线上「卡住」：原来这里 q.get() **无限等**，而模型一卡就谁都不说话 ——
    # 客户端拿到一条不动的流，隔着 nginx 还会被空闲超时静默掐断，界面永远停在"正在理解"。
    # 现在每 15 秒发一个心跳（也顺带顶住代理的 idle timeout），超过总时限就明确报错。
    start = time.time()
    while True:
        try:
            evt = q.get(timeout=_STREAM_TICK)
        except queue.Empty:
            el = time.time() - start
            if el > _STREAM_DEADLINE:
                yield {"type": "final",
                       "data": {"ok": False,
                                "error": f"模型 {int(_STREAM_DEADLINE)} 秒没有返回（可能网络或网关卡住），"
                                         "这次没跑完。点重试再发一次。"}}
                break
            yield {"type": "ping", "t": int(el)}
            continue
        if evt is None:
            break
        yield evt
    audit.clear_source()


def api_agent_confirm(body: dict) -> dict:
    """POST /api/agent/confirm —— 页面上的「确认执行」按钮走这里。

    凭票据取出**当时存下的工具与参数**直接执行，参数不回传、不经过模型。
    这样"确认"真的由人点出来，token 也不会出现在模型上下文里。
    """
    tok = str((body or {}).get("confirm_token") or "").strip()
    if not tok:
        return {"ok": False, "error": "缺少 confirm_token"}
    return dispatch.confirm_and_run(tok, session=auth.get_request_user() or None)


def api_agent_mcp(body: dict) -> dict:
    """POST /api/agent/mcp —— MCP over HTTP（stateless）。

    收一段 JSON-RPC、回一段 JSON-RPC，与 stdio 走**同一个** `handle()`。
    身份来自 `_auth_boot`（Cookie 或 X-HTCS-Agent-Token），所以远程客户端
    只要带令牌，能力与 stdio 完全一致。
    """
    from .. import audit
    audit.set_source("mcp")
    try:
        resp = _mcp.handle(body, session=auth.get_request_user() or None)
    finally:
        audit.clear_source()
    if resp is None:
        # 通知（notifications/initialized 等）：MCP 规范要求 202 Accepted + 空正文，
        # **不能**回 JSON-RPC 对象（以前回 {"id": null, "result": {}}，严格客户端会报错）。
        return {"__accepted__": True}
    return resp


# ---- A2A 门面（2026-12-15）：实现放 a2a.py，这里只是让 server 的 import 一处收口 ----
from .a2a import agent_card as _a2a_card, api_a2a  # noqa: E402


def api_a2a_card(base_url: str = "") -> dict:
    return _a2a_card(base_url)
