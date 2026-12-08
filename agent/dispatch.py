# -*- coding: utf-8 -*-
"""唯一执行入口（2026-12-07）

所有调用都从这里进，顺序固定、不许调换：

    身份 → 工具存在 → 作用域 → 参数校验 → 风险闸 → 执行 → 审计

为什么顺序重要：作用域必须在**参数校验之前**判。反过来的话，
攻击者可以用一个"参数错误"的响应去试探某个工具是否存在、要什么参数 ——
而这件事本身就在告诉他"这条路你走不通但路是通的"。

返回值纪律（这条决定了对账能不能做）
----------------------------------
· 通过全部闸门时，**原样返回既有接口的结果**，一个键都不增不减 ——
  于是「智能体返回的台账」与「界面拿到的台账」可以逐字比对，等效性有证据；
· 被闸门拦下时，返回 `{"ok": false, "error": ..., "_agent": {...}}`，
  `_agent` 是唯一允许出现的智能体私有字段。
"""
from __future__ import annotations

import secrets
import time

import auth
from . import audit, identity, registry, schema as _schema
from .contract import RISK_IMPORT, RISK_READ, RISK_CONFIRM

_reset_caches = None
_IDEM: dict[str, tuple[float, str, dict]] = {}
_IDEM_TTL = 600          # 秒：同一请求 10 分钟内重放返回缓存结果（模型重试很常见）


def install(*, scope_rules: dict, reset_caches=None) -> None:
    """由 server.py 在启动时调用一次：注入角色规则表 + 缓存清理函数。"""
    global _reset_caches
    identity.install(scope_rules)
    _reset_caches = reset_caches


def _reset() -> None:
    """清掉「按身份缓存」的可见集合/告警。

    `_vis_cache` 的键里本来就带 role+zones+company_id，理论上不清也不会串身份；
    但 `_alerts_cache` 的键是 scope，两个不同的人用同一 scope 就会互相看到告警 ——
    线上真出过这个（server.py `_auth_boot` 里那两行注释）。所以每次调用前后都清。
    """
    if _reset_caches is not None:
        try:
            _reset_caches()
            return
        except Exception:
            pass
    try:
        from api_base import _alerts_cache, _vis_cache
        _vis_cache.v = None
        _alerts_cache.v = None
    except Exception:
        pass


def call(name: str, args: dict | None = None, *, session: dict | None = None,
         confirm: str = "", idem: str = "") -> dict:
    t0 = time.perf_counter()
    rid = secrets.token_hex(6)
    sess = session if session is not None else auth.get_request_user()
    if not sess:
        return {"ok": False, "error": "未登录或身份已失效，请重新配置智能体令牌",
                "_agent": {"stage": "identity", "tool": name, "rid": rid}}

    spec = registry.get(name)
    if spec is None:
        near = [n for n in registry.names() if n.startswith(str(name or "")[:3])][:5]
        return {"ok": False,
                "error": f"没有这个工具：{name}" + (f"（是不是想用 {', '.join(near)}？）" if near else ""),
                "_agent": {"stage": "lookup", "tool": name, "rid": rid}}

    role = str(sess.get("role") or "")
    if not identity.scope_allows(role, spec.scope):
        return {"ok": False, "error": f"当前身份（{role}）无权使用该功能",
                "_agent": {"stage": "scope", "tool": name, "rid": rid,
                           "need": spec.scope}}

    clean, errs = _schema.validate(spec.schema, args or {})
    if errs:
        return {"ok": False, "error": "；".join(errs),
                "_agent": {"stage": "args", "tool": name, "rid": rid}}

    # 幂等：同一个 key + 同一份参数 → 直接回上次的结果（防止模型重试造成重复写入）
    sig = audit.args_hash({"t": name, "a": clean})
    key = str(idem or "").strip()
    if key:
        hit = _IDEM.get(key)
        if hit:
            ts, old_sig, old_res = hit
            if time.time() - ts < _IDEM_TTL:
                if old_sig != sig:
                    return {"ok": False,
                            "error": "这个幂等键已经用过了（参数不同），请换一个 key 或不要重复提交",
                            "_agent": {"stage": "idem", "tool": name, "rid": rid}}
                audit.write(tool=name, risk=spec.risk, session=sess, args=clean,
                            result=old_res, ms=int((time.perf_counter() - t0) * 1000),
                            request_id=rid, replayed=True)
                return old_res
            _IDEM.pop(key, None)

    # 风险闸（L2 二次确认 / L3 导入两段式由 guard.py 在 B3 接管；此处 fail closed）
    if spec.risk in (RISK_CONFIRM, RISK_IMPORT) and not str(confirm or "").strip():
        return {"ok": False,
                "error": f"「{spec.title}」属于不可逆操作，需要先出确认卡再执行",
                "needs_confirmation": True,
                "_agent": {"stage": "confirm", "tool": name, "rid": rid,
                           "risk": spec.risk, "args_hash": sig}}

    _prev = auth.get_request_user()
    auth.set_request_user(sess)
    _reset()
    result: dict = {}
    try:
        r = spec.handler(clean)
        result = r if isinstance(r, dict) else {"ok": True, "data": r}
    except Exception as e:
        result = {"ok": False, "error": f"工具执行异常：{type(e).__name__}: {e}"}
    finally:
        auth.set_request_user(_prev or None)
        _reset()

    ms = int((time.perf_counter() - t0) * 1000)
    audit.write(tool=name, risk=spec.risk, session=sess, args=clean,
                result=result, ms=ms, request_id=rid)
    if key and bool(result.get("ok", True)):
        _IDEM[key] = (time.time(), sig, result)
        # 顺手清过期项，量小不必定时器
        for k in [k for k, v in _IDEM.items() if time.time() - v[0] > _IDEM_TTL]:
            _IDEM.pop(k, None)
    return result
