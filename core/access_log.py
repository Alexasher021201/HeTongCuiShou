# -*- coding: utf-8 -*-
"""访问日志 / 异常日志（2026-12-02）

为什么单独成模块：`server.py` 已经 1.15 万行，这里只被调用，不反向依赖任何业务代码。
为什么现在才加：`Handler.log_message` 一直是 `pass` —— 线上出问题看不到
「谁在什么时候调了什么、多慢、哪一步抛的」。三次排查靠猜
（接口通≠界面能用 / 改了没重启 / 索引是不是旧的）都是这个原因。

口径（改之前先想清楚会不会把口令写进日志）：
  · 只记 `/api/` 和页面；静态资源（js / css / vendor / favicon）跳过 ——
    一次页面加载 4 个静态请求，全记就是噪音，把真问题淹了。
  · **绝不记 Cookie、请求体、query 参数**：`/api/login` 的口令在 body 里，
    query 里有文件名和编号，没必要进磁盘。
  · 按天一个文件 `runtime/access-YYYYMMDD.log`，进程内第一次写时清理 7 天前的。
  · 写失败一律吞掉 —— 日志不能反过来影响业务。

看日志：
    tail -f runtime/access-20261202.log          # 实时
    grep SLOW   runtime/access-*.log             # 慢请求
    grep EXC    runtime/access-*.log             # 被吞掉的异常
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
KEEP_DAYS = 7
SLOW_MS = 1000                      # 超过这个数在行尾标 SLOW

_lock = threading.Lock()
_state: dict = {"day": "", "fh": None}
_cleaned = False


def _static(path: str) -> bool:
    """静态资源 / 非页面路径不记。"""
    return not (path.startswith("/api/")
                or path in ("/", "/login", "/login.html", "/index.html"))


def _cleanup() -> None:
    """删 KEEP_DAYS 天前的 access-*.log（每个进程只扫一次）。"""
    global _cleaned
    if _cleaned:
        return
    _cleaned = True
    try:
        cutoff = time.time() - KEEP_DAYS * 86400
        for p in RUNTIME.glob("access-*.log"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _handle(day: str):
    """拿当天的句柄，跨天自动换文件。"""
    if _state["day"] != day:
        try:
            if _state["fh"]:
                _state["fh"].close()
        except Exception:
            pass
        _state["fh"] = open(RUNTIME / f"access-{day}.log", "a", encoding="utf-8")
        _state["day"] = day
    return _state["fh"]


def access(handler, code: int, started: float) -> None:
    """在 `Handler._send` 的统一出口调一次。只读 handler 属性，不持有引用。"""
    try:
        raw = str(getattr(handler, "path", "") or "")
        path = raw.split("?")[0]                 # query 不进磁盘
        if _static(path):
            return
        ms = int((time.perf_counter() - started) * 1000)
        me = getattr(handler, "_login_info", None) or {}
        user = str(me.get("name") or me.get("owner_key") or "-")
        try:
            ip = str(getattr(handler, "client_address", ("-", 0))[0])
        except Exception:
            ip = "-"
        flag = " SLOW" if ms >= SLOW_MS else ""
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t"
                f"{getattr(handler, 'command', '-')}\t{path}\t{code}\t{ms}ms\t{user}\t{ip}{flag}\n")
        with _lock:
            _cleanup()
            fh = _handle(time.strftime("%Y%m%d"))
            fh.write(line)
            fh.flush()
    except Exception:
        pass


def exc(tag: str, err: BaseException | None = None) -> None:
    """异常日志。用法：`except Exception as e: ACL.exc("函数名", e)`。

    tag 固定用**函数名**，别写整句话 —— 保证能 grep、能按位置聚合。
    注意：原本 `except Exception: pass` 的地方改过来后**行为不变**（仍然吞），只是多留一行痕迹。
    """
    try:
        if err is None:
            detail = "unknown"
        else:
            detail = f"{type(err).__name__}: {err}"[:300].replace("\n", " ")
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}\tEXC\t{tag}\t{detail}\n"
        with _lock:
            _cleanup()
            fh = _handle(time.strftime("%Y%m%d"))
            fh.write(line)
            fh.flush()
    except Exception:
        pass


def stats() -> dict:
    """给巡检/自检用：今天日志多大、有几条 SLOW、几条 EXC。只读。"""
    out = {"file": "", "lines": 0, "slow": 0, "exc": 0, "bytes": 0}
    try:
        p = RUNTIME / f"access-{time.strftime('%Y%m%d')}.log"
        if not p.exists():
            return out
        out["file"] = p.name
        out["bytes"] = p.stat().st_size
        with open(p, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                out["lines"] += 1
                if " SLOW" in ln:
                    out["slow"] += 1
                if "\tEXC\t" in ln:
                    out["exc"] += 1
    except Exception:
        pass
    return out
