# -*- coding: utf-8 -*-
"""模型通道抽象（2026-12-07）

问题
----
用户要求主力走 WorkBuddy 连接器，但实测 `wb_chat()` 是一个纯 chat-completions 代理：
只发 `messages`、只读 `choices[0].message.content`，还会用 `_strip_tool_leak()` 把
工具标签连同其后的内容一起删掉。也就是说**它现在没有任何 function calling 能力**，
而连接器当前 `enabled=false`、无端点无 key，连探测都做不了。

所以不能把编排写死在"原生工具调用"上。这里做两档协议：

    native  宿主认 OpenAI `tools` 并回 `tool_calls` → 直接映射成工具调用
    json    宿主只会写字 → 用**严格 JSON 信封**（`{"tool":..., "args":{}}` / `{"final":...}`）

选哪一档**不靠配置**，靠一次极小成本的探测（`probe_native()`），结果缓存 1 小时。
好处：用户哪天把连接器配好、宿主支持工具调用，这里自动切到原生，**不改一行代码**；
哪天宿主升级把 tools 字段吃掉了，也只是自动降级，不会 500。

两条路共用 `agent/registry.py` 的同一份工具清单和 `agent/dispatch.py` 的同一个执行口，
所以"换个通道"不会改变任何权限或数据口径 —— 只改变模型怎么把意图表达出来。
"""
from __future__ import annotations

import json
import re
import time

_PROBE: dict[str, tuple[float, bool]] = {}
_PROBE_TTL = 3600

_JSON_PROTOCOL = """
【工具调用协议（必须严格遵守）】
你不能直接执行任何操作。要查数据或执行动作，只能从下面的工具列表里选**一个**，并且
**只输出一个 JSON 对象**，不要输出任何解释、不要加代码块以外的文字：

    调用工具： {"tool": "工具名", "args": { ... }}
    给出结论： {"final": "给用户看的最终回答"}

规则：
1. 一次只输出一个 JSON。要连续做几步，就等系统把上一步结果给你之后，再输出下一个。
2. `args` 必须严格符合该工具的参数定义，**不要塞多余字段**（多余字段会被拒绝）。
3. 用户的话里信息不足时，不要猜：输出 {"final": "…反问他具体是哪一个…"}。
4. 结果回来后如果数字对不上或者用户提到了别的对象，可以再调一次工具，最多 8 步。
5. 最终回答必须是中文、给业务人员看的，不要提"工具""参数""JSON"这些词。

可用工具：
"""


def _cfg_channel(provider: str) -> dict:
    """连通性摘要（只读配置，不发起请求）。

    ⚠️ **必须用 `api.chat` 的 `load_cfg()`**，不能用 `config_loader.load_config()`：
    后者读的是 `config.yaml`（催收策略：宽限期/时效/利息），里面**没有模型通道**；
    模型端点与密钥在 `runtime/config.json`，由设置页写、`load_cfg()` 读。
    2026-12-08 实测踩过：用错源 → 明明配了 key 却报"未配置 API Key"，
    表现是智能体说"两个通道都不可用"而界面上 AI 问答一切正常。
    """
    try:
        from api.chat import load_cfg
        cfg = load_cfg()
    except Exception:
        return {}
    if provider == "workbuddy":
        return dict(cfg.get("workbuddy") or {})
    return dict(cfg.get("deepseek") or {})


def available(provider: str) -> tuple[bool, str]:
    """这条通道现在能不能用。返回 (能不能, 不能的原因)。"""
    c = _cfg_channel(provider)
    if provider == "workbuddy":
        if not c.get("enabled", False):
            return False, "WorkBuddy 连接器未启用（设置页开启）"
        if not str(c.get("endpoint") or "").strip():
            return False, "连接器未配置端点 URL"
        return True, ""
    if not str(c.get("api_key") or "").strip():
        return False, "未配置 DeepSeek API Key"
    return True, ""


def _call(provider: str, messages: list[dict], tools: list | None,
          max_tokens: int | None = None) -> dict:
    """唯一的发送出口。provider → 既有函数，端点/密钥/超时都归它们管。"""
    from api.chat import ds_chat, wb_chat
    if provider == "workbuddy":
        return wb_chat(messages, tools=tools, max_tokens=max_tokens)
    return ds_chat(messages, tools=tools, max_tokens=max_tokens)


def to_openai_tools(specs: list[dict]) -> list[dict]:
    """registry 的 llm 形态 → OpenAI function 形态（DeepSeek / 多数网关都吃这套）。"""
    out = []
    for s in specs:
        out.append({"type": "function",
                    "function": {"name": s["name"],
                                 "description": s.get("description") or s.get("title") or "",
                                 "parameters": s.get("input_schema") or
                                               {"type": "object", "properties": {}}}})
    return out


def _catalog(specs: list[dict]) -> str:
    lines = []
    for s in specs:
        lines.append(f"- {s['name']}（{s.get('title') or ''}）：{s.get('description') or ''}")
        lines.append(f"  参数：{json.dumps(s.get('input_schema') or {}, ensure_ascii=False)}")
    return "\n".join(lines)


def probe_native(provider: str, *, force: bool = False, timeout_ttl: int = _PROBE_TTL) -> bool:
    """探一次：这条通道认不认 OpenAI tools。

    用一枚"必须调用"的极简工具去试（`ping`，无参数）。判断依据只有一个：
    响应里有没有 `tool_calls`。**不根据 HTTP 200 判断** —— 很多网关会把不认识的
    `tools` 字段直接忽略，照样 200、照样返回一段正文，那等于没有工具能力。
    """
    key = str(provider or "")
    hit = _PROBE.get(key)
    if hit and not force and time.time() - hit[0] < timeout_ttl:
        return hit[1]
    ok, _why = available(provider)
    if not ok:
        _PROBE[key] = (time.time(), False)
        return False
    ping = [{"type": "function",
             "function": {"name": "ping",
                          "description": "连通性探测。收到这个指令就调用它，不要回答别的。",
                          "parameters": {"type": "object", "properties": {}, "required": []}}}]
    try:
        r = _call(provider, [{"role": "user", "content": "调用 ping 工具。"}], ping, 64)
        native = bool(r.get("ok") and (r.get("tool_calls") or []))
    except Exception:
        native = False
    _PROBE[key] = (time.time(), native)
    return native


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def parse_envelope(text: str) -> tuple[dict | None, str]:
    """从模型的文字里取出一个 JSON 信封。

    返回 (信封, 剩余文字)。取不到信封时信封为 None，正文原样返回。
    用 `raw_decode` 而不是 `json.loads`：模型常在 JSON 后面继续写一段解释，
    `json.loads` 会整段失败，`raw_decode` 能只吃掉前面那个对象。
    """
    s = str(text or "").strip()
    if not s:
        return None, ""
    cand = s
    m = _FENCE_RE.search(s)
    if m:
        cand = m.group(1).strip()
    i = cand.find("{")
    if i < 0:
        return None, s
    try:
        obj, _end = json.JSONDecoder().raw_decode(cand[i:])
    except Exception:
        return None, s
    if not isinstance(obj, dict):
        return None, s
    if "tool" in obj or "name" in obj or "action" in obj or "final" in obj:
        return obj, ""
    return None, s


class Channel:
    """一次会话的通道实例。`native` 可以显式指定（调试/测试用），否则自动探测。"""

    def __init__(self, provider: str = "deepseek", native: bool | None = None):
        self.provider = provider if provider in ("workbuddy", "deepseek") else "deepseek"
        self.native = probe_native(self.provider) if native is None else bool(native)
        self.last_error = ""

    def describe(self) -> dict:
        return {"provider": self.provider, "mode": "native" if self.native else "json"}

    def complete(self, messages: list[dict], specs: list[dict],
                 max_tokens: int | None = None) -> dict:
        """跑一轮模型。返回 {ok, text, tool_calls:[{id,name,args}], provider, mode}。

        `max_tokens`（2026-12-10）：编排器传一个上限，防止模型复读失控时把整段
        预算烧光。默认 None = 用配置里的值。
        """
        if self.native:
            r = _call(self.provider, messages, to_openai_tools(specs), max_tokens=max_tokens)
            if not r.get("ok"):
                self.last_error = str(r.get("error") or "")
                return {"ok": False, "error": self.last_error,
                        "provider": self.provider, "mode": "native"}
            calls = []
            for c in (r.get("tool_calls") or []):
                args = c.get("args")
                if isinstance(args, str):
                    try:
                        args = json.loads(args or "{}")
                    except Exception:
                        args = {}
                calls.append({"id": c.get("id") or "", "name": c.get("name") or "",
                              "args": args if isinstance(args, dict) else {}})
            return {"ok": True, "text": r.get("content") or "", "tool_calls": calls,
                    "provider": self.provider, "mode": "native",
                    "tokens_in": r.get("tokens_in", 0), "tokens_out": r.get("tokens_out", 0)}

        # —— JSON 信封模式：把协议和工具目录拼进 system —— 
        sys_extra = _JSON_PROTOCOL + _catalog(specs)
        msgs = list(messages)
        if msgs and msgs[0].get("role") == "system":
            msgs[0] = {"role": "system", "content": str(msgs[0].get("content") or "") + "\n" + sys_extra}
        else:
            msgs.insert(0, {"role": "system", "content": sys_extra})
        r = _call(self.provider, msgs, None)
        if not r.get("ok"):
            self.last_error = str(r.get("error") or "")
            return {"ok": False, "error": self.last_error,
                    "provider": self.provider, "mode": "json"}
        text = r.get("content") or ""
        env, rest = parse_envelope(text)
        if env is None:
            return {"ok": True, "text": rest, "tool_calls": [],
                    "provider": self.provider, "mode": "json",
                    "tokens_in": r.get("tokens_in", 0), "tokens_out": r.get("tokens_out", 0)}
        if "final" in env:
            return {"ok": True, "text": str(env.get("final") or ""), "tool_calls": [],
                    "provider": self.provider, "mode": "json",
                    "tokens_in": r.get("tokens_in", 0), "tokens_out": r.get("tokens_out", 0)}
        name = str(env.get("tool") or env.get("name") or env.get("action") or "").strip()
        args = env.get("args")
        if args is None:
            args = env.get("arguments")
        if not isinstance(args, dict):
            args = {}
        return {"ok": True, "text": "", "tool_calls": [{"id": "c1", "name": name, "args": args}],
                "provider": self.provider, "mode": "json",
                "tokens_in": r.get("tokens_in", 0), "tokens_out": r.get("tokens_out", 0)}
