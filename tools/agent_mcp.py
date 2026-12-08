#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""MCP stdio 入口（2026-12-08）

宿主（WorkBuddy / Claude Desktop / 任何支持 MCP 的客户端）通过 stdio 启动本脚本，
一条连接 = 一个人的身份（令牌来自环境变量，**每人配自己那条**）。

配置示例（Windows，写进宿主配置）：
    {
      "mcpServers": {
        "htcs-contracts": {
          "command": "C:\\\\...\\\\python.exe",
          "args": ["D:\\\\...\\\\tools\\\\agent_mcp.py"],
          "env": { "HTCS_AGENT_TOKEN": "htcs_ag_xxx" }
        }
      }
    }

令牌从哪来：双击「签发智能体令牌.bat」，或在 PowerShell 里跑
    python tools\\agent_selfcheck.py issue --user <账号> --label 我的WorkBuddy

⚠️ stdout 只能出现 JSON-RPC。这个脚本里**任何 print 都会毁掉连接**，
   要说话一律 `sys.stderr.write`；启动诊断写 `%TEMP%\\htcs_mcp_boot.log`。

为什么要一进来就写 boot 日志（2026-12-08 踩过）
----------------------------------------------
宿主报 "MCP initialize timed out"，而我们的运行日志里**一条启动记录都没有** ——
说明进程在进入通信循环前就死了（令牌/数据库/导入任一处失败）。stderr 被宿主吃了，
看不到原因。所以在**任何重活之前**先把现场落盘，出错时把 traceback 也写进去。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _boot(msg: str) -> None:
    """启动诊断。写到 %TEMP%（不依赖项目目录权限与 cwd），失败静默。"""
    try:
        base = os.environ.get("TEMP") or os.environ.get("TMP") or str(ROOT)
        p = Path(base) / "htcs_mcp_boot.log"
        if p.exists() and p.stat().st_size > 200_000:
            p.write_text("", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\tpid={os.getpid()}\t{msg}\n")
    except Exception:
        pass


def _log(msg: str) -> None:
    sys.stderr.write(f"[htcs-mcp] {msg}\n")
    sys.stderr.flush()
    _boot(msg)


def main(argv: list[str]) -> int:
    # MCP 规定 UTF-8。Python 3.14 默认就是，但**3.10/3.11 在中文 Windows 上标准流是 cp936**，
    # 那样写出去的 JSON 宿主解不开（表象是"中文乱码/解析失败"）。所以显式钉死。
    # `line_buffering` / `write_through` 同样是硬要求：管道默认块缓冲，不逐行刷就等宿主超时。
    for _s in (sys.stdin, sys.stdout, sys.stderr):
        try:
            _kw = {"encoding": "utf-8"}
            if _s is sys.stdout:
                _kw["line_buffering"] = True
                _kw["write_through"] = True
            _s.reconfigure(**_kw)                # type: ignore[attr-defined]
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="合同催收系统 MCP server（stdio）")
    ap.add_argument("--token", default="", help="智能体令牌；缺省读环境变量 HTCS_AGENT_TOKEN")
    ap.add_argument("--check", action="store_true", help="只校验令牌与工具表，不进入循环")
    a = ap.parse_args(argv)

    tok = str(a.token or os.environ.get("HTCS_AGENT_TOKEN") or "").strip()
    _boot(f"boot py={sys.executable} cwd={os.getcwd()} "
          f"token={'yes(%d)' % len(tok) if tok else 'NO'} "
          f"env_keys={len(os.environ)} USERPROFILE={'y' if os.environ.get('USERPROFILE') else 'n'}")

    if not tok:
        _log("没有令牌：设环境变量 HTCS_AGENT_TOKEN，或加 --token。"
             "签发：双击「签发智能体令牌.bat」")
        return 2

    # 重活放到这里才开始：导入失败也能被下面的 try 记下来
    try:
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "core"))
        import server                                          # noqa: E402
        from agent import dispatch, identity, registry          # noqa: E402
        from agent.adapters.mcp import serve_stdio_bin          # noqa: E402

        sess, why = identity.from_token_ex(tok)
        if not sess:
            _log(f"令牌不能用：{why}。")
            if "数据库" in why:
                _log("这多半不是令牌的问题 —— 检查容器 htcs-db 是否在跑、"
                     "以及 HTCS_DB_*（core/db.py 会自动读「启动合同管理系统.bat」）。")
            else:
                _log("重新签发：双击「签发智能体令牌.bat」。")
            return 2

        registry.load()
        dispatch.install(scope_rules=server._SCOPE_RULES,
                         reset_caches=server._reset_request_caches)
        errs = registry.validate(server.ROUTES_POST, server.ROUTES_GET,
                                 readonly_allow=server.RO_READONLY_ALLOW,
                                 login_scope=server.SCOPE_LOGIN,
                                 write_scopes=(server.SCOPE_WRITE, server.SCOPE_MANAGE,
                                               server.SCOPE_SUPER))
        if errs:
            for e in errs:
                _log("✗ " + e)
            return 3
        _log(f"就绪：{sess.get('name')}（{sess.get('role')}），工具 {len(registry.names())} 个")
        if a.check:
            return 0

        n = serve_stdio_bin(sys.stdin.buffer, sys.stdout.buffer, session=sess)
        _log(f"连接结束，共处理 {n} 条消息")
        return 0
    except SystemExit:
        raise
    except BaseException:
        _boot("FAILED:\n" + traceback.format_exc())
        _log("启动失败，详细堆栈见 %TEMP%\\htcs_mcp_boot.log")
        raise


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
