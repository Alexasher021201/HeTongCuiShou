# -*- coding: utf-8 -*-
"""工具注册表 + 启动自检（2026-12-07）

自检是这个文件存在的**唯一理由**。没有它，工具就是一份会慢慢腐烂的副本：
接口改了名、scope 从 login 调成 write、路径拼错一个字母 —— 界面照常能用，
智能体却会在某天安静地调错口子（或者更糟：调到一个"只读身份也能写"的口子上）。

自检判据全部来自 server.py 的路由表，不另写一份清单：
  · 工具声明的 route 必须真实存在；
  · 工具声明的 scope 必须与路由表逐字相同；
  · 写类工具（risk ≥ L1）不得挂在只读作用域上；
  · 只读工具若用 POST，必须落在 `RO_ALLOW_READONLY_ALLOW` 白名单里（例如导入预演）。
任何一条不过 → `validate()` 返回错误，调用方应当让服务起不来（fail closed）。
"""
from __future__ import annotations

from .contract import RISK_READ, ToolSpec

_TOOLS: dict[str, ToolSpec] = {}
_ORDER: list[str] = []


def tool(*, name: str, title: str, desc: str, schema: dict, scope: str,
         risk: str, route: tuple[str, str], tags: tuple[str, ...] = (),
         also_routes: tuple[tuple[str, str], ...] = (), composite: bool = False):
    """注册一个工具。重名直接抛错 —— 重名意味着有一个会永远调不到。"""
    def deco(fn):
        if name in _TOOLS:
            raise ValueError(f"工具重名：{name}")
        if not callable(fn):
            raise TypeError(f"工具 {name} 的 handler 不是可调用对象")
        _TOOLS[name] = ToolSpec(name=name, title=title, desc=desc, schema=schema,
                                scope=scope, risk=risk, route=route,
                                handler=fn, tags=tuple(tags),
                                also_routes=tuple(also_routes),
                                composite=bool(composite))
        _ORDER.append(name)
        return fn
    return deco


def get(name: str) -> ToolSpec | None:
    return _TOOLS.get(str(name or "").strip())


def names() -> list[str]:
    return list(_ORDER)


def all_specs() -> list[ToolSpec]:
    return [_TOOLS[n] for n in _ORDER]


def llm_tools(max_risk: str | None = None) -> list[dict]:
    """给模型的工具清单。`max_risk` 用来按会话裁剪（例如只读身份只发 L0）。"""
    if max_risk is None:
        return [s.for_llm() for s in all_specs()]
    from .contract import RISK_ORDER
    lim = RISK_ORDER.get(max_risk, 99)
    return [s.for_llm() for s in all_specs() if RISK_ORDER.get(s.risk, 99) <= lim]


def load() -> None:
    """导入各域工具模块（触发注册）。幂等：重复调用不会重复注册。"""
    if getattr(load, "_done", False):
        return
    from .tools import read              # noqa: F401  只读域（B2）
    load._done = True                    # type: ignore[attr-defined]


# ---------------------------------------------------------------- 自检
def validate(post_routes: dict, get_routes: dict, *, readonly_allow=(),
             login_scope: str = "login",
             write_scopes: tuple[str, ...] = ("write", "manage", "super")) -> list[str]:
    """对着真实路由表核一遍。返回错误列表；空列表＝全部对得上。"""
    errs: list[str] = []
    _ro_allow = set(readonly_allow or ())
    for s in all_specs():
        # ① 主路由 + 组合工具附带的每条路由，都要真实存在且 scope 一致
        for method, path in (s.route,) + tuple(s.also_routes):
            table = post_routes if str(method).upper() == "POST" else get_routes
            item = table.get(path)
            if item is None:
                errs.append(f"[{s.name}] 路由不存在：{method} {path}")
                continue
            if item[0] != s.scope:
                errs.append(f"[{s.name}] scope 声明不一致：工具={s.scope} 路由={item[0]}（{path}）")

        # ② 风险与作用域必须自洽（写工具挂在只读口子上 = 声明是假的）
        method, path = s.route
        table = post_routes if str(method).upper() == "POST" else get_routes
        item = table.get(path)
        if item is None:
            continue
        real_scope = item[0]
        if s.risk != RISK_READ:
            if real_scope not in write_scopes:
                errs.append(f"[{s.name}] 写类工具（{s.risk}）却挂在只读作用域 {real_scope}（{path}）")
            if str(method).upper() != "POST":
                errs.append(f"[{s.name}] 写类工具必须走 POST，声明的是 {method} {path}")
        else:
            if str(method).upper() == "POST" and real_scope != login_scope and path not in _ro_allow:
                errs.append(f"[{s.name}] 只读工具用了 POST 但不在只读白名单：{path}")
    return errs
