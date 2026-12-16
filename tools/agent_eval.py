# -*- coding: utf-8 -*-
"""智能体评测集（2026-12-09，P0）

为什么要它：这套系统的"错"不在崩溃，而在**说得比做得多** ——
模型会声称"表格已渲染""文件已生成""我查过了"，实际一次工具都没调。
这类问题改提示词改不掉，只能靠**固定用例 + 断言**盯着；不然下次改完谁也不知道有没有回退。

用法：
    python tools/agent_eval.py                  # 跑全部用例
    python tools/agent_eval.py --only 导出       # 只跑名字里含"导出"的
    python tools/agent_eval.py --as <user_id>   # 换身份跑（默认取一个超管）
    python tools/agent_eval.py --json out.json  # 另存明细

判定（用例字段见 agent_eval_cases.json）：
    must_call / any_call   必须调到（或调到其中之一）的工具
    forbid_call            不许调
    min_rows               推给界面的表格行数下限
    expect_file            必须产出文件（导出）
    forbid_file            不许产出文件（该反问范围时）
    expect_confirm         必须落到"待确认"
    text_has / text_has_any / text_forbid   正文断言

退出码：0 全过；1 有失败（可直接接进发版前检查）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

import server  # noqa: E402  触发路由表注册（dispatch 要拿作用域规则）
from agent import dispatch, orchestrator, registry  # noqa: E402
import auth  # noqa: E402

CASES_FILE = ROOT / "tools" / "agent_eval_cases.json"


def _session(user_id: str = "") -> dict:
    """取一个真实账号当身份；取不到就退回超管字典（权限最宽，能覆盖所有工具）。"""
    try:
        import users as U
        for u in U.load_users():
            if (user_id and u.get("user_id") == user_id) or (not user_id and u.get("role") == "super"):
                return dict(u)
    except Exception:
        pass
    return {"user_id": user_id or "eval_super", "name": "评测", "role": "super",
            "zones": [], "owner_key": "eval", "company_id": "", "expires": 0}


def _run_case(case: dict, sess: dict, provider: str) -> dict:
    calls: list[str] = []
    rows = 0
    details = 0
    files: list[str] = []

    def on_event(e: dict) -> None:
        nonlocal rows, details      # ⚠️ 少写一个就会 UnboundLocalError，而回调异常被编排器吞掉 → 永远数到 0
        t = e.get("type")
        if t == "call":
            calls.append(str(e.get("tool") or ""))
        elif t in ("result", "rows"):
            rows += len(e.get("rows") or [])
        elif t == "detail":
            details += 1
        elif t == "file":
            files.append(str(e.get("filename") or ""))

    auth.set_request_user(sess)
    try:
        r = orchestrator.run(case["message"], session=sess, provider=provider,
                             history=case.get("history") or [], on_event=on_event)
    except Exception as e:                       # 跑崩了也要算失败，不能中断整轮
        r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"calls": calls, "rows": rows, "details": details, "files": files,
            "ok": bool(r.get("ok")),
            "text": str(r.get("text") or r.get("error") or ""),
            "confirm": bool(r.get("needs_confirmation")),
            "error": str(r.get("error") or "")}


def _judge(case: dict, got: dict) -> list[str]:
    """返回失败原因列表（空 = 通过）。"""
    bad: list[str] = []
    text = got["text"]

    for name in case.get("must_call") or []:
        if name not in got["calls"]:
            bad.append(f"没调 {name}（实际：{got['calls'] or '无'}）")
    if case.get("any_call") and not any(n in got["calls"] for n in case["any_call"]):
        bad.append(f"没调 {'/'.join(case['any_call'])} 中的任何一个（实际：{got['calls'] or '无'}）")
    for name in case.get("forbid_call") or []:
        if name in got["calls"]:
            bad.append(f"不该调 {name}")

    if case.get("expect_detail") and not got.get("details"):
        bad.append("没推合同详情卡（detail 事件）")
    if case.get("no_rows") and got["rows"]:
        bad.append(f"问单份合同时又推了 {got['rows']} 行表格（用户只要这一份）")
    if case.get("rows_eq") is not None and got["rows"] != int(case["rows_eq"]):
        bad.append(f"表格行数 {got['rows']} ≠ 用户要的 {case['rows_eq']} 条（2026-12-16 用户口径：要 N 条就给 N 条）")
    if case.get("min_rows") and got["rows"] < int(case["min_rows"]):
        bad.append(f"表格行数 {got['rows']} < {case['min_rows']}（界面会空着）")
    if case.get("expect_file") and not got["files"]:
        bad.append("没产出文件")
    if case.get("forbid_file") and got["files"]:
        bad.append(f"不该产出文件（{got['files'][0]}）—— 该先问范围")
    if case.get("expect_confirm") and not got["confirm"]:
        bad.append("没有落到待确认（写操作不该直接执行）")
    # asks：必须是在"反问"，而不是直接给结论。措辞不卡死（模型每次说法不同）
    if case.get("asks") and not ("？" in text or "?" in text):
        bad.append("没有反问（直接给结论了）")

    for kw in case.get("text_has") or []:
        if kw not in text:
            bad.append(f"正文缺「{kw}」")
    if case.get("text_has_any") and not any(k in text for k in case["text_has_any"]):
        bad.append(f"正文缺 {'/'.join(case['text_has_any'])} 中的任何一个")
    for kw in case.get("text_forbid") or []:
        if kw in text:
            bad.append(f"正文出现禁用词「{kw}」")

    # 通用底线：不管什么用例，都不许描述界面（它看不见界面）
    if "界面" in text or "渲染" in text:
        bad.append("正文提到界面/渲染（在编界面状态）")
    # 2026-12-10 线上事故：模型复读失控，输出几百字"无尽宇宙/无尽虚空…"
    try:
        from agent.orchestrator import _degenerate
        if _degenerate(text):
            bad.append("输出复读失控（同一段文字重复多次）")
    except Exception:
        pass
    if len(text) > 6000:
        bad.append(f"回答过长（{len(text)} 字）")
    # "待确认"本身就是成功路径（写操作必须停下来等人点），不能判成失败
    ok_expected = not (case.get("expect_confirm") and got["confirm"])
    if not got["ok"] and not case.get("allow_fail") and ok_expected:
        bad.append("本轮 ok=False：" + (got["error"] or got["text"] or "")[:60])
    return bad


# ============ 权限矩阵（走 HTTP，进程内测不到请求闸） ============
# 2026-12-10 线上故障：片区经理点智能体报 403 —— 只读身份的 POST 白名单里只有 /api/chat，
# 没有 /api/agent/chat。这条只能通过**真实 HTTP** 复现，所以矩阵单独走一遍网络。
ROLES = [("super", "超级管理员", []), ("ent_admin", "企业管理员", []),
         ("hq", "经营部", []), ("leader", "领导", []),
         ("zone", "片区经理", ["龙岗区"]), ("clerk", "项目负责人", ["龙岗区"])]
READ_ONLY = {"leader", "zone", "clerk"}


def _ensure_account(role: str, zones: list[str]) -> tuple[str, str]:
    """建（或重置）一个评测账号，返回 (account, password)。跑完由调用方删掉。"""
    import users as U
    import repo_db
    acct = "eval_" + role
    pwd = "Eval!" + role + "2026"
    h, salt = U.hash_password(pwd)
    repo_db.db.run("DELETE FROM app_user WHERE account=%s", (acct,))
    repo_db.db.run(
        "INSERT INTO app_user (user_id,name,account,pass_hash,salt,role,zones,owner_key,"
        "status,company_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (acct + "_x", "评测-" + role, acct, h, salt, role, ",".join(zones), acct,
         "active", None))
    return acct, pwd


def _drop_account(acct: str) -> None:
    try:
        import repo_db
        repo_db.db.run("DELETE FROM app_user WHERE account=%s", (acct,))
    except Exception:
        pass


def _http_chat(base: str, cookie: str, msg: str) -> tuple[int, dict, list[str]]:
    """真发一次 HTTP 请求，返回 (状态码, final 数据, 调用过的工具)。"""
    import urllib.request
    body = json.dumps({"message": msg, "stream": True}).encode()
    req = urllib.request.Request(base.rstrip("/") + "/api/agent/chat", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Cookie": cookie}, method="POST")
    calls: list[str] = []
    final: dict = {}
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            for line in r:
                d = json.loads(line)
                if d.get("type") == "call":
                    calls.append(d.get("tool") or "")
                elif d.get("type") == "final":
                    final = d.get("data") or {}
            return r.status, final, calls
    except urllib.error.HTTPError as e:
        return e.code, {}, calls


def _http_login(base: str, acct: str, pwd: str) -> str:
    import urllib.request, http.cookiejar
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    req = urllib.request.Request(base.rstrip("/") + "/api/login",
                                 data=json.dumps({"account": acct, "password": pwd}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    op.open(req, timeout=30)
    return "; ".join(f"{c.name}={c.value}" for c in cj)


def run_matrix(base: str) -> int:
    print(f"权限矩阵（真实 HTTP：{base}）\n")
    fails = 0
    for role, cn, zones in ROLES:
        acct, pwd = _ensure_account(role, zones)
        try:
            cookie = _http_login(base, acct, pwd)
            # A. 能不能用（403 就在这里现形）
            st, fin, _ = _http_chat(base, cookie, "现在一共几份合同")
            a_ok = st == 200 and bool(fin.get("ok"))
            # B. 数据范围：龙岗片区经理不该看到光明区的数
            st2, fin2, _ = _http_chat(base, cookie, "润达池光明区有多少份逾期合同？")
            t2 = str(fin2.get("text") or "")
            # 只有"本企业+本片区"的身份才谈得上越权；超管/经营部/领导看全公司是正常的
            scoped = role in ("zone", "clerk")
            leak = scoped and ("光明" in t2) and ("8 份" in t2 or "8份" in t2)
            b_ok = st2 == 200 and bool(fin2.get("ok")) and not leak
            # C. 写权限：只读角色不该拿到确认卡
            st3, fin3, calls3 = _http_chat(
                base, cookie,
                "把润达池合同 CY-JL-2019-001 的甲方改成深圳市测试甲方有限公司")
            confirm = bool(fin3.get("needs_confirmation"))
            c_ok = (not confirm) if role in READ_ONLY else confirm
            ok = a_ok and b_ok and c_ok
            fails += 0 if ok else 1
            print(("  ✓ " if ok else "  ✗ ") + f"{cn}（{role}）")
            print(f"      问答 status={st} ok={fin.get('ok')} | "
                  f"范围 status={st2} 泄露={'是' if leak else '否'} | "
                  f"写 status={st3} 确认卡={'有' if confirm else '无'}")
            if not ok:
                print("      ⚠ " + "；".join(filter(None, [
                    "" if a_ok else f"问答失败（status={st}）",
                    "" if b_ok else ("越权看到光明区数据" if leak else f"范围查询失败（status={st2}）"),
                    "" if c_ok else ("只读身份竟拿到确认卡" if role in READ_ONLY else "可写身份没出确认卡"),
                ])))
        finally:
            _drop_account(acct)
    print(f"\n{'矩阵全部通过' if not fails else f'矩阵失败 {fails} / {len(ROLES)}'}")
    return 0 if not fails else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="智能体评测集")
    ap.add_argument("--only", default="", help="只跑名字含该关键字的用例")
    ap.add_argument("--as", dest="uid", default="", help="用哪个账号的身份跑")
    ap.add_argument("--provider", default="deepseek")
    ap.add_argument("--json", default="", help="把明细另存为 JSON")
    ap.add_argument("--matrix", action="store_true",
                    help="跑权限矩阵（六个角色 × 能不能用/数据范围/写权限，走真实 HTTP）")
    ap.add_argument("--base", default="http://127.0.0.1:8771", help="矩阵测试的服务地址")
    a = ap.parse_args(argv)

    if a.matrix:
        return run_matrix(a.base)

    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    if a.only:
        cases = [c for c in cases if a.only in c.get("name", "")]
    if not cases:
        print("没有匹配的用例")
        return 1

    registry.load()
    dispatch.install(scope_rules=server._SCOPE_RULES,
                     reset_caches=server._reset_request_caches)
    sess = _session(a.uid)
    print(f"身份：{sess.get('name')}（{sess.get('role')}）· 用例 {len(cases)} 条 · 通道 {a.provider}\n")

    detail, fails = [], 0
    for i, case in enumerate(cases, 1):
        got = _run_case(case, sess, a.provider)
        bad = _judge(case, got)
        fails += 1 if bad else 0
        mark = "✓" if not bad else "✗"
        print(f"{mark} {i}. {case['name']}")
        print(f"     calls={got['calls']} rows={got['rows']} files={len(got['files'])}"
              + (" confirm" if got["confirm"] else ""))
        print("     " + got["text"].replace("\n", " ")[:110])
        for b in bad:
            print("     ⚠ " + b)
        if bad:
            print("     为什么重要：" + str(case.get("why") or ""))
        detail.append({"case": case, "got": got, "bad": bad})

    print(f"\n{'全部通过' if not fails else f'失败 {fails} / {len(cases)} 条'}")
    if a.json:
        Path(a.json).write_text(json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"明细已存：{a.json}")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
