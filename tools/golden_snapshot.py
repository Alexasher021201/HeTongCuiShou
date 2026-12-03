#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""黄金快照：重构前后逐字对账（2026-12-03）

为什么需要
----------
`server.py` 已经拆了两次（api_base / api/*），第三次开始动的是**写接口**
（`api_add_nodes_batch`、`api_update_receivable` 这些）。它们出错的典型表现不是 500，
而是「少校验了一个字段 / 串了企业 / 金额算错」—— 页面看着正常，数据已经错了。
没有基线，改完只能靠肉眼比对，等于没验证。

怎么用
------
    # 1. 改代码之前，先拍基线
    export HTCS_SNAP_USER=superadmin1 HTCS_SNAP_PW=***
    python tools/golden_snapshot.py capture --label before

    # 2. 改完
    python tools/golden_snapshot.py capture --label after
    python tools/golden_snapshot.py compare before after

    # 3. 顺手看一眼数据有没有被悄悄改动
    python tools/golden_snapshot.py fingerprint --label before

覆盖范围（**故意的**）
----------------------
· GET 只读接口：全量。
· `POST /api/import_preview`：只读预演，安全。
· 写接口（`/api/contracts`、`/api/nodes_batch`、`/api/edit_row`…）：**一律不碰**。
  空参数探测看起来安全，但「新增」类接口不存在的编号反而会真的建一条 —— 不能用生产库冒险。
  拆写接口时靠：GET 快照 + 导入预演 + **人工点 3~5 个写操作**。
· `/api/patrol`、`/api/kb_rebuild`、`/api/chat`、`/api/settings/test`：会写文件 / 调外部 / 花钱，排除。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "验收" / "golden"
BASE = os.environ.get("HTCS_SNAP_BASE", "http://127.0.0.1:8771")

# 这些 key 每次请求都会变（进程启动时间、缓存时间戳），比对前替换掉。
# ⚠️ 只放**响应级**的易变字段；`created_at` / `paid_date` 这类是业务数据，绝不能进这个集合。
VOLATILE = {"started_at", "built_at", "server_time", "generated_at", "now",
            "cache_at", "latency_ms", "ms"}

# (路径, 说明) —— 只读 GET，全量
GET_CASES = [
    ("/healthz", "健康检查"),
    ("/api/pools", "池列表"),
    ("/api/companies", "企业列表"),
    ("/api/company_requests", "删企业申请"),
    ("/api/users", "账号列表"),
    ("/api/notices", "通知流"),
    ("/api/libraries", "库（已下线，应返回空）"),
    ("/api/overview", "首页 KPI"),
    ("/api/alerts", "告警"),
    ("/api/alerts?scope=all", "告警·全部"),
    ("/api/dashboard", "驾驶舱"),
    ("/api/kb_status", "知识库状态"),
    ("/api/kb_search?q=催收", "知识库检索"),
    ("/api/providers", "模型通道"),
    ("/api/audit", "操作日志统计"),
    ("/api/leak_audit", "出口泄露记录"),
    # 2026-12-03：**故意排除** /api/audit_events —— 快照自己每发一个请求就写一条审计日志，
    # 用例之间的 events[0] 必然不同（实测 t1/t2 差了 34 处）。它不是稳定的观察对象，
    # 要验它的话单独用『记录数单调递增 + 字段齐全』检查，别放进逐字比对。
    ("/api/settings", "系统设置（已脱敏）"),
    ("/api/app", "我方信息"),
    ("/api/contract_nos", "合同编号映射"),
    ("/api/contract_search?q=CY", "合同搜索"),
    ("/api/pool_contracts?pool=ledger", "润达池合同"),
    ("/api/rm_contracts?pool=main", "晨越池合同"),
    ("/api/contracts?pool=ledger", "台账·润达"),
    ("/api/contracts?pool=main", "台账·晨越"),
    ("/api/contract?id=5", "合同详情"),
    ("/api/actions?pool=ledger", "动作流水"),
    ("/api/drafts", "草稿库"),
    ("/api/drafts?contract=CY-JL-2020-002", "某合同的草稿"),
    ("/api/collection_queue?pool=ledger", "催收队列"),
    ("/api/import_fields?table=contracts", "导入可用字段"),
    ("/api/import_fields?table=receivables", "导入可用字段·节点"),
    ("/api/node_payments?contract=CY-JL-2020-002&pool=ledger", "某合同的收款明细"),
    ("/api/node_attachment?contract=CY-JL-2020-002&node=CY-JL-2020-002%235-02"
     "&name=%E5%8D%8E%E7%A1%95a%E8%B1%86%E5%94%AE%E5%90%8E%E6%9C%8D%E5%8A%A1%E6%9D%A1%E4%BE%8B.pdf&pool=ledger",
     "收款凭证 PDF（验字节数与文件头）"),
]

# 只读 POST，安全
POST_CASES = [
    ("/api/import_preview",
     {"csv": "序号,项目名称,合同编号,合同金额,已回款金额,竣工验收日,约定付款期限\n"
             "1,快照样例,TEST-SNAP-001,1200000,300000,2023-06-01,30\n"
             "2,快照样例2,,待定,,,\n",
      "file_name": "快照样例.csv", "pool": "ledger"},
     "导入预演"),
]

PROBE_CASES = [
    ("/api/contract_search?q=__SNAP_NONE__", "合同搜索·空结果"),
    ("/api/contract?id=__SNAP_NONE__", "合同详情·不存在"),
    ("/api/draft?path=__SNAP_NONE__", "读草稿·不存在"),
    ("/api/kb_search?q=__SNAP_NONE__", "知识库·空结果"),
]


def _norm(obj):
    """把易变字段替换掉，其余保持原样。数组**不排序** —— 顺序本身是业务语义（按时间倒序等）。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out[k] = "<volatile>" if k in VOLATILE else _norm(v)
        return out
    if isinstance(obj, list):
        return [_norm(x) for x in obj]
    return obj


def _login(op):
    user = os.environ.get("HTCS_SNAP_USER")
    pw = os.environ.get("HTCS_SNAP_PW")
    if not user or not pw:
        raise SystemExit("请先设置环境变量 HTCS_SNAP_USER / HTCS_SNAP_PW（不要写进命令行）")
    data = json.dumps({"account": user, "password": pw}).encode()
    req = urllib.request.Request(BASE + "/api/login", data=data,
                                 headers={"Content-Type": "application/json"})
    with op.open(req, timeout=20) as r:
        body = json.loads(r.read())
    if not body.get("ok"):
        raise SystemExit(f"登录失败：{body.get('error')}")
    print(f"登录成功：{body['user'].get('name')} / {body['user'].get('role')}")


def _call(op, method, path, payload=None):
    t0 = time.perf_counter()
    try:
        if method == "GET":
            req = urllib.request.Request(BASE + path)
        else:
            req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        with op.open(req, timeout=60) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        ctype = e.headers.get("Content-Type", "")
        status = e.code
    except Exception as e:
        return {"status": -1, "ms": int((time.perf_counter() - t0) * 1000),
                "error": f"{type(e).__name__}: {e}"}
    ms = int((time.perf_counter() - t0) * 1000)
    out = {"status": status, "ms": ms}
    if "json" in ctype:
        try:
            out["body"] = _norm(json.loads(raw.decode("utf-8")))
        except Exception:
            out["body_raw"] = raw[:400].decode("utf-8", "replace")
    elif ctype.startswith("application/pdf"):
        out["pdf_bytes"] = len(raw)
        out["pdf_magic"] = raw[:5].decode("latin-1")
    else:
        out["bytes"] = len(raw)
        out["ctype"] = ctype
    return out


def capture(label):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                     urllib.request.HTTPCookieProcessor(cj))
    _login(op)
    cases = {}
    for path, desc in GET_CASES:
        cases[f"GET {path}"] = {**_call(op, "GET", path), "desc": desc}
        print(f"  GET  {path:62s} {cases[f'GET {path}']['status']}")
    for path, payload, desc in POST_CASES:
        cases[f"POST {path}"] = {**_call(op, "POST", path, payload), "desc": desc}
        print(f"  POST {path:62s} {cases[f'POST {path}']['status']}")
    for path, desc in PROBE_CASES:
        cases[f"GET {path}"] = {**_call(op, "GET", path), "desc": desc}
    snap = {"label": label, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "base": BASE, "cases": cases}
    out = OUT_DIR / f"{label}.json"
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {out}（{len(cases)} 个用例，{out.stat().st_size/1024:.0f} KB）")


def _diff(a, b, path="", out=None, limit=40):
    out = out if out is not None else []
    if len(out) >= limit:
        return out
    if type(a) is not type(b):
        out.append(f"{path}: 类型不同 {type(a).__name__} → {type(b).__name__}")
        return out
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"{path}.{k}: 新增")
            elif k not in b:
                out.append(f"{path}.{k}: 丢失")
            else:
                _diff(a[k], b[k], f"{path}.{k}", out, limit)
            if len(out) >= limit:
                return out
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: 长度 {len(a)} → {len(b)}")
        for i in range(min(len(a), len(b))):
            _diff(a[i], b[i], f"{path}[{i}]", out, limit)
            if len(out) >= limit:
                return out
    elif a != b:
        out.append(f"{path}: {str(a)[:80]} → {str(b)[:80]}")
    return out


def compare(la, lb):
    pa, pb = OUT_DIR / f"{la}.json", OUT_DIR / f"{lb}.json"
    for p in (pa, pb):
        if not p.exists():
            raise SystemExit(f"找不到快照：{p}")
    A = json.loads(pa.read_text(encoding="utf-8"))
    B = json.loads(pb.read_text(encoding="utf-8"))
    ca, cb = A["cases"], B["cases"]
    print(f"对比 {la}({A['at']}) → {lb}({B['at']})，共 {len(ca)} 个用例\n")
    bad = 0
    for key in ca:
        if key not in cb:
            print(f"  缺失用例：{key}"); bad += 1; continue
        a, b = ca[key], cb[key]
        if a.get("status") != b.get("status"):
            print(f"  ✗ {key}: 状态 {a.get('status')} → {b.get('status')}")
            bad += 1; continue
        diffs = _diff(a.get("body"), b.get("body"), "body")
        for k in ("bytes", "pdf_bytes", "pdf_magic", "ctype", "error"):
            if a.get(k) != b.get(k):
                diffs.append(f"{k}: {a.get(k)} → {b.get(k)}")
        if diffs:
            bad += 1
            print(f"  ✗ {key}（{a.get('desc','')}）")
            for d in diffs[:6]:
                print(f"      {d}")
            if len(diffs) > 6:
                print(f"      … 还有 {len(diffs)-6} 处")
    print(f"\n{'全部一致 ✓' if bad == 0 else f'有 {bad} 个用例不一致'}")
    return 0 if bad == 0 else 1


def fingerprint(label=""):
    """只读 SQL：合同/节点/收款明细的计数与金额和。用来证明『没悄悄改数据』。"""
    try:
        import pymysql
    except ImportError:
        print("本机 Python 没有 pymysql，跳过数据指纹（用 D:/gategory 那个解释器跑）")
        return 0
    cfg = dict(host=os.environ.get("HTCS_DB_HOST", "127.0.0.1"),
               port=int(os.environ.get("HTCS_DB_PORT", "3317")),
               user=os.environ.get("HTCS_DB_USER", "htcs"),
               password=os.environ.get("HTCS_DB_PASSWORD", "htcs_app_2026"),
               database=os.environ.get("HTCS_DB_NAME", "htcs"),
               charset="utf8mb4")
    sql = {
        "contract.count": "SELECT COUNT(*) FROM contract",
        "contract.sum_amount": "SELECT IFNULL(SUM(amount),0) FROM contract",
        "node.count": "SELECT COUNT(*) FROM node",
        "node.sum_amount": "SELECT IFNULL(SUM(amount),0) FROM node",
        "node.sum_paid": "SELECT IFNULL(SUM(paid_amount),0) FROM node",
        "payment.count": "SELECT COUNT(*) FROM node_payment",
        "payment.sum_amount": "SELECT IFNULL(SUM(amount),0) FROM node_payment",
        "app_user.count": "SELECT COUNT(*) FROM app_user",
        "header_map.count": "SELECT COUNT(*) FROM header_map",
        "ext_col.count": "SELECT COUNT(*) FROM ext_col",
    }
    conn = pymysql.connect(**cfg)
    fp = {}
    try:
        with conn.cursor() as cur:
            for k, q in sql.items():
                cur.execute(q)
                v = cur.fetchone()[0]
                fp[k] = str(v)
    finally:
        conn.close()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tag = label or "fp"
    out = OUT_DIR / f"fingerprint-{tag}.json"
    out.write_text(json.dumps(fp, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(fp, ensure_ascii=False, indent=1))
    print(f"\n写入 {out}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="黄金快照")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture"); c.add_argument("--label", required=True)
    m = sub.add_parser("compare"); m.add_argument("a"); m.add_argument("b")
    f = sub.add_parser("fingerprint"); f.add_argument("--label", default="")
    args = ap.parse_args()
    if args.cmd == "capture":
        return capture(args.label) or 0
    if args.cmd == "compare":
        return compare(args.a, args.b)
    return fingerprint(args.label)


if __name__ == "__main__":
    raise SystemExit(main())
