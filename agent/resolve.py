# -*- coding: utf-8 -*-
"""合同指认（2026-12-07）

这是整个智能体最容易出错、也最不能出错的一步。

为什么不能"模型说哪个就是哪个"
------------------------------
· 两个池各存一份同名台账，**编号会重号**（线上 500 份里 250 组）。
  用户说"改 005"，可能是润达池的 005，也可能是晨越池的 005 —— 挑错一个就改错企业；
· 合同名称高度相似（"XX 监理" / "XX 监理（补充）"），模型做子串匹配必错；
· 手输 `1` / `001` / `CY-0001` 指的是同一份（`_key_aliases` 的反推），
  不做归一就会说"合同不存在"。

所以这里的政策是：**能唯一定位就返回那一条，不能就返回候选让人选，绝不猜。**
写操作调用方必须拿 `match.pool + match.ref` 两个字段——只有 `ref`（内部主键）才是精确的，
编号在同一池里也可能重复。

复用说明：候选列表来自 `api_pool_contracts_any`，与界面台账同一个出口、
同一套行级权限（别人的合同在这里根本出不来）。
"""
from __future__ import annotations

from api_base import _key_aliases

_MAX_CANDIDATES = 8


def pools() -> list[dict]:
    """本企业可见的池（key / 显示名 / 顺序）。池名是数据不是常量，一律从这里取。"""
    from api.settings import api_pools
    r = api_pools()
    return list(r.get("pools") or []) if r.get("ok", True) else []


def pool_name(key: str) -> str:
    """池 key → 显示名；查不到就原样回 key（**不许塞一个假名字**）。"""
    for p in pools():
        if str(p.get("key") or "") == str(key or ""):
            return str(p.get("name") or key)
    return str(key or "")


def candidates(*, pool: str = "", q: str = "", limit: int = _MAX_CANDIDATES) -> dict:
    """按编号/名称/业主找合同。返回候选，不替调用方做决定。

    return:
      {"ok": True,  "match": {...}}                      唯一命中
      {"ok": False, "need_pick": True, "candidates": [...]}  多候选
      {"ok": False, "need_pick": True, "candidates": []}     一条都没有
    """
    from api.contracts import api_pool_contracts_any

    kw = str(q or "").strip()
    if not kw:
        return {"ok": False, "need_input": True,
                "error": "请给出合同编号或项目名称（例如 005 / 光明区XX监理）"}

    want = [str(pool or "").strip()] if str(pool or "").strip() else \
        [str(p.get("key") or "") for p in pools()]
    want = [w for w in want if w]

    rows: list[dict] = []
    for key in want:
        r = api_pool_contracts_any({"pool": key, "q": kw})
        if not r.get("ok", True):
            continue
        for c in r.get("contracts") or []:
            rows.append({
                "contract_id": str(c.get("contract_id") or ""),
                "ref": int(c.get("id") or 0),
                "name": str(c.get("name") or ""),
                "counterparty": str(c.get("counterparty") or ""),
                "amount": str(c.get("amount") or ""),
                "zone": str(c.get("zone") or ""),
                "pool": key,
                "pool_name": str(r.get("pool_name") or key),
            })

    if not rows:
        return {"ok": False, "need_pick": True, "candidates": [],
                "error": f"你的范围内没有匹配「{kw}」的合同"}

    # ① 编号等价写法（1 / 001 / CY-0001）优先：这是用户最常说的"那个 5 号"
    alias = set(_key_aliases(kw))
    exact = [r for r in rows if r["contract_id"] in alias]
    if exact:
        rows = exact

    # ② 去重：同池同主键只留一条
    seen: set = set()
    uniq: list[dict] = []
    for r in rows:
        k = (r["pool"], r["ref"] or r["contract_id"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)

    if len(uniq) == 1:
        return {"ok": True, "match": uniq[0]}

    # ③ 多候选：按金额降序给前 N 个，并明确告诉调用方"必须选"
    def _amt(x):
        try:
            return float(str(x.get("amount") or "0").replace(",", ""))
        except Exception:
            return 0.0

    uniq.sort(key=_amt, reverse=True)
    more = len(uniq) - len(uniq[:limit])
    return {"ok": False, "need_pick": True, "candidates": uniq[:limit],
            "more": more,
            # 2026-12-10：这句话原来写成给模型的指令（"拿候选里的 pool + ref 再调一次"），
            # 模型会原样念给用户听，用户看到一串操作黑话。改成**人和模型都能读**的问法。
            "error": f"「{kw}」对应 {len(uniq)} 份合同"
                     + ("（两个池同编号很常见）" if len({r["pool"] for r in uniq}) > 1 else "")
                     + "。请用完整的合同编号（如 CY-JL-2019-001）或说出项目名称。"}


def by_ref(pool: str, ref: int) -> dict | None:
    """按（池, 内部主键）精确定位——写操作的唯一正确姿势。"""
    from api.contracts import api_pool_contracts_any
    r = api_pool_contracts_any({"pool": pool})
    if not r.get("ok", True):
        return None
    for c in r.get("contracts") or []:
        if int(c.get("id") or 0) == int(ref or 0):
            return {"contract_id": str(c.get("contract_id") or ""),
                    "ref": int(c.get("id") or 0),
                    "name": str(c.get("name") or ""), "pool": pool,
                    "pool_name": str(r.get("pool_name") or pool)}
    return None
