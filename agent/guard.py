# -*- coding: utf-8 -*-
"""确认票据（2026-12-08）

为什么不可逆操作要两步走
------------------------
`dispatch` 里 L2 的风险闸只认票据，不认"模型说它问过用户了"。流程被拆成两次调用：

    第一次：不带票据 → 工具不执行，返回确认卡（改什么、从什么改成什么）+ 票据
    第二次：带票据   → 校验并**消费**票据，然后执行

票据约束（少一条就能被绕过）：
· **一次性**：取出即删，重放无效；
· **绑工具 + 绑参数哈希**：确认时是 A 参数、执行时换成 B 参数 → 作废；
· **绑账号**：别人拿到的票据不能用；
· **5 分钟过期**：避免"上周的确认"被今天的模型捡起来执行。

⚠️ 已知边界（必须知道）：票据会出现在工具结果里，所以**理论上模型可以自己把它填回来**，
   MCP 协议没有"向人取证"的标准动作。这道闸保证的是"模型必须显式做两次调用、
   两次都留审计"，不是密码学意义上的"人类在场"。
   要更强，只能做成站内待办让真人在 SaaS 点（见 文档/待办与沿革.md 的后续项）。
"""
from __future__ import annotations

import secrets
import time

TICKET_TTL = 300            # 秒
_MAX_KEEP = 200             # 只留最近若干张，防止内存无限长

_TICKETS: dict[str, dict] = {}


def _gc() -> None:
    now = time.time()
    for k in [k for k, v in _TICKETS.items() if v.get("exp", 0) <= now]:
        _TICKETS.pop(k, None)
    if len(_TICKETS) > _MAX_KEEP:
        for k, _v in sorted(_TICKETS.items(), key=lambda kv: kv[1].get("at", 0))[:len(_TICKETS) - _MAX_KEEP]:
            _TICKETS.pop(k, None)


def issue(tool: str, sig: str, session: dict, *, title: str = "") -> dict:
    """签发一张票据。返回给调用方（模型）的只有 token 与有效期。"""
    _gc()
    tok = secrets.token_urlsafe(18)
    _TICKETS[tok] = {"tool": str(tool), "sig": str(sig),
                     "uid": str((session or {}).get("user_id") or ""),
                     "title": str(title or ""),
                     "exp": time.time() + TICKET_TTL, "at": time.time()}
    return {"token": tok, "expires_in": TICKET_TTL}


def consume(token: str, tool: str, sig: str, session: dict) -> tuple[bool, str]:
    """核销票据。**取出即删**，失败也删（失败一次就该重新确认，不给重试机会）。"""
    tok = str(token or "").strip()
    rec = _TICKETS.pop(tok, None)
    if not rec:
        return False, "确认票据无效或已用过（一次确认只能执行一次）"
    if rec.get("exp", 0) <= time.time():
        return False, f"确认票据已过期（{TICKET_TTL // 60} 分钟），请重新生成"
    if rec.get("tool") != str(tool):
        return False, "确认票据是给另一个操作签发的，不能挪用"
    if rec.get("sig") != str(sig):
        return False, "参数与确认时不一致，票据已作废 —— 请重新确认后再执行"
    if rec.get("uid") != str((session or {}).get("user_id") or ""):
        return False, "确认票据不是这个账号签发的"
    return True, ""


def peek(token: str) -> dict | None:
    """只看不消费（调试/审计用）。"""
    return _TICKETS.get(str(token or "").strip())


def clear() -> None:
    """清空（测试用）。"""
    _TICKETS.clear()
