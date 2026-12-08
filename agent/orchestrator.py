# -*- coding: utf-8 -*-
"""编排器：plan → execute → 观测 → replan（2026-12-07）

它不是"一个会聊天的循环"，而是**一个带刹车和回头路的执行器**。四件事各自有明确规则：

plan（选工具）
  工具清单按身份裁剪：只读身份根本看不到写工具（`registry.llm_tools(max_risk=...)`）。
  裁掉比"调了再拒"好：模型不会反复尝试一个注定失败的动作。

execute（执行）
  一律经 `dispatch.call`，不许直连 `api.*`。于是权限、参数校验、幂等、审计全都在。

观测（判断这一步算不算成功）
  不是看 HTTP 200，而是看业务语义：
    · `ok=false`            → 把原因原样带回去，让模型改参数或换路子；
    · `need_pick`           → **立刻停**，把候选交给用户选（两池重号时绝不能自己挑）；
    · `needs_confirmation`  → **立刻停**，出确认卡等用户点；
    · 同一份参数重复调两次  → **立刻停**（模型在原地打转，再转只会烧钱）。

replan（下一步）
  把结果按通道协议回填成消息：native 用 `tool` 角色，json 用 user 消息。
  有步数上限，且**不允许模型自己确认自己的提案**（确认卡只能由人点）。

⚠️ 这里没有任何业务判断。金额怎么算、谁欠谁、逾期几天，全部由 `api.*` 决定；
   编排器只负责"下一步调什么"和"什么时候该停下来问人"。
"""
from __future__ import annotations

import json
import secrets

import auth
from . import audit, dispatch, identity, prompts, registry
from .channel import Channel, available


_MAX_TOOL_CHARS = 12000      # 单个工具结果回填给模型的最大字符数
_MAX_LIST_ROWS = 20          # 列表类结果回填前只留前 N 行（汇总请用 overview）
_MAX_SAME_TOOL = 3           # 同一个工具在一次对话里最多调 3 次（防反复查同一件事）


def _trim_for_model(name: str, result: dict) -> tuple[str, str]:
    """把工具结果压成能塞进上下文的样子，并返回 (文本, 说明)。

    为什么必须压：`overview` 单次 1.2MB、台账 500 行 3MB。原样回填必然超上下文，
    表现是"模型说看不见数据"或者 400。**只压给模型看的部分，审计里存的是完整结果的
    指纹**，不影响事后核对。
    """
    note = ""
    r = result
    if isinstance(r, dict) and isinstance(r.get("contracts"), list) and len(r["contracts"]) > _MAX_LIST_ROWS:
        total = r.get("total", len(r["contracts"]))
        r = dict(r)
        r["contracts"] = r["contracts"][:_MAX_LIST_ROWS]
        note = f"（清单已压到前 {_MAX_LIST_ROWS} 行，共 {total} 行；要汇总请用 overview）"
    try:
        s = json.dumps(r, ensure_ascii=False, default=str)
    except Exception:
        s = str(r)
    if len(s) > _MAX_TOOL_CHARS:
        s = s[:_MAX_TOOL_CHARS] + "…（结果过长已截断）"
        note = note or "（结果过长已截断）"
    return s, note


def run(message: str, *, session: dict | None = None, provider: str = "workbuddy",
        history: list[dict] | None = None, max_steps: int = 8,
        native: bool | None = None) -> dict:
    """跑一轮对话。返回 {ok, text, steps, mode, trace, fallback_note?}。"""
    registry.load()
    sess = session if session is not None else auth.get_request_user()
    if not sess:
        return {"ok": False, "error": "未登录或身份已失效"}
    text_in = str(message or "").strip()
    if not text_in:
        return {"ok": False, "error": "空消息"}

    # —— 通道：WorkBuddy 优先，不可用则降级 DeepSeek（与 /api/chat 同一口径）——
    fallback_note = ""
    _ok, _why = available(provider)
    if not _ok:
        fallback_note = f"{provider} 通道不可用（{_why}），已降级 DeepSeek。"
        provider = "deepseek"
        _ok, _why = available(provider)
        if not _ok:
            return {"ok": False, "error": f"两个模型通道都不可用：{_why}"}
    ch = Channel(provider, native)

    # —— 工具按身份裁剪 ——
    max_risk = "L0" if identity.is_read_only(sess) else "L1"
    specs = registry.llm_tools(max_risk=max_risk)
    if not specs:
        return {"ok": False, "error": "当前身份没有可用工具"}

    msgs: list[dict] = [{"role": "system", "content": prompts.system_prompt(sess)}]
    for h in (history or [])[-8:]:
        role = str(h.get("role") or "")
        if role in ("user", "assistant") and str(h.get("content") or "").strip():
            msgs.append({"role": role, "content": str(h["content"])})
    msgs.append({"role": "user", "content": text_in})

    rid = secrets.token_hex(6)
    trace: list[dict] = []
    seen: dict[str, int] = {}
    used: dict[str, int] = {}
    tokens_in = tokens_out = 0

    for step in range(1, max_steps + 1):
        r = ch.complete(msgs, specs)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "模型调用失败",
                    "mode": r.get("mode"), "steps": step - 1,
                    "trace": trace, "fallback_note": fallback_note}
        tokens_in += int(r.get("tokens_in") or 0)
        tokens_out += int(r.get("tokens_out") or 0)

        calls = r.get("tool_calls") or []
        if not calls:
            out = {"ok": True, "text": str(r.get("text") or "").strip(),
                   "steps": step, "mode": r.get("mode"), "trace": trace,
                   "provider": r.get("provider"), "rid": rid,
                   "tokens_in": tokens_in, "tokens_out": tokens_out}
            if fallback_note:
                out["fallback_note"] = fallback_note
            return out

        # —— execute ——
        results: list[tuple[dict, dict, str]] = []      # (call, result, note)
        for c in calls:
            name, args = c.get("name") or "", c.get("args") or {}
            sig = audit.args_hash({"t": name, "a": args})
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] >= 2:
                return {"ok": False,
                        "error": f"模型在原地打转（重复调用 {name} 且参数相同两次），已停下。"
                                 f"请把问题说得更具体一点。",
                        "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
            used[name] = used.get(name, 0) + 1
            if used[name] > _MAX_SAME_TOOL:
                return {"ok": False,
                        "error": f"同一个工具（{name}）调了 {_MAX_SAME_TOOL} 次还没收敛，已停下。"
                                 f"多半是问题太宽或参数一直没对上，请换个问法。",
                        "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
            res = dispatch.call(name, args, session=sess, idem=f"{rid}-{step}-{sig[:8]}")
            trace.append({"step": step, "tool": name, "ok": bool(res.get("ok", True)),
                          "ms": 0, "args_hash": sig})

            # —— 观测：两类"必须停下来问人"的结果 ——
            if isinstance(res, dict) and res.get("need_pick"):
                return {"ok": False, "needs_choice": True,
                        "text": str(res.get("error") or "有多份匹配，请选择一份"),
                        "candidates": res.get("candidates") or [],
                        "tool": name, "steps": step, "mode": r.get("mode"),
                        "trace": trace, "rid": rid}
            if isinstance(res, dict) and res.get("needs_confirmation"):
                return {"ok": False, "needs_confirmation": True,
                        "text": str(res.get("error") or "这一步需要你确认"),
                        "tool": name, "risk": (res.get("_agent") or {}).get("risk"),
                        "args_hash": (res.get("_agent") or {}).get("args_hash"),
                        "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
            body, note = _trim_for_model(name, res)
            results.append((c, res, (note + "\n" + body).strip() if note else body))

        # —— replan：把结果按通道协议回填 ——
        if r.get("mode") == "native":
            msgs.append({"role": "assistant", "content": r.get("text") or "",
                         "tool_calls": [{"id": c.get("id") or f"c{i}",
                                         "type": "function",
                                         "function": {"name": c.get("name"),
                                                      "arguments": json.dumps(c.get("args") or {},
                                                                              ensure_ascii=False)}}
                                        for i, (c, _res, _t) in enumerate(results)]})
            for i, (c, _res, body) in enumerate(results):
                msgs.append({"role": "tool", "tool_call_id": c.get("id") or f"c{i}",
                             "content": body})
        else:
            msgs.append({"role": "assistant",
                         "content": json.dumps({"tool": results[0][0].get("name"),
                                                "args": results[0][0].get("args") or {}},
                                               ensure_ascii=False)})
            for _c, _res, body in results:
                msgs.append({"role": "user", "content": "工具结果：\n" + body})

    return {"ok": False,
            "error": f"这件事需要 {max_steps} 步以上才能完成，已停下（避免无限循环）。"
                     f"建议拆成几个小问题分别问。",
            "steps": max_steps, "mode": ch.describe().get("mode"),
            "trace": trace, "rid": rid}
