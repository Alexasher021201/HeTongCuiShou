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
         also_routes: tuple[tuple[str, str], ...] = (), composite: bool = False,
         precheck=None):
    """注册一个工具。重名直接抛错 —— 重名意味着有一个会永远调不到。"""
    def deco(fn):
        if name in _TOOLS:
            raise ValueError(f"工具重名：{name}")
        if not callable(fn):
            raise TypeError(f"工具 {name} 的 handler 不是可调用对象")
        _sch = _with_confirm(schema, risk)      # 不能写回 schema：那会把它变成局部变量
        _TOOLS[name] = ToolSpec(name=name, title=title, desc=desc, schema=_sch,
                                scope=scope, risk=risk, route=route,
                                handler=fn, tags=tuple(tags),
                                also_routes=tuple(also_routes),
                                composite=bool(composite),
                                precheck=precheck)
        _ORDER.append(name)
        return fn
    return deco


def _with_confirm(schema: dict, risk: str) -> dict:
    """给需要确认的工具自动补一个 `confirm_token` 入参。

    🚨 2026-12-08 真实事故：第一版把票据放在工具**结果**里让模型"带回来再调一次"，
    却没在入参声明这个字段 —— 于是模型无路可传，只能瞎试几个名字，
    全被"不认识的参数"挡掉，最后告诉用户"接口没有提供传入确认码的参数"。
    它说得对，是我的契约漏了。

    放在注册处统一补（而不是每个工具手写一遍），这样以后新增 L2/L3 工具不会漏。
    """
    from .contract import RISK_CONFIRM, RISK_IMPORT
    if risk not in (RISK_CONFIRM, RISK_IMPORT):
        return schema
    import copy
    s = copy.deepcopy(schema or {"type": "object", "properties": {}})
    s.setdefault("type", "object")
    props = s.setdefault("properties", {})
    props["confirm_token"] = {
        "type": "string", "maxLength": 80,
        "description": ("确认票据。第一次调用不带它，会返回确认卡和 confirm_token；"
                        "把卡片内容给用户看、得到明确同意后，把 token 作为参数传回来再调用一次。"
                        "token 5 分钟有效、只能用一次，参数一变就作废。")}
    return s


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
    from .tools import export, read, write   # noqa: F401  只读 / 写 / 导出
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
