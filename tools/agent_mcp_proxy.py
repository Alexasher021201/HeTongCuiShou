#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本机 MCP 代理：stdio ⇄ 云端 HTTPS（2026-12-08）

为什么需要它
------------
部署到云端后，MCP server 在服务器上，而 WorkBuddy 只会**启动本机进程**（stdio）。
两者中间必须有一座桥：本机拿 stdio，服务端拿 HTTPS。

    本机 WorkBuddy ──stdio──▶ 本脚本 ──HTTPS──▶ https://你的域名/api/agent/mcp

顺带解决一个隐蔽问题：`node_attach_upload` 平时收的是**本机路径**，
可云端服务端读不到你电脑上的盘。所以这里会把 `file_path` 就地读成 base64、
换成 `file_b64` 再发上去 —— 文件内容仍然不经过模型，只是换了段路。

配置（写进宿主的 mcp.json）：
    {
      "mcpServers": {
        "htcs-contracts": {
          "command": "C:\\\\...\\\\python.exe",
          "args": ["D:\\\\...\\\\tools\\\\agent_mcp_proxy.py"],
          "env": {
            "HTCS_REMOTE_URL": "https://htcs.example.com/api/agent/mcp",
            "HTCS_AGENT_TOKEN": "htcs_ag_xxx"
          }
        }
      }
    }

也可以先用命令行自查：
    python tools/agent_mcp_proxy.py --check

⚠️ stdout 只许出现 JSON-RPC；日志一律 stderr。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

_ROOTS_CACHE: list[str] | None = None


def _log(msg: str) -> None:
    sys.stderr.write(f"[htcs-proxy] {msg}\n")
    sys.stderr.flush()


def _upload_roots() -> list[str]:
    """本机允许读取的目录（与服务端工具的白名单同一套精神：不让模型借道读任意文件）。"""
    global _ROOTS_CACHE
    if _ROOTS_CACHE is not None:
        return _ROOTS_CACHE
    roots, up = [], os.environ.get("USERPROFILE") or ""
    if up:
        roots.append(os.path.join(up, ".workbuddy"))
        roots += [os.path.join(up, d) for d in ("Downloads", "Desktop", "Documents")]
    roots.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "临时")))
    import tempfile
    roots.append(tempfile.gettempdir())
    _ROOTS_CACHE = [os.path.abspath(r).lower() for r in roots if r]
    return _ROOTS_CACHE


def _inline_file(args: dict) -> tuple[dict, str]:
    """把 `file_path` 读成本机 base64，换成 `file_b64`。返回 (新参数, 错误)。"""
    p = str(args.get("file_path") or "").strip().strip('"')
    if not p:
        return args, ""
    fp = Path(os.path.expandvars(p)).expanduser()
    try:
        fp = fp.resolve()
    except Exception:
        return args, f"路径无法解析：{p}"
    if not fp.is_file():
        return args, f"本机找不到这个文件：{fp}"
    if fp.suffix.lower() != ".pdf":
        return args, f"只支持 PDF，这个文件是 {fp.suffix or '（无扩展名）'}"
    sp = str(fp).lower()
    if not any(sp.startswith(r) for r in _upload_roots()):
        return args, ("出于安全考虑，只能从这些目录读文件：" + "; ".join(_upload_roots())
                      + "。请把文件复制到项目 临时\\ 或下载目录再试。")
    raw = fp.read_bytes()
    if not raw[:5].startswith(b"%PDF-"):
        return args, "文件不是有效 PDF（缺少 %PDF- 文件头）"
    out = dict(args)
    out.pop("file_path", None)
    out["file_b64"] = base64.b64encode(raw).decode("ascii")
    out.setdefault("file_name", fp.name)
    _log(f"已把本机文件内联：{fp.name}（{len(raw) / 1024:.0f}KB）")
    return out, ""


def _post(url: str, token: str, payload: dict, timeout: float = 300) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "X-HTCS-Agent-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace") or "{}")


def _err(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def handle_one(msg: dict, *, url: str, token: str) -> dict | None:
    if not isinstance(msg, dict):
        return _err(None, -32600, "Invalid Request")
    method = str(msg.get("method") or "")
    if method.startswith("notifications/"):
        return None                      # 通知不需要回，也不必发到云端
    params = msg.get("params") or {}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if isinstance(args, dict) and args.get("file_path"):
            new_args, perr = _inline_file(args)
            if perr:
                return {"jsonrpc": "2.0", "id": msg.get("id"),
                        "result": {"isError": True,
                                   "content": [{"type": "text", "text": perr}]}}
            msg = dict(msg)
            msg["params"] = dict(params, arguments=new_args, name=name)
    try:
        return _post(url, token, msg)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if e.code == 401:
            return _err(msg.get("id"), -32001,
                        "云端拒绝了这个令牌（401）。检查 HTCS_AGENT_TOKEN 是否已在云上签发/未撤销。")
        return _err(msg.get("id"), -32002, f"云端返回 HTTP {e.code}：{detail}")
    except urllib.error.URLError as e:
        return _err(msg.get("id"), -32003, f"连不上云端（{e.reason}）。检查 HTCS_REMOTE_URL 与网络。")
    except Exception as e:
        return _err(msg.get("id"), -32000, f"代理异常：{type(e).__name__}: {e}")


def main(argv: list[str]) -> int:
    for _s in (sys.stdin, sys.stdout, sys.stderr):
        try:
            _kw = {"encoding": "utf-8"}
            if _s is sys.stdout:
                _kw.update(line_buffering=True, write_through=True)
            _s.reconfigure(**_kw)            # type: ignore[attr-defined]
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="合同催收系统 MCP 代理（stdio → 云端 HTTPS）")
    ap.add_argument("--url", default=os.environ.get("HTCS_REMOTE_URL", ""))
    ap.add_argument("--token", default=os.environ.get("HTCS_AGENT_TOKEN", ""))
    ap.add_argument("--check", action="store_true", help="只探一次云端是否通，不进入循环")
    a = ap.parse_args(argv)

    url = str(a.url or "").strip()
    token = str(a.token or "").strip()
    if not url:
        _log("缺少 HTCS_REMOTE_URL（形如 https://your.domain/api/agent/mcp）")
        return 2
    if not token:
        _log("缺少 HTCS_AGENT_TOKEN（在**云端**用你的账号签发）")
        return 2

    if a.check:
        r = handle_one({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"}}, url=url, token=token)
        if r and "result" in r:
            si = (r["result"] or {}).get("serverInfo") or {}
            _log(f"云端可达：{si.get('name')} v{si.get('version')}")
            r2 = handle_one({"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                            url=url, token=token)
            n = len(((r2 or {}).get("result") or {}).get("tools") or [])
            _log(f"工具 {n} 个")
            return 0 if n else 3
        _log(f"云端不可用：{(r or {}).get('error', {}).get('message')}")
        return 1

    _log(f"代理就绪 → {url}")
    rfile, wfile = sys.stdin.buffer, sys.stdout.buffer
    framing = ""
    while True:
        line = rfile.readline()
        if not line:
            break
        if not line.strip():
            continue
        if line.lstrip().lower().startswith(b"content-length:"):
            try:
                size = int(line.split(b":", 1)[1].strip())
            except Exception:
                continue
            while True:
                h = rfile.readline()
                if not h or not h.strip():
                    break
            body = rfile.read(size)
            framing = "length"
        else:
            body = line
            framing = "line"
        try:
            msg = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            resp = _err(None, -32700, "Parse error")
        else:
            resp = handle_one(msg, url=url, token=token)
        if resp is None:
            continue
        data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        if framing == "length":
            wfile.write(b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
        else:
            wfile.write(data + b"\n")
        wfile.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
