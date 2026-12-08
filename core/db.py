# -*- coding: utf-8 -*-
"""MySQL 访问层（2026-10-29 数据层迁移）

只做三件事：连接、查询、执行。业务语义一律留在 repo.py。

数据层只有 MySQL 一种（2026-11-18：CSV 兼容模式已彻底下线，原 `HTCS_DB=csv` 开关作废——
它早就失效了：读写分支 10-30 就删了，留着只会让人以为能切回文件模式）。
连接参数：HTCS_DB_HOST / HTCS_DB_PORT / HTCS_DB_USER / HTCS_DB_PASSWORD / HTCS_DB_NAME
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

_local = threading.local()

# 表 → 业务键（用于定位一行）

def enabled() -> bool:
    """数据层固定走 MySQL（唯一实现）。

    保留这个函数只是为了兼容既有调用点；它不再读任何环境变量。
    2026-11-18 之前这里判 `HTCS_DB=csv`，但那种模式下的读写代码 10-30 就已删除，
    生产环境里有人误设就会拿到一个"看起来能跑、其实全空"的系统，故彻底去掉开关。
    """
    return True


def require() -> None:
    """启动自检：走库模式但连不上 → 直接抛错，不要带着假象跑起来。"""
    try:
        c = _connect()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            c.close()
    except Exception as e:
        raise RuntimeError(
            "数据库连不上，服务已停止启动（不再静默回落 CSV）。\n"
            f"  连接配置：{cfg()['host']}:{cfg()['port']} 库={cfg()['database']} 用户={cfg()['user']}\n"
            f"  原因：{type(e).__name__}: {e}"
        ) from e


_BAT_ENV_LOADED = False


def _load_bat_env() -> None:
    """本地直跑兜底：没有 HTCS_DB_* 环境变量时，从启动脚本里补。

    环境变量优先（容器里只有它，且没有 .bat 文件，直接跳过）。
    不补的话本地 `python core/xxx.py` 会落到默认 3306，报
    「目标计算机积极拒绝」——看起来像数据库挂了，其实是端口没读到。
    2026-11-27 实测：有脚本就因为这个本地完全跑不起来（连到 3306，
    报「积极拒绝」，看着像库挂了）。收口到这里，任何脚本 import db 都自动受益。
    """
    global _BAT_ENV_LOADED
    if _BAT_ENV_LOADED:
        return
    _BAT_ENV_LOADED = True
    if os.environ.get("HTCS_DB_PASSWORD"):
        return
    import re
    from pathlib import Path
    bat = Path(__file__).resolve().parent.parent / "启动合同管理系统.bat"
    if not bat.exists():
        return
    try:
        raw = bat.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    for m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", raw, re.M):
        os.environ.setdefault(m.group(1), m.group(2).strip())


def cfg() -> dict:
    _load_bat_env()
    return {
        "host": os.environ.get("HTCS_DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("HTCS_DB_PORT", "3306")),
        "user": os.environ.get("HTCS_DB_USER", "htcs"),
        "password": os.environ.get("HTCS_DB_PASSWORD", ""),
        "database": os.environ.get("HTCS_DB_NAME", "htcs"),
        "charset": "utf8mb4",
        "autocommit": True,
        "cursorclass": None,          # 运行时再设，避免顶层 import 失败
    }


def _import_pymysql():
    """导入 pymysql；用户级安装（`pip install --user`）在极简环境下要手动补路径。

    2026-12-08 实测：宿主（WorkBuddy）拉起 MCP 子进程时给的环境变量可能不含
    USERPROFILE / APPDATA，Python 于是**不加载用户级 site-packages**，
    `import pymysql` 直接 ModuleNotFoundError —— 表象是"令牌无效 / MCP 起不来"，
    而同一个解释器在终端里跑得好好的。这里按 APPDATA / HOME 反推几个候选补上。

    只在**第一次**导入失败时才做这些事，正常机器零开销。
    """
    try:
        import pymysql  # noqa: F401
        return pymysql
    except ModuleNotFoundError:
        pass
    import site
    import sys as _sys
    cands: list[str] = []
    try:
        cands.append(site.getusersitepackages())
    except Exception:
        pass
    for base in (os.environ.get("APPDATA"), os.environ.get("HOME"),
                 os.environ.get("USERPROFILE")):
        if not base:
            continue
        ver = f"Python{_sys.version_info[0]}{_sys.version_info[1]}"
        cands += [os.path.join(base, "Python", ver, "site-packages"),
                  os.path.join(base, "AppData", "Roaming", "Python", ver, "site-packages")]
    for p in cands:
        if p and os.path.isdir(p) and p not in _sys.path:
            _sys.path.append(p)
    import pymysql  # noqa: F401  再试一次；还失败就让异常照常抛出去
    return pymysql


def _connect():
    pymysql = _import_pymysql()
    c = cfg()
    c["cursorclass"] = pymysql.cursors.DictCursor
    return pymysql.connect(**c)


def conn():
    """本线程连接（断线自动重连一次）。"""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _connect()
        _local.conn = c
    else:
        try:
            c.ping(reconnect=True)
        except Exception:
            try:
                c.close()
            except Exception:
                pass
            c = _connect()
            _local.conn = c
    return c


def close() -> None:
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
        _local.conn = None


def rows(sql: str, args=None) -> list[dict]:
    with conn().cursor() as cur:
        cur.execute(sql, args or ())
        return list(cur.fetchall())


def scalar(sql: str, args=None, default=None):
    r = rows(sql, args)
    if not r:
        return default
    return list(r[0].values())[0]


def run(sql: str, args=None) -> int:
    with conn().cursor() as cur:
        cur.execute(sql, args or ())
        return cur.rowcount


@contextmanager
def tx():
    """事务：进出都显式 commit/rollback。"""
    c = conn()
    old = c.get_autocommit()
    c.autocommit(False)
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.autocommit(old)


def num(v) -> str:
    """数据库数值 → CSV 口径字符串（空 → ""）"""
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return f"{v:.2f}"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def d(v) -> str:
    """date/datetime → 'YYYY-MM-DD'（空 → ""）"""
    if v is None:
        return ""
    return v.strftime("%Y-%m-%d")
