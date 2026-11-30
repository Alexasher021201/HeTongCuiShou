# -*- coding: utf-8 -*-
"""统一泄露检测（2026-11-10）。

背景
----
权限过滤原来散在 40+ 个接口里（每个接口自己调 `_visible_cids()` 再筛一遍）。
这种写法只要有一个接口忘了筛、或者走了旁路（直接读文件 / 起子进程 / 导出二进制），
数据就漏出去了，而且**不会报错**——只能靠人一个个模块点。

做法
----
1. 台账读写统一收在 `repo` 层（`repo.read_table` 默认按身份过滤），这是「一个出口」；
2. 真正出网的那一刻（HTTP 响应）再过这一道检测：把响应体里的合同编号抠出来，
   只要出现「库里存在、但当前身份看不见」的编号，就判定泄露。

这一道是**兜底**，不依赖任何接口记得写过滤 —— 接口漏了，这里也拦得住。

支持 JSON / 纯文本 / xlsx（xlsx 是 zip，解出内部 XML 再扫）。
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
import zipfile
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "备份" / "leak_guard.log"

# 合同编号形态：CY-JL-2020-004 / CY-QZ-2022-001-2 / HT_XX_2021_01，以及自动编号 CY-0001 / num1 / re1
_ID_RE = re.compile(
    r"(?:[A-Za-z]{2,10}[-_][A-Za-z0-9]{1,10}[-_]\d{2,6}(?:[-_]\d{1,4})?)"
    r"|(?:\b(?:num|re)\d{1,6}\b)"
)

_ALL_IDS: set[str] = set()
_ALL_AT = 0.0
# 2026-11-20 任务二：除合同编号外，再扫「高精度金额」与「11 位手机号」。
# 只收这两类是因为它们**误报可控**：
#   · 金额要求「≥6 位整数 + 两位小数」——裸整数（ID、页码、数量）一个都不扫；
#   · 手机号要求 11 位且 1[3-9] 开头——8 位座机太容易撞，不收。
_AMT_RE = re.compile(r"(?<![\d.])(?:\d{1,3}(?:,\d{3}){2,}|\d{6,})\.\d{2}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_ALL_VALUES: dict[str, set[int]] = {}     # 值 → 拥有它的合同主键集合
_VAL_AT = 0.0
_ALL_PKS: set[int] = set()                # 全部合同主键（按行判用）
_PK_AT = 0.0
_LOCK = threading.Lock()
_HITS: deque = deque(maxlen=200)
_COUNT = {"blocked": 0, "warned": 0, "checked": 0}


def _canon_amount(raw: str) -> str:
    """`8,000,001.11` / `8000001.11` → `8000001.11`（两位小数，去掉千分位）。"""
    try:
        return f"{float(str(raw).replace(',', '')):.2f}"
    except (TypeError, ValueError):
        return ""


def all_fingerprints(force: bool = False) -> dict[str, set[int]]:
    """库里「金额/手机号」→ 拥有该值的合同主键集合（60 秒缓存）。

    为什么按主键收：判定是「这个值只属于我看不见的合同」，可见集合本身就是主键集合。
    只收合同表（amount 系列列 + extra 里的电话）；节点/动作的金额是合同金额的拆分，
    收了反而会把「自己合同的节点金额」误判成别人的。
    """
    global _ALL_VALUES, _VAL_AT
    now = time.time()
    with _LOCK:
        if not force and _ALL_VALUES and now - _VAL_AT < 60:
            return _ALL_VALUES
        vals: dict[str, set[int]] = {}
        try:
            import repo_db
            _cols = ("amount", "amount_all", "amount_cy", "paid_amount", "amount_orig",
                     "unpaid_by_contract", "unpaid_by_invest")
            rows = repo_db.db.rows("SELECT id, " + ", ".join(_cols) + ", extra FROM contract")
            for r in rows:
                try:
                    rid = int(r.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if not rid:
                    continue
                for _c in _cols:
                    v = r.get(_c)
                    if v is None:
                        continue
                    try:
                        num = float(v)
                    except (TypeError, ValueError):
                        continue
                    # 少于 6 位整数（<10 万）不收：小数位太常见，收了全是误报
                    if abs(num) < 100000:
                        continue
                    vals.setdefault(f"{num:.2f}", set()).add(rid)
                for m in _PHONE_RE.finditer(str(r.get("extra") or "")):
                    vals.setdefault(m.group(1), set()).add(rid)
        except Exception:
            pass
        _ALL_VALUES = vals
        _VAL_AT = now
        return vals


def all_contract_ids(force: bool = False) -> set[str]:
    """库里全部合同编号（60 秒缓存）。用于判定「这是一个真实存在的编号」。"""
    global _ALL_IDS, _ALL_AT
    now = time.time()
    with _LOCK:
        if not force and _ALL_IDS and now - _ALL_AT < 60:
            return _ALL_IDS
        ids: set[str] = set()
        try:
            import repo_db
            for r in repo_db.db.rows("SELECT contract_id FROM contract"):
                v = str(r.get("contract_id") or "").strip()
                if v:
                    ids.add(v)
        except Exception:
            pass
        _ALL_IDS = ids
        _ALL_AT = now
        return ids


def candidates(text: str) -> set[str]:
    """从文本里抠出所有「看起来像合同编号」的串。"""
    return {m.group(0) for m in _ID_RE.finditer(text or "")}


# ---------------------------------------------------------------- 按行判（2026-11-23）
# 用户口径（11-23）：金额、手机号也要拦住，不能只拦住合同编号。
# 做法不是给金额/手机号做指纹拦截 —— 那样误报压不住（合计、四舍五入、恰好相等都会撞），
# 一误报就把正常页面变成错误页。**改成按行判**：响应里只要出现「我看不见的那条合同」
# 的标识（编号或主键），整份响应就拦下。行出不去，行上的金额、手机号自然出不去。
_CID_KEYS = ("contract_id", "contractId", "cid", "contract_no", "合同编号")
_REF_KEYS = ("contract_ref", "contractRef", "contract_pk")


def all_contract_pks(force: bool = False) -> set[int]:
    """库里全部合同**主键**（60 秒缓存）。只用于「这个主键是不是真合同」。"""
    global _ALL_PKS, _PK_AT
    now = time.time()
    with _LOCK:
        if not force and _ALL_PKS and now - _PK_AT < 60:
            return _ALL_PKS
        pks: set[int] = set()
        try:
            import repo_db
            for r in repo_db.db.rows("SELECT id FROM contract"):
                try:
                    v = int(r.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if v:
                    pks.add(v)
        except Exception:
            pass
        _ALL_PKS = pks
        _PK_AT = now
        return pks


def _walk_dicts(obj, depth: int = 0):
    """递归产出 JSON 里的所有 dict（限深，防超长嵌套拖时间）。"""
    if depth > 12:
        return
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_dicts(v, depth + 1)


def _row_cid(d: dict) -> str:
    for k in _CID_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _row_ref(d: dict) -> int:
    for k in _REF_KEYS:
        try:
            v = int(d.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v:
            return v
    return 0


def leaked_rows(text: str, visible_ids: set[str] | None,
                visible_refs: set[int] | None) -> list[str]:
    """响应里「看不见的合同行」的标识清单（空＝没漏）。

    只判**自己声明了合同归属**的对象（带 contract_id / contract_ref 这类键），
    不做全文猜数字 —— 所以 `{"id": 12, "total": 800000.00}` 这种不带合同归属的
    聚合行不会被误判（金额合计、统计 KPI 都是这种形状）。

    两处存在性校验，防误报：
      · 编号必须在库里真实存在（`all_contract_ids`）；
      · 主键必须在库里真实存在（`all_contract_pks`）——
        合同删了但动作流水还挂着旧 ref，不能因此把整页拦掉。
    """
    if not text:
        return []
    if visible_ids is None and visible_refs is None:
        return []
    try:
        data = json.loads(text)
    except Exception:
        return []
    if not isinstance(data, (dict, list)):
        return []
    known_ids = all_contract_ids() if visible_ids is not None else set()
    known_pks = all_contract_pks() if visible_refs is not None else set()
    out: list[str] = []
    for d in _walk_dicts(data):
        cid = _row_cid(d)
        if cid and visible_ids is not None and cid in known_ids \
                and cid not in visible_ids:
            out.append(f"编号 {cid}")
            if len(out) >= 20:
                break
            continue
        ref = _row_ref(d)
        if ref and visible_refs is not None and ref in known_pks \
                and ref not in visible_refs:
            out.append(f"合同主键 {ref}")
            if len(out) >= 20:
                break
    return out


def _xlsx_text(raw: bytes) -> str:
    """xlsx/zip：把内部 XML 拼起来（sharedStrings + sheet 都在里面）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            parts = []
            for n in z.namelist():
                if n.endswith(".xml") or n.endswith(".rels"):
                    parts.append(z.read(n).decode("utf-8", "ignore"))
            return "\n".join(parts)
    except Exception:
        return ""


def text_of(raw: bytes, ctype: str) -> str:
    """把响应体转成可扫描文本；二进制且不是 xlsx 的返回空串（不扫）。"""
    ct = (ctype or "").lower()
    if "json" in ct or "text" in ct or "xml" in ct:
        return raw.decode("utf-8", "ignore")
    if raw[:2] == b"PK":                     # xlsx / zip
        return _xlsx_text(raw)
    return ""


def leaked_ids(text: str, visible: set[str] | None) -> list[str]:
    """命中＝库里真实存在的编号 ∩ 不在可见集合里。visible=None 表示全可见（不判）。"""
    if visible is None or not text:
        return []
    known = all_contract_ids()
    if not known:
        return []
    hit = (candidates(text) & known) - visible
    return sorted(hit)


def leaked_values(text: str, visible: set[int] | None) -> list[str]:
    """响应体里出现的「**只属于别人合同**的高精度金额 / 手机号」。

    `visible` 是可见合同**主键**集合（server._visible_refs()），None ＝ 全可见不判。
    判据刻意收紧：一个值只有当「拥有它的合同全部不可见」时才算命中 ——
    两个合同金额恰好相同、其中一个自己看得见，就不报（否则天天误报）。

    这一类**只记账不拦人**（见 server._leak_check）：金额是纯数字，规则再严也有主见，
    先跑日志看误报率，确认干净了再谈升 block。
    """
    if visible is None or not text:
        return []
    fp = all_fingerprints()
    if not fp:
        return []
    cand: set[str] = set()
    for m in _AMT_RE.finditer(text):
        v = _canon_amount(m.group(0))
        if v:
            cand.add(v)
    for m in _PHONE_RE.finditer(text):
        cand.add(m.group(1))
    hit = []
    for v in cand:
        owners = fp.get(v)
        if owners and not (owners & visible):
            hit.append(v)
    return sorted(hit)[:20]


def record(*, path: str, role: str, user: str, ids: list[str], mode: str,
           kind: str = "id") -> None:
    item = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "path": path, "role": role,
            "user": user, "ids": ids[:20], "mode": mode, "kind": kind}
    with _LOCK:
        _HITS.appendleft(item)
        _COUNT["blocked" if mode == "block" else "warned"] += 1
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:
        pass


def tick() -> None:
    with _LOCK:
        _COUNT["checked"] += 1


def recent() -> dict:
    with _LOCK:
        return {"hits": list(_HITS), "count": dict(_COUNT),
                "known_ids": len(_ALL_IDS), "known_values": len(_ALL_VALUES),
                "known_pks": len(_ALL_PKS),
                "log": str(LOG_PATH)}
