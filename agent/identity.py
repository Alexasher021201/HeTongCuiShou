# -*- coding: utf-8 -*-
"""身份与作用域闸（2026-12-07）

这里的判据**不是我写的** —— `_scope_rules` 由 server.py 在启动时注入
（就是它自己的 `_SCOPE_RULES`）。复制一份角色的判断逻辑，就等于给自己留了
一条"以后改权限忘了改这里"的越权路径，这个项目已经吃过一次
（`/api/audit` 让 leader 读到 token 统计）。

身份来源只有一个：`core/auth.py`。Cookie 会话与智能体令牌在那里汇合，
这里只负责"这个人能不能干这件事"。
"""
from __future__ import annotations

import auth

_SCOPE_RULES: dict = {}


def install(scope_rules: dict) -> None:
    """由 server.py 注入唯一的角色规则表（`_SCOPE_RULES`）。"""
    global _SCOPE_RULES
    _SCOPE_RULES = dict(scope_rules or {})


def from_token(raw: str) -> dict | None:
    """智能体令牌 → 会话。判据全在 agent_tokens（哈希/撤销/账号/企业）。"""
    return auth.resolve_agent(raw)


def from_token_ex(raw: str) -> tuple[dict | None, str]:
    """带失败原因。MCP server 启动时用它，把"令牌不对"和"数据库连不上"分开。"""
    return auth.resolve_agent_ex(raw)


def scope_allows(role: str, scope: str) -> bool:
    """作用域判定。未声明的作用域一律拒绝（fail closed），与 _gate 同口径。"""
    rule = _SCOPE_RULES.get(scope)
    if rule is None:
        return False
    try:
        return bool(rule(role or ""))
    except Exception:
        return False


def is_read_only(session: dict) -> bool:
    """只读身份（领导/片区/内勤）。给模型裁剪工具清单用，不是权限判据 ——
    真正的权限判据永远是 `scope_allows`。"""
    role = str((session or {}).get("role") or "")
    rule = _SCOPE_RULES.get("write")
    return bool(rule) and not rule(role)


def describe(session: dict) -> dict:
    """给模型/确认卡看的身份摘要（不含任何凭证）。"""
    s = session or {}
    return {"name": s.get("name", ""), "role": s.get("role", ""),
            "zones": list(s.get("zones") or []),
            "company_id": s.get("company_id", "")}
