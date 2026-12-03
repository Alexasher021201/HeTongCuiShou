#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""权限矩阵：每个角色能看到什么（2026-12-03）

为什么需要
----------
6 个角色 × 70 个接口 × 数据范围。改权限、加接口、调身份，**没有任何自动化验证**，
只能人肉切角色点一遍。这个项目已经因此出过事：`/api/audit` 让 leader/zone/clerk
读到了 token 统计，`/api/audit_events` 对他们返回 200 —— 都是"换身份真请求一次"
才发现的。

判据从哪来
----------
**预期不用手写**，直接从代码里的权限声明推导：
  · `server.ROUTES_GET/POST` 的 scope 标注（每个接口声明自己属于哪一档）
  · `server._SCOPE_RULES` 的判定（哪一档角色能进）

然后实际登录 6 个角色各请求一次，比对「声明」与「实际」。
所以它验证的是：**代码有没有按自己声明的权限执行**。
声明本身对不对，得靠人看（声明是人工确认过的，改动会被 git 记录）。

用法
----
    export HTCS_SNAP_PW=...          # super 账号口令（沿用快照脚本那套）
    python tools/perm_matrix.py --provision   # 临时建 4 个测试角色（密码统一，会打印）
    python tools/perm_matrix.py               # 跑矩阵，输出不一致项
    python tools/perm_matrix.py --cleanup     # 删掉测试账号

⚠️ 测试账号名字统一 `_pt_` 前缀，方便识别与清理。**不碰任何业务数据**，只读接口。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

import server as S          # noqa: E402  读 ROUTES 与 _SCOPE_RULES
import users as U           # noqa: E402

BASE = os.environ.get("HTCS_SNAP_BASE", "http://127.0.0.1:8771")
TEST_PW = "PermTest2026!"

# 测试账号：(账号, 姓名, 角色, 企业, 片区)
TEST_USERS = [
    ("_pt_ent", "企管-权限测试", "ent_admin", "jinze", []),
    ("_pt_leader", "领导-权限测试", "leader", "jinze", []),
    ("_pt_zone", "片区-权限测试", "zone", "jinze", ["龙岗区"]),
    ("_pt_clerk", "负责人-权限测试", "clerk", "jinze", ["龙岗区"]),
]

# 矩阵采样：只读接口，覆盖四档 scope 各若干
PROBES = [
    "/api/overview", "/api/contracts?pool=ledger", "/api/alerts", "/api/notices",
    "/api/pools", "/api/drafts", "/api/kb_status", "/api/node_payments",
    "/api/users", "/api/audit_events",
    "/api/audit", "/api/leak_audit", "/api/settings",
]


def _hash(pw):
    return U.hash_password(pw)


def provision():
    made = []
    for acc, name, role, cid, zones in TEST_USERS:
        if U.find_by_account(acc):
            print(f"  已存在：{acc}")
            continue
        h, s = _hash(TEST_PW)
        U.upsert({"account": acc, "name": name, "role": role, "company_id": cid,
                  "zones": zones, "pass_hash": h, "salt": s, "status": "active"})
        made.append(acc)
        print(f"  已创建：{acc} / {role}")
    print(f"\n测试账号口令统一为：{TEST_PW}\n用完后务必 --cleanup")


def cleanup():
    for acc, *_ in TEST_USERS:
        u = U.find_by_account(acc)
        if u:
            U.delete(u["user_id"])
            print(f"  已删除：{acc}")
        else:
            print(f"  不存在：{acc}")


def _login(account, password):
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                     urllib.request.HTTPCookieProcessor(cj))
    req = urllib.request.Request(BASE + "/api/login",
                                 data=json.dumps({"account": account, "password": password}).encode(),
                                 headers={"Content-Type": "application/json"})
    with op.open(req, timeout=20) as r:
        body = json.loads(r.read())
    if not body.get("ok"):
        raise RuntimeError(f"登录失败 {account}: {body.get('error')}")
    return op, body["user"]


def _probe(op, path):
    try:
        with op.open(BASE + path, timeout=30) as r:
            r.read(200)
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return -1


def role_of_scope(scope):
    """把 scope 标注换算成「允许的角色集合」，判据与 _SCOPE_RULES 完全同源。"""
    out = set()
    for role in U.ROLES:
        try:
            if S._SCOPE_RULES.get(scope, lambda r: False)(role):
                out.add(role)
        except Exception:
            pass
    return out


def matrix():
    print("读取路由声明…")
    routes = {}
    for p, (scope, _fn) in S.ROUTES_GET.items():
        routes[p] = scope
    for p, (scope, _fn) in S.ROUTES_POST.items():
        routes.setdefault(p, scope)

    # 登录 6 个角色
    sessions = {}
    sup = os.environ.get("HTCS_SNAP_PW")
    if sup:
        for acc in ("superadmin", "superadmin1"):
            try:
                sessions["super"] = _login(acc, sup)
                break
            except Exception:
                continue
    for acc, _n, role, _c, _z in TEST_USERS:
        try:
            sessions[role] = _login(acc, TEST_PW)
        except Exception as e:
            print(f"  ⚠ {role} 未登录：{e}")

    order = [r for r in U.ROLES if r in sessions]
    print(f"已登录角色：{', '.join(order)}\n")

    hdr = f"{'接口':44s}" + "".join(f"{r:>10s}" for r in order)
    print(hdr)
    print("-" * len(hdr))
    bad = 0
    for p in PROBES:
        scope = routes.get(p.split("?")[0])
        allow = role_of_scope(scope) if scope else set()
        cells, flags = [], False
        for role in order:
            op = sessions[role][0]
            code = _probe(op, p)
            ok = code == 200
            should = role in allow
            if ok != should:
                flags = True
                cells.append(f"{code}≠{'200' if should else '403'}")
            else:
                cells.append(f"{code}")
        print(f"{p:44s}" + "".join(f"{c:>10s}" for c in cells) + ("   ← 不一致" if flags else ""))
        bad += 1 if flags else 0
    print(f"\n{'全部符合声明 ✓' if bad == 0 else f'{bad} 个接口与声明不符'}")
    return 0 if bad == 0 else 1


def main():
    ap = argparse.ArgumentParser(description="权限矩阵")
    ap.add_argument("--provision", action="store_true")
    ap.add_argument("--cleanup", action="store_true")
    a = ap.parse_args()
    if a.provision:
        return provision() or 0
    if a.cleanup:
        return cleanup() or 0
    return matrix()


if __name__ == "__main__":
    raise SystemExit(main())
