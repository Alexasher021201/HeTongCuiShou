# -*- coding: utf-8 -*-
"""单一事实源守卫（2026-11-27 铁律 25 的落地检查，**只读静态检查，不连库**）。

用途：发版前跑一遍，防止有人把「告警」又接回第二个源去。检查三件事：

  ① `server.py` 里 `_alerts()`（读巡检快照）只允许出现在 `api_patrol_run` 内部
     —— 那是「立即巡检」跑完回读自己刚写的结果，唯一合法例外；
  ② `run_daily_check(` 在 `server.py` 里只允许出现在 `_live_alerts` 里
     —— 别的函数直接调它就绕过了请求级缓存与身份裁剪；
  ③ `alerts_live(` 必须被三处调用：overview、`/api/alerts` 路由、AI 问答（`_chat_ledger_stats`）。

任一不满足 → 退出码 1 并打印违规行号（可直接进发版自检）。

用法：python scripts/check_single_source.py
"""
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 允许指向别的文件，仅供"这条守卫本身有效吗"的自测（默认检查真 server.py）
SERVER = Path(os.environ.get("HTCS_SINGLE_SOURCE_FILE") or (ROOT / "server.py"))


def _lines():
    return SERVER.read_text(encoding="utf-8").splitlines()


def _func_span(lines, name):
    """返回 `def name(` 到下一个同缩进 `def` 之间的行号区间（1 基，闭区间）。"""
    start = None
    for i, ln in enumerate(lines, 1):
        if re.match(r"^def\s+%s\s*\(" % re.escape(name), ln):
            start = i
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start, len(lines)):
        if re.match(r"^def\s+\w+\s*\(", lines[j]):
            end = j
            break
    return start, end


def _strip_comment(ln):
    """去掉行尾注释，避免注释里提到函数名被误判（注释里带 `_alerts()` 是故意的说明）。"""
    out, quote = [], None
    for ch in ln:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        out.append(ch)
    return "".join(out)


def _code_lines(lines):
    """逐行判断是不是**真代码**：剔除注释、跨行字符串（docstring）与 `def` 定义行本身。

    注释和 docstring 里故意会写 `_alerts()` 说明"别再这么用"，那不是调用，不能误判。
    """
    out = []
    in_doc = None            # 当前所处的三引号（''' 或 """）
    for i, ln in enumerate(lines, 1):
        s = ln.strip()
        if in_doc:
            if in_doc in s:
                in_doc = None
            out.append((i, ""))
            continue
        for q in ('"""', "'''"):
            if s.count(q) == 1:
                in_doc = q
                break
        if in_doc and s.count(in_doc) == 2:
            in_doc = None
        if s.startswith("#") or s.startswith("def "):
            out.append((i, ""))
            continue
        out.append((i, _strip_comment(ln)))
    return out


def _targets():
    """2026-12-03：server.py 已按职责拆到 api/*.py，只扫 server.py 会漏掉全部实现。
    扫描范围 = server.py + api/*.py（按文件名排序，保证输出稳定）。"""
    one = os.environ.get("HTCS_SINGLE_SOURCE_FILE")
    if one:
        return [Path(one)]
    return [ROOT / "server.py"] + sorted((ROOT / "api").glob("*.py"))


def main():
    files = _targets()
    problems = []
    calls = []                      # (文件, 行号, 行文本) —— 跨文件累计
    index = {}                      # 函数名 -> (文件, 起, 止)

    for f in files:
        if not f.exists():
            continue
        lines = f.read_text(encoding="utf-8").splitlines()
        body = _code_lines(lines)
        rel = str(f.relative_to(ROOT)).replace("\\", "/")
        for m in re.finditer(r"^def (\w+)", "\n".join(lines), re.M):
            span = _func_span(lines, m.group(1))
            if span:
                index[m.group(1)] = (f, span[0], span[1])

        # ① 快照函数只留在 api_patrol 里
        span = _func_span(lines, "api_patrol")
        for i, ln in body:
            if re.search(r"(?<![\w.])_alerts\(\)", ln):
                if not span or not (span[0] <= i <= span[1]):
                    problems.append("%s:%d 直接读巡检快照 _alerts()（数字会与实时源分叉）: %s"
                                    % (rel, i, lines[i - 1].strip()))

        # ② run_daily_check 只经 _live_alerts
        span = _func_span(lines, "_live_alerts")
        for i, ln in body:
            if "run_daily_check(" in ln and not ln.strip().startswith(("from ", "import ")):
                if not span or not (span[0] <= i <= span[1]):
                    problems.append("%s:%d 绕过 _live_alerts 直接调 run_daily_check: %s"
                                    % (rel, i, lines[i - 1].strip()))

        # ③ 累计调用（函数定义行不算）
        for i, ln in body:
            if ("alerts_live(" in ln or "alerts_dicts(" in ln) and not ln.strip().startswith(("def ", "from ", "import ")):
                calls.append((f, i, ln))

    if len(calls) < 3:
        problems.append("alerts_live/alerts_dicts 只被调用 %d 处（应 ≥3：overview / /api/alerts / AI 问答）"
                        % len(calls))

    # ④ 两个关键调用点必须真的调了出口
    for need in ("api_overview", "_chat_ledger_stats"):
        hit = index.get(need)
        if not hit:
            problems.append("找不到函数 %s（拆分后可能改名/换文件，请同步本检查）" % need)
            continue
        f, st, en = hit
        if not any(c[0] == f and st <= c[1] <= en for c in calls):
            problems.append("%s 没有调用告警唯一出口（会退回第二个源）" % need)

    # ⑤ 路由必须走出口
    ok_route = False
    for f in files:
        if not f.exists():
            continue
        for ln in f.read_text(encoding="utf-8").splitlines():
            if '"/api/alerts"' in ln and ("alerts_dicts(" in ln or "alerts_live(" in ln):
                ok_route = True
    if not ok_route:
        problems.append('/api/alerts 路由没有走唯一出口')

    if problems:
        print("单一事实源检查：不通过（%d 项）" % len(problems))
        for p in problems:
            print("  ✗ " + p)
        return 1
    print("单一事实源检查：通过（扫描 %d 个文件，出口调用 %d 处）" % (len(files), len(calls)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
