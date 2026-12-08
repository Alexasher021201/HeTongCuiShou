#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""智能体工具自检 / 令牌签发 / 对账（2026-12-07）

为什么必须有一个这样的脚本
--------------------------
工具是路由表的**翻译**。翻译对了没，肉眼看不出来 —— 接口改名、scope 调档、
路径差一个字母，界面全都正常，只有智能体会悄悄调错口子。所以：

    1. check   ：对着 server.ROUTES_* 逐条核（工具↔路由 双向一致）
    2. issue   ：给指定账号签一枚令牌（明文只打印一次）
    3. call    ：用令牌真跑一次工具，看真实数据
    4. parity  ：同一份参数，比较「走 dispatch」与「直接调处理器」，
                 逐字相等才算通过 —— 证明 dispatch 是纯透传，没有偷偷加键、改值
    5. deny    ：负向用例（未知工具 / 参数类型错 / 令牌无效）必须被拦住

用法
----
    python tools/agent_selfcheck.py check
    python tools/agent_selfcheck.py issue --user superadmin1 --label 我的笔记本
    python tools/agent_selfcheck.py call ledger_list --args '{"page":1,"limit":3}' --token htcs_ag_xxx
    python tools/agent_selfcheck.py parity overview --args '{"scope":"all"}' --token htcs_ag_xxx
    python tools/agent_selfcheck.py deny --token htcs_ag_xxx

⚠️ 只读接口才会被 parity 真跑。写接口一律不做自动调用（会落库）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

import server                                             # noqa: E402  只为拿路由表
from agent import dispatch, identity, registry             # noqa: E402
from agent.contract import RISK_CN, RISK_READ             # noqa: E402


def _boot() -> None:
    """与 server.main() 里的接线保持一致（同一份规则表、同一个缓存清理函数）。"""
    registry.load()
    dispatch.install(scope_rules=server._SCOPE_RULES,
                     reset_caches=server._reset_request_caches)


def _json(x) -> str:
    return json.dumps(x, ensure_ascii=False, sort_keys=True, default=str)


def cmd_check(argv) -> int:
    _boot()
    errs = registry.validate(server.ROUTES_POST, server.ROUTES_GET,
                             readonly_allow=server.RO_READONLY_ALLOW,
                             login_scope=server.SCOPE_LOGIN,
                             write_scopes=(server.SCOPE_WRITE, server.SCOPE_MANAGE,
                                           server.SCOPE_SUPER))
    print("路由表：POST %d 条 / GET %d 条"
          % (len(server.ROUTES_POST), len(server.ROUTES_GET)))
    if errs:
        print("✗ 自检不通过：")
        for e in errs:
            print("   " + e)
        return 1
    print(f"✓ 工具 {len(registry.names())} 个，与路由表逐条一致")
    for s in registry.all_specs():
        print(f"   {s.name:18s} {RISK_CN.get(s.risk, s.risk):6s} {s.route[0]:4s} {s.route[1]}")
    return 0


def cmd_issue(argv) -> int:
    _boot()
    raw_user = str(getattr(argv, "user", "") or "").strip()
    if not raw_user:
        print("需要 --user（账号或 user_id）")
        return 2
    import users as U
    u = next((x for x in U.load_users()
              if raw_user in (str(x.get("user_id") or ""), str(x.get("account") or ""))), None)
    if u is None:
        print(f"找不到账号：{raw_user}")
        return 2
    import agent_tokens
    r = agent_tokens.create(u.get("user_id"), getattr(argv, "label", "") or "")
    if not r.get("ok"):
        print("签发失败：" + str(r.get("error")))
        return 1
    print(f"账号：{u.get('name')}（{u.get('account')} / {u.get('role')}）")
    print(f"令牌（只显示这一次，请立刻保存）：\n  {r['token']}")
    print(f"id：{r['id']}   撤销：UPDATE agent_token SET revoked_at=NOW() WHERE id='{r['id']}';")
    return 0


def _session_of(argv) -> dict | None:
    tok = str(getattr(argv, "token", "") or "").strip()
    if not tok:
        print("需要 --token（用 issue 子命令签发）")
        return None
    sess = identity.from_token(tok)
    if not sess:
        print("令牌无效：不存在 / 已撤销 / 账号停用 / 企业停用")
        return None
    return sess


def cmd_call(argv) -> int:
    _boot()
    sess = _session_of(argv)
    if not sess:
        return 2
    args = json.loads(getattr(argv, "args", "") or "{}")
    print(f"身份：{identity.describe(sess)}")
    r = dispatch.call(argv.tool, args, session=sess,
                      idem=str(getattr(argv, "idem", "") or ""))
    print(_json(r)[:1500])
    if isinstance(r, dict) and r.get("contracts"):
        print(f"\n行数：{len(r['contracts'])}（接口 total={r.get('total')}）")
    return 0 if (r or {}).get("ok", True) else 1


def cmd_parity(argv) -> int:
    """走 dispatch 的结果 vs 直接调处理器的结果，逐字比较。"""
    _boot()
    sess = _session_of(argv)
    if not sess:
        return 2
    spec = registry.get(argv.tool)
    if spec is None:
        print(f"没有这个工具：{argv.tool}")
        return 2
    if spec.risk != RISK_READ:
        print("只对只读工具做 parity（写接口会落库，禁止自动调用）")
        return 2
    args = json.loads(getattr(argv, "args", "") or "{}")
    from agent.schema import validate as _v
    clean, errs = _v(spec.schema, args)
    if errs:
        print("参数不合规：" + "；".join(errs))
        return 2

    import auth
    got = dispatch.call(argv.tool, args, session=sess)

    if spec.composite:
        # 组合工具没有"单个路由的逐字基准"，改按部件核：
        # 主部件（合同行）必须与「台账列表」里同一主键那一行逐字相等 ——
        # 两条路走的是同一个 api 函数，只要相等就说明拼装没偷改数据。
        m = got.get("match") or {}
        if not m:
            print(f"✗ 组合工具没有返回 match：{str(got)[:200]}")
            return 1
        lst = dispatch.call("ledger_list",
                            {"pool": m.get("pool"), "q": str(m.get("contract_id") or "")},
                            session=sess)
        row = next((c for c in (lst.get("contracts") or [])
                    if int(c.get("id") or 0) == int(m.get("ref") or 0)), None)
        a, b = _json(got.get("contract")), _json(row)
        print(f"合同行：详情 {len(a)} 字节 / 台账 {len(b)} 字节")
        if row is None or a != b:
            print("✗ 主部件与台账不一致")
            return 1
        pay, act = got.get("payments") or {}, got.get("actions") or {}
        print(f"收款明细 ok={pay.get('ok', True)} 节点组={len(pay.get('by_node') or {})} 条"
              f" / 动作 {len(act.get('actions') or [])} 条")
        print("✓ 组合工具部件一致（主行逐字相等，明细与动作均取自界面同一接口）")
        return 0

    _prev = auth.get_request_user()
    auth.set_request_user(sess)
    server._reset_request_caches()
    try:
        want = spec.handler(clean)
    finally:
        auth.set_request_user(_prev or None)
        server._reset_request_caches()

    a, b = _json(got), _json(want)
    print(f"dispatch 字节数 {len(a)} / 直调字节数 {len(b)}")
    if a == b:
        print("✓ 逐字相等（dispatch 是纯透传）")
        return 0
    print("✗ 不一致")
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            print(f"  首个差异位置 {i}：…{a[max(0,i-60):i+60]}…  vs  …{b[max(0,i-60):i+60]}…")
            break
    return 1


def cmd_deny(argv) -> int:
    """负向用例：这些东西必须被拦住，拦不住就是漏洞。"""
    _boot()
    sess = _session_of(argv)
    if not sess:
        return 2
    cases = [
        ("未知工具", dispatch.call("no_such_tool", {}, session=sess)),
        ("参数不是对象", dispatch.call("ledger_list", ["x"], session=sess)),
        ("多余参数", dispatch.call("pools", {"nope": 1}, session=sess)),
        ("必填缺失", dispatch.call("contract_detail", {}, session=sess)),
        ("类型错误", dispatch.call("ledger_list", {"page": "abc"}, session=sess)),
        ("无身份", dispatch.call("pools", {}, session={})),
    ]
    bad = 0
    for name, r in cases:
        ok = isinstance(r, dict) and r.get("ok") is False
        print(f"{'✓' if ok else '✗'} {name}：{str(r.get('error') or r)[:90]}")
        # 「类型错误」这一条要特别看一眼：page='abc' 在既有接口里会被 int() 兜成 0（不分页），
        # 校验层应当先把它挡在门外。
        if name == "类型错误" and not ok:
            bad += 1
        elif not ok:
            bad += 1
    return 0 if bad == 0 else 1


def cmd_sim(argv) -> int:
    """编排器机制测试：用假通道回放剧本，**不走网络、不花钱**。

    真的模型在这里跑不了（本机两条通道都没配），但"刹车和回头路"是纯代码逻辑，
    可以用剧本精确验证。这六条对应六种会让你很贵的失败：无限循环、重复写、
    两池重号瞎挑、上下文被 3MB 清单撑爆。
    """
    _boot()
    import agent.orchestrator as O
    import users as U

    u = next((x for x in U.load_users() if str(x.get("role")) == "super"), None)
    if u is None:
        print("需要一个超管账号来做测试")
        return 2
    sess = {"user_id": u.get("user_id"), "name": u.get("name"), "role": u.get("role"),
            "zones": list(U.zones_of(u)), "owner_key": U.owner_key_of(u),
            "company_id": str(u.get("company_id") or ""), "expires": 0}

    class FakeChannel:
        script: list = []

        def __init__(self, provider="deepseek", native=None):
            self.script = list(FakeChannel.script)
            self.mode = "native"

        def describe(self):
            return {"provider": "fake", "mode": self.mode}

        def complete(self, msgs, specs):
            return self.script.pop(0) if self.script else {
                "ok": True, "text": "（剧本用完）", "tool_calls": [],
                "provider": "fake", "mode": self.mode}

    def patch(script):
        FakeChannel.script = script
        O.Channel = FakeChannel
        O.available = lambda p: (True, "")

    def call(i, name, args):
        return {"ok": True, "text": "", "mode": "native", "provider": "fake",
                "tool_calls": [{"id": f"c{i}", "name": name, "args": args}]}

    bad = 0

    def case(label, cond, detail=""):
        nonlocal bad
        print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else f"  ← {str(detail)[:200]}"))
        if not cond:
            bad += 1

    # 1) 两步链路
    patch([call(1, "pools", {}),
           {"ok": True, "text": "你有两个池。", "mode": "native", "provider": "fake", "tool_calls": []}])
    r = O.run("我有几个池", session=sess, provider="deepseek", native=True)
    case("两步链路出最终答案", r.get("ok") and "两个池" in (r.get("text") or ""), r)
    case("trace 记录 1 次工具", len(r.get("trace") or []) == 1, r.get("trace"))
    case("steps=2", r.get("steps") == 2, r.get("steps"))

    # 2) 两池重号必须停
    patch([call(1, "contract_detail", {"contract_id": "CY-JL-2019-001"})])
    r = O.run("看下 CY-JL-2019-001", session=sess, provider="deepseek", native=True)
    case("need_pick 时停下并交候选",
         r.get("ok") is False and r.get("needs_choice") and len(r.get("candidates") or []) >= 2, r)

    # 3) 原地打转
    patch([call(1, "pools", {}), call(2, "pools", {})])
    r = O.run("池", session=sess, provider="deepseek", native=True)
    case("重复调用同一工具即刹车", r.get("ok") is False and "打转" in (r.get("error") or ""), r)

    # 4) 步数上限
    patch([call(i, "pools", {"x": i}) for i in range(20)])
    r = O.run("池", session=sess, provider="deepseek", native=True, max_steps=3)
    case("步数上限会停", r.get("ok") is False and r.get("steps") == 3, r)

    # 5) 结果裁剪
    patch([call(1, "ledger_list", {"page": 1, "limit": 500}),
           {"ok": True, "text": "共 263 份。", "mode": "native", "provider": "fake", "tool_calls": []}])
    r = O.run("有多少份", session=sess, provider="deepseek", native=True)
    case("500 行清单被裁剪后仍成功", r.get("ok") is True, r)

    # 6) 只读裁剪函数
    case("只读工具清单非空", len(registry.llm_tools(max_risk="L0")) >= 10,
         len(registry.llm_tools(max_risk="L0")))

    print(f"\n失败 {bad} 项")
    return 0 if bad == 0 else 1


def cmd_mcp(argv) -> int:
    """MCP 协议冒烟：不连宿主，直接喂 JSON-RPC 给 handle()。

    验四件事：initialize 回 serverInfo、tools/list 只给有身份的、
    tools/call 能真返回数据、没令牌时**一条工具都不给**（fail closed）。
    """
    _boot()
    from agent.adapters import mcp
    sess = _session_of(argparse.Namespace(token=getattr(argv, "token", "")))
    if not sess:
        return 2
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26"}}, session=sess)
    lst = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session=sess)
    call = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "pools", "arguments": {}}}, session=sess)
    anon = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, session={})
    bad = 0

    def case(label, cond, detail=""):
        nonlocal bad
        print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond else f"  ← {str(detail)[:160]}"))
        if not cond:
            bad += 1

    case("initialize 回 serverInfo",
         (init or {}).get("result", {}).get("serverInfo", {}).get("name") == "htcs-contracts", init)
    n = len((lst or {}).get("result", {}).get("tools") or [])
    case("tools/list 有工具", n >= 10, n)
    txt = ((call or {}).get("result", {}).get("content") or [{}])[0].get("text", "")
    case("tools/call 拿到真实数据", '"pools"' in txt, txt[:80])
    case("无令牌时工具清单为空", len((anon or {}).get("result", {}).get("tools") or []) == 0, anon)
    print(f"\n失败 {bad} 项")
    return 0 if bad == 0 else 1


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="智能体工具自检")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("check", help="工具 ↔ 路由表一致性自检")

    pi = sub.add_parser("issue", help="签发令牌")
    pi.add_argument("--user", required=True)
    pi.add_argument("--label", default="")

    pc = sub.add_parser("call", help="用令牌跑一个工具")
    pc.add_argument("tool")
    pc.add_argument("--args", default="{}")
    pc.add_argument("--token", required=True)
    pc.add_argument("--idem", default="")

    pp = sub.add_parser("parity", help="透传对账（只读工具）")
    pp.add_argument("tool")
    pp.add_argument("--args", default="{}")
    pp.add_argument("--token", required=True)

    pd = sub.add_parser("deny", help="负向用例")
    pd.add_argument("--token", required=True)

    ps = sub.add_parser("sim", help="编排器机制测试（假通道，不花钱）")

    pm = sub.add_parser("mcp", help="MCP 协议冒烟（initialize / tools/list / tools/call）")
    pm.add_argument("--token", required=True)

    a = p.parse_args(argv)
    if not getattr(a, "cmd", ""):
        a = p.parse_args(["check"] + argv)
    fn = {"check": cmd_check, "issue": cmd_issue, "call": cmd_call,
          "parity": cmd_parity, "deny": cmd_deny, "sim": cmd_sim,
          "mcp": cmd_mcp}.get(a.cmd)
    if fn is None:
        print(f"未知子命令：{a.cmd}")
        return 2
    try:
        return fn(a)
    except ModuleNotFoundError as e:
        if "pymysql" in str(e).lower():
            return _env_help("这个 Python 里没有 pymysql")
        raise
    except Exception as e:
        msg = str(e)
        if ("Can't connect" in msg or "Connection refused" in msg
                or "2003" in msg or "timed out" in msg.lower()):
            return _env_help("连不上数据库（127.0.0.1:3317）")
        raise


def _env_help(reason: str) -> int:
    """环境不对时给人话，不要甩 traceback。

    实测（2026-12-08）：用户在 WSL 里跑 `python3 tools/agent_selfcheck.py`，
    Linux 的 Python 没有 pymysql，而且数据库只绑在 **Windows 的 127.0.0.1:3317**，
    就算装上 pymysql 也连不到 —— 两层坑叠在一起，traceback 完全看不出重点。
    """
    import os
    import sys as _s
    lines = [f"✗ {reason}。", ""]
    lines.append(f"  当前解释器：{_s.executable}")
    lines.append(f"  当前平台：{_s.platform}")
    if _s.platform.startswith("linux") or str(_s.executable).startswith("/mnt/"):
        lines += ["",
                  "  你在 WSL / Linux 里跑的是另一个 Python，和本系统不是同一个环境。",
                  "  数据库只绑在 Windows 的 127.0.0.1:3317，WSL 里连不到（装 pymysql 也没用）。",
                  "",
                  "  请改用 Windows 的方式：",
                  "    ① 双击项目根目录的「签发智能体令牌.bat」（推荐）",
                  "    ② 或在 PowerShell 里：",
                  '       cd "D:\\金泽实习\\交接项目\\合同催收管理系统_v1.1"',
                  "       python tools\\agent_selfcheck.py issue --user superadmin1 --label 我的WorkBuddy"]
    else:
        lines += ["",
                  "  正确的 Python（装了 pymysql 的那个）：",
                  r"    C:\Users\13294\AppData\Local\Programs\Python\Python314\python.exe",
                  "",
                  "  也可以用项目根目录的「签发智能体令牌.bat」，它会自己找对的解释器。"]
    lines += ["", "  数据库没起来的话：先双击「启动合同管理系统.bat」，它会顺手拉起容器。"]
    print("\n".join(lines))
    return 4


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
