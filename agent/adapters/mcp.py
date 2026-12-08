# -*- coding: utf-8 -*-
"""MCP 适配器（2026-12-08）

为什么自己做协议而不是装 `mcp` 包
--------------------------------
本系统零第三方依赖是硬约束（Dockerfile 只装标准库）。MCP 走 JSON-RPC 2.0，
方法集很小（initialize / tools/list / tools/call / ping），自己实现比引入依赖链更可控：
少一个要审计的东西，也少一个在离线部署里装不上的可能。

两条传输，共用同一个 `handle()`：
    stdio            行分隔 JSON，一行一条消息（`tools/agent_mcp.py` 用它）
    HTTP（stateless） POST 一段 JSON-RPC，回一段 JSON-RPC（挂在 server.py 的 /api/agent/mcp）

**协议流程**：`initialize` → 客户端发 `notifications/initialized`（不回）→ `tools/list` →
`tools/call`。没有 `initialized` 也不影响（我们不做会话状态）。

**接入宿主（Windows，写进 `%USERPROFILE%\\.workbuddy\\mcp.json`）**：
    {
      "mcpServers": {
        "htcs-contracts": {
          "command": "C:\\\\...\\\\python.exe",
          "args": ["D:\\\\...\\\\tools\\\\agent_mcp.py"],
          "env": { "HTCS_AGENT_TOKEN": "htcs_ag_xxx" }
        }
      }
    }
写好后要在宿主的连接器管理里点「信任」才会加载。

身份
----
MCP 协议本身不带身份，所以：
· stdio  —— 令牌从环境变量 `HTCS_AGENT_TOKEN` 读（**每人配自己那条**）；
· HTTP   —— 令牌走请求头 `X-HTCS-Agent-Token`，与 `/api/agent/tool` 同一道门。
没有令牌就一条工具都不给（tools/list 返回空 + 说明），**不做匿名兜底**。

安全
----
tools/list 按身份裁剪（只读身份看不到写工具）；tools/call 一律经 `dispatch.call`，
于是作用域、参数校验、幂等、审计全都在，MCP 这条路不会成为绕过闸门的后门。
"""
from __future__ import annotations

import json

import auth
from .. import dispatch, identity, registry
from ..contract import RISK_CN

PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "htcs-contracts"
SERVER_VERSION = "1.0.0"


def _err(rid, code: int, message: str, data=None) -> dict:
    e = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": e}


def _ok(rid, result) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _specs(session: dict) -> list[dict]:
    registry.load()
    specs = registry.all_specs()
    if identity.is_read_only(session):
        from ..contract import RISK_READ
        specs = [s for s in specs if s.risk == RISK_READ]
    return specs


def _tool_list(session: dict) -> list[dict]:
    out = []
    for s in _specs(session):
        # MCP 的字段名是 inputSchema（驼峰），和 OpenAI 的 parameters 不同，别混
        out.append({"name": s.name,
                    "title": s.title,
                    "description": f"[{RISK_CN.get(s.risk, s.risk)}] {s.desc}",
                    "inputSchema": s.schema})
    return out


def handle(req: dict, *, session: dict | None = None) -> dict | None:
    """处理一条 JSON-RPC 消息。返回 None 表示"这条不需要回"（通知）。"""
    if not isinstance(req, dict):
        return _err(None, -32600, "Invalid Request")
    rid = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") or {}
    sess = session if session is not None else auth.get_request_user()

    # 通知（没有 id）一律不回
    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_ver = str((params or {}).get("protocolVersion") or PROTOCOL_VERSION)
        return _ok(rid, {"protocolVersion": client_ver or PROTOCOL_VERSION,
                         "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                         "instructions": "合同催收系统的查询工具。金额单位是元，基数是实际合同额；"
                                         "汇总请用 overview，两池编号会重号，先问清是哪个池。"})

    if method == "ping":
        return _ok(rid, {})

    if method == "tools/list":
        # 没有身份就**一条都不给**（fail closed）。给清单本身不算泄数据，
        # 但它等于告诉来路不明的人"这套系统能干什么"，没有好处。
        if not sess:
            return _ok(rid, {"tools": [],
                             "_note": ("未提供智能体令牌。stdio 请设环境变量 HTCS_AGENT_TOKEN；"
                                       "HTTP 请带 X-HTCS-Agent-Token。")})
        return _ok(rid, {"tools": _tool_list(sess)})

    if method == "tools/call":
        name = str((params or {}).get("name") or "")
        args = (params or {}).get("arguments") or {}
        if not isinstance(args, dict):
            return _err(rid, -32602, "arguments 必须是对象", {"tool": name})
        if not sess:
            return _ok(rid, {"isError": True,
                             "content": [{"type": "text",
                                          "text": "未提供智能体令牌，无法执行。"
                                                  "stdio 设 HTCS_AGENT_TOKEN；HTTP 带 X-HTCS-Agent-Token。"}]})
        r = dispatch.call(name, args, session=sess,
                          confirm=str((params or {}).get("_meta", {}).get("confirm_token") or ""))
        ok = bool((r or {}).get("ok", True))
        payload = json.dumps(r, ensure_ascii=False, default=str)
        out = {"content": [{"type": "text", "text": payload}], "isError": not ok}
        # 需要人做决定时，把结构化信息也带上（宿主可以直接弹选择/确认）
        if isinstance(r, dict) and (r.get("need_pick") or r.get("needs_confirmation")):
            out["structuredContent"] = {k: r.get(k) for k in
                                        ("need_pick", "needs_confirmation", "candidates", "error")
                                        if k in r}
        return _ok(rid, out)

    # 客户端发来的响应（我们不主动发请求）→ 忽略
    if "result" in req or "error" in req:
        return None

    return _err(rid, -32601, f"未实现的方法：{method}")


def serve_stdio(read_line, write_line, *, session: dict | None = None) -> int:
    """行分隔 JSON 的 stdio 循环（保留给测试与老调用方）。

    真跑请用 `serve_stdio_bin` —— 它能在两种帧格式之间自动适配。
    """
    n = 0
    while True:
        line = read_line()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            write_line(json.dumps(_err(None, -32700, "Parse error")) + "\n")
            continue
        resp = handle(req, session=session)
        if resp is not None:
            write_line(json.dumps(resp, ensure_ascii=False) + "\n")
            # ⚠️ **必须立刻 flush**。管道是块缓冲（约 8KB），宿主又不会关 stdin，
            # 不 flush 的话响应一直躺在缓冲区里 —— 表象就是宿主报
            # "MCP initialize timed out"，而我们的日志明明写着"就绪"。
            # 2026-12-08 实测踩过：进程 0.3s 就写完了，客户端 10s 一个字节没收到。
            try:
                import sys as _sys
                _sys.stdout.flush()
            except Exception:
                pass
            n += 1
        if n and getattr(handle, "_max", None) and n >= int(handle._max):
            break
    return n


# ---------------------------------------------------------------- 字节级循环
# MCP 的 stdio 规范是「行分隔 JSON」，但现实里不少宿主沿用 LSP 那套
# `Content-Length: N\r\n\r\n{...}` 分帧。两种都能遇到，所以**看第一条消息用哪种，
# 就用哪种回**。只认一种的表现是：宿主发了 initialize，我们解析不出来、
# 回的东西它也不认，最后统一报成 "initialize timed out"（2026-12-08 实测）。
_LOG_MAX = 200_000


def _dbg(msg: str) -> None:
    """把启动/收包实况写进 runtime/mcp_stdio.log（只记特征，不记令牌明文）。"""
    import time as _t
    from pathlib import Path
    try:
        p = Path(__file__).resolve().parent.parent.parent / "runtime" / "mcp_stdio.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > _LOG_MAX:
            p.write_text("", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{_t.strftime('%Y-%m-%d %H:%M:%S')}\tpid={__import__('os').getpid()}\t{msg}\n")
    except Exception:
        pass


def serve_stdio_bin(rfile, wfile, *, session: dict | None = None) -> int:
    """字节级 stdio 循环：自动识别行分隔 / Content-Length 分帧，逐条 flush。"""
    n = 0
    framing = ""          # 首次收到消息后固定为 line / length
    _dbg(f"start framing=? session={'yes' if session else 'no'}")
    while True:
        line = rfile.readline()
        if not line:
            _dbg(f"eof（共处理 {n} 条）")
            break
        if not line.strip():
            continue
        low = line.lstrip().lower()
        body = b""
        if low.startswith(b"content-length:"):
            try:
                size = int(line.split(b":", 1)[1].strip())
            except Exception:
                _dbg(f"坏的长度头：{line[:60]!r}")
                continue
            # 吃掉后面的头行，直到空行
            while True:
                h = rfile.readline()
                if not h or not h.strip():
                    break
            body = rfile.read(size)
            if framing != "length":
                framing = "length"
                _dbg("帧格式=Content-Length（宿主用 LSP 风格）")
        else:
            body = line
            if framing != "line":
                framing = "line"
                _dbg(f"帧格式=行分隔 JSON | 首行={line[:100]!r}")
        try:
            req = json.loads(body.decode("utf-8", errors="replace"))
        except Exception as e:
            _dbg(f"解析失败：{type(e).__name__} | {body[:120]!r}")
            resp = _err(None, -32700, "Parse error")
        else:
            _dbg(f"← id={req.get('id')} method={req.get('method')}")
            resp = handle(req, session=session)
        if resp is None:
            continue
        data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        if framing == "length":
            wfile.write(b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
        else:
            wfile.write(data + b"\n")
        wfile.flush()
        _dbg(f"→ {len(data)} 字节")
        n += 1
    return n
