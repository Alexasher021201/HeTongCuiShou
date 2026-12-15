# -*- coding: utf-8 -*-
"""智能体审计（2026-12-07）

和 `api_chat.audit_log`（记 token 用量）、`audit_log`（记业务动作）不重复：
这一份只回答一个问题 —— **"这句话是模型让我做的，还是人点出来的？"**
出事后要能一眼分开两件事的边界，否则回溯时所有写入看起来都同样可疑。

落盘位置 `runtime/agent_audit.jsonl`（运行数据，不放 `备份/`，与 router_audit 同口径）。
只追加、不改写。每条都带 request_id，可以和业务审计（audit_event）按时间对齐。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "runtime" / "agent_audit.jsonl"
_PREVIEW_MAX = 300

# 调用来源（2026-12-15）：界面点的 / A2A（HR 的 agent）/ MCP / agent-chat / agent-tool。
# 用 contextvars 而不是 threading.local —— 流式问答的编排器跑在工作线程里，
# copy_context() 能把来源一起带过去，threading.local 带不过去。
_SRC = contextvars.ContextVar("htcs_audit_source", default="web")
_OP = contextvars.ContextVar("htcs_audit_operator", default="")


def set_source(source: str = "web", operator: str = "") -> None:
    """设当前请求的调用来源与操作人（A2A 的 operator_id 等）。"""
    _SRC.set(str(source or "web"))
    _OP.set(str(operator or ""))


def clear_source() -> None:
    _SRC.set("web")
    _OP.set("")


def args_hash(args: dict) -> str:
    """参数指纹：排序后的稳定序列化再 sha256。用于幂等比对与事后复现。"""
    try:
        raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = str(args)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _preview(args: dict) -> str:
    try:
        s = json.dumps(args or {}, ensure_ascii=False, default=str)
    except Exception:
        s = str(args)
    return s[:_PREVIEW_MAX] + ("…" if len(s) > _PREVIEW_MAX else "")


def write(*, tool: str, risk: str, session: dict, args: dict, result: dict,
          ms: int, request_id: str = "", note: str = "", replayed: bool = False) -> None:
    ok = bool((result or {}).get("ok", True))
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "rid": request_id,
        "tool": tool,
        "risk": risk,
        "user_id": str((session or {}).get("user_id") or ""),
        "user": str((session or {}).get("name") or ""),
        "role": str((session or {}).get("role") or ""),
        "company_id": str((session or {}).get("company_id") or ""),
        "args_hash": args_hash(args),
        "args": _preview(args),
        "ok": ok,
        "error": str((result or {}).get("error") or "")[:300],
        "ms": int(ms),
        "replayed": bool(replayed),
        "note": note,
        # 2026-12-15：谁调的这个工具。界面上点出来的是 "agent-chat"；
        # HR 助手平台走 A2A 的是 "a2a"；MCP 是 "mcp"。operator 是对方系统的员工 id（有则记）。
        "source": _SRC.get(),
        "operator": _OP.get(),
    }
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass          # 审计写不进去，不能反过来把业务请求搞挂
