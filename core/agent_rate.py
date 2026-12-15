# -*- coding: utf-8 -*-
"""智能体入口限流（2026-12-15）

为什么要有
----------
MCP 与 A2A 是**外部系统**在调（HR 助手平台）：对方 agent 一旦循环重试，或者模型自己转圈，
模型与数据库都会被拖着跑。此前任何入口都没有计数 —— 这是对外接入前必须补的一层。

口径（简单、可解释）
-------------------
· 按**账号**计数（`user_id`；没有就是 IP）：同一账号的多个令牌共用配额 —— 给同一个人多把钥匙
  不会放大他的额度；也避免"换个令牌就能重置计数"。
· 两层：
    ① 令牌桶（短时）：容量 BURST、每秒补 REFILL 个 —— 允许突发，长期约 REFILL/s；
    ② 日配额（自然日）：DAILY 次 / 天，本地时区 00:00 归零。
· 纯内存（服务是单进程 ThreadingHTTPServer）。重启清零 —— 配额是防误用，不是计费。
· 可调：环境变量 `HTCS_AGENT_BURST` / `HTCS_AGENT_REFILL` / `HTCS_AGENT_DAILY`。

用法（server.py）
----------------
    allowed, info = agent_rate.check(sess.get("user_id") or client_ip)
    if not allowed: 429 + Retry-After
"""
from __future__ import annotations

import os
import threading
import time

BURST = float(os.environ.get("HTCS_AGENT_BURST", "20"))      # 桶容量（允许的瞬时突发）
REFILL = float(os.environ.get("HTCS_AGENT_REFILL", "0.5"))   # 每秒补多少（0.5 = 30 次/分钟）
DAILY = int(os.environ.get("HTCS_AGENT_DAILY", "3000"))      # 自然日总次数

_LOCK = threading.Lock()
_BUCKETS: dict[str, dict] = {}


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def check(key: str, cost: float = 1.0) -> tuple[bool, dict]:
    """扣一次额度。返回 (是否允许, 说明)。

    说明里带 `retry_after`（秒）与 `scope`（"burst" / "daily"）—— 429 响应会带上，
    调用方（对方 agent / 运维）不用猜"到底什么时候能再发"。
    """
    k = str(key or "unknown")
    now = time.time()
    with _LOCK:
        st = _BUCKETS.get(k)
        if st is None:
            st = {"tokens": BURST, "ts": now, "day": _today(), "used": 0}
            _BUCKETS[k] = st
        # 日配额跨天归零
        if st["day"] != _today():
            st["day"] = _today()
            st["used"] = 0
        # 桶补充
        elapsed = max(0.0, now - st["ts"])
        st["tokens"] = min(BURST, st["tokens"] + elapsed * REFILL)
        st["ts"] = now

        if st["used"] + cost > DAILY:
            reset = 0.0
            try:
                t = time.strptime(_today() + " 23:59:59", "%Y-%m-%d %H:%M:%S")
                reset = max(1.0, time.mktime(t) + 1 - now)
            except Exception:
                reset = 3600.0
            return False, {"scope": "daily", "used": st["used"], "limit": DAILY,
                           "retry_after": int(reset)}
        if st["tokens"] < cost:
            need = (cost - st["tokens"]) / max(REFILL, 0.001)
            return False, {"scope": "burst", "retry_after": int(need) + 1,
                           "tokens": round(st["tokens"], 2), "burst": BURST}
        st["tokens"] -= cost
        st["used"] += int(cost)
        return True, {"scope": "ok", "remaining": round(st["tokens"], 1),
                      "used": st["used"], "limit": DAILY}


def stats() -> dict:
    """给诊断/自检用（没有接口暴露）。"""
    with _LOCK:
        return {k: {"tokens": round(v["tokens"], 1), "used": v["used"], "day": v["day"]}
                for k, v in _BUCKETS.items()}
