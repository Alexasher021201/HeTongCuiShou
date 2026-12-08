# -*- coding: utf-8 -*-
"""工具契约（2026-12-07）

一个工具 = 一条既有接口 + 一份给模型看的说明书 + 一句风险定级。
**没有第五条信息** —— 凡是"这个工具额外做什么业务"的念头，都说明业务该改在 api/ 里。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

# ---------------------------------------------------------------- 风险分级
# 分级不是"重要程度"，是**错了能不能回头**：
RISK_READ = "L0"      # 只读。错了重问一次就行
RISK_WRITE = "L1"     # 单笔写，写完能立刻回读校验（新增登记 / 加节点 / 收款登记）
RISK_CONFIRM = "L2"   # 不可逆或动口径（删节点 / 改金额基数 / 批量 / 改状态）→ 二次确认
RISK_IMPORT = "L3"    # 批量入库（导入）→ 预览 + 确认（文件指纹）

RISK_ORDER = {RISK_READ: 0, RISK_WRITE: 1, RISK_CONFIRM: 2, RISK_IMPORT: 3}
RISK_CN = {RISK_READ: "只读", RISK_WRITE: "单笔写", RISK_CONFIRM: "需二次确认", RISK_IMPORT: "导入"}


@dataclass(frozen=True)
class ToolSpec:
    """一条工具声明。字段少是故意的：字段一多就会有人往里塞业务。"""

    name: str
    """稳定标识（snake_case）。外部系统、审计日志、确认票据都认这个名字，**不许改名**。"""

    title: str
    """中文短名，给确认卡和日志用（模型看不看无所谓）。"""

    desc: str
    """给模型看的说明。必须写清口径（元/实际合同额/两池重号），
    因为模型唯一的信息来源就是这段字。"""

    schema: dict
    """入参 JSON Schema（object）。用 agent/schema.py 校验，多余字段一律拒绝。"""

    scope: str
    """作用域，**必须与 server.ROUTES_* 里该路径的声明逐字相同**。
    registry.validate 会对着路由表核对，不一致直接起不来 —— 这是防"工具说只读、路由其实可写"。"""

    risk: str
    """风险分级（RISK_*）。L2/L3 没拿到确认票据不许执行。"""

    route: tuple[str, str]
    """(method, path)，指向真实接口。启动自检的唯一依据。"""

    handler: Callable[[dict], dict]
    """处理器。签名固定 `(args: dict) -> dict`，返回既有接口的原样结果。"""

    also_routes: tuple[tuple[str, str], ...] = ()
    """组合工具额外用到的路由，同样要过自检（存在 + scope 一致）。

    为什么需要：查一份合同在界面上是**三次请求**（列表行 / 收款明细 / 动作流水），
    `/api/contract` 是只读润达池的**老接口**，拿它查晨越池会返回另一份同编号合同。
    组合工具把界面那三次请求原样串起来，于是"智能体看到的"就是"页面上看到的"。
    代价是它不能对单个路由做逐字对账 —— 所以组合工具必须让每个部件都来自
    **同一个 api 函数**，不许自己拼字段。"""

    composite: bool = False
    """True = 多接口拼装。对账时按部件比，不按整体比。"""

    precheck: Callable[[dict], str] | None = None
    """参数的业务级预检，返回错误文案（空串＝通过）。

    在**风险闸之前**执行，所以"字段名写错""填了只读的派生列"这类错误
    不会先给用户弹一张确认卡、确认完才说不能改 —— 那等于让用户白点一次。
    只能做纯参数判断（不读库、不写库），否则预检本身就成了业务逻辑。"""

    tags: tuple[str, ...] = field(default_factory=tuple)
    """检索标签（mcp / 调试面板按它分组）。不参与任何判定。"""

    def for_llm(self) -> dict:
        """给模型看的形态（Anthropic / OpenAI 两家都能直接吃 input_schema）。"""
        return {"name": self.name, "title": self.title,
                "description": self.desc, "input_schema": self.schema}

    def for_audit(self) -> dict:
        return {"name": self.name, "risk": self.risk, "route": list(self.route),
                "scope": self.scope}
