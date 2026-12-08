# -*- coding: utf-8 -*-
"""智能体包：把 SaaS 的接口翻译成「模型能调、人能审」的工具（2026-12-07）

设计底线（四条，改代码前先读）
------------------------------
1. **不重写业务**。工具的处理器只有三件事：校验参数 → 指认对象 → 调既有 `api.*` 函数。
   不存在第二套写库逻辑，所以「智能体改 = 界面改」是结构保证，不是靠人对齐。
2. **一个收口**。所有调用都从 `dispatch.call()` 进：身份 → 作用域 → 参数 → 风险 → 审计。
   外部系统（MCP / 专家）也只能走这里，不许绕过。
3. **口径不派发**。金额单位是元不是万，基数是「实际合同额」，汇总数字一律取
   `overview/alerts/dashboard` 的既有出口，禁止模型自己加总（那是第二口径）。
4. **歧义就反问**。合同编号两池会重号，`resolve.py` 遇到多候选一律返回候选，
   不许挑一个"看起来最像"的去执行写操作。

目录
----
    contract.py   工具契约（ToolSpec + 风险分级）
    schema.py     参数校验（JSON Schema 子集，拒绝多余字段）
    registry.py   注册表 + 启动自检（对着 server 的路由表核，防漂移）
    identity.py   身份与作用域闸（判据由 server 注入，不复制一份）
    dispatch.py   唯一执行入口
    resolve.py    合同/池指认（多候选返回候选）
    audit.py      写 runtime/agent_audit.jsonl
    tools/        工具实现，按域分文件（read / write / imports / docs / kb）
    adapters/     对外形态（http 挂到 server.py；mcp / a2a 后续）
"""
from __future__ import annotations

import sys
from pathlib import Path

# 标准库之外零依赖；但 `core/` 与项目根必须进 path ——
# MCP server 是独立进程，不靠 server.py 那行 insert 也能起来。
_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_ROOT / "core"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

__all__ = ["contract", "schema", "registry", "identity", "dispatch", "resolve", "audit"]
