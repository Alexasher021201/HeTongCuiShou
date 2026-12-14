# -*- coding: utf-8 -*-
"""登录会话（2026-10-23）。

设计取舍
--------
· **不开放注册**：账号由经营部在设置页创建，报给本人账号 + 初始口令。
  这样谁能进系统完全由公司控制，不用处理短信/邮箱验证码。
· 会话放**内存**（`threading.local` 无关，用带锁的全局字典）：
  进程重启后所有人需重新登录 —— 单机部署可接受，且比落盘更安全。
· Cookie 名 `htcs_sid`，`HttpOnly`（JS 读不到，防 XSS 偷 token）+ `SameSite=Lax`。
· 口令校验走 `users.verify_password()`（PBKDF2），本模块不碰散列细节。

请求上下文
----------
`set_request_user()` / `get_request_user()` 由 server 的 do_GET/do_POST 在请求开始时写入、
结束时清空；`repo.current_session()` 从这里取「现在是谁在访问」。
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass

import users as U

COOKIE_NAME = "htcs_sid"
SESSION_TTL = 12 * 3600          # 12 小时；到期需重新登录

_lock = threading.Lock()
_sessions: dict[str, dict] = {}  # token -> {user_id, name, role, zones, owner_key, expires}

# 每个请求的当前用户（由 server 写入）
_ctx = threading.local()


@dataclass
class LoginResult:
    ok: bool
    token: str = ""
    user: dict | None = None
    error: str = ""


def _now() -> float:
    return time.time()


def _company_disabled(cid) -> bool:
    """企业被停用 → 该企业账号一律不能登录/续期（2026-11-10 用户口径：能删企业、能停企业）。

    注意：超管 company_id 为空，不走这里；查不到企业（库还没建好）按"没停用"处理，
    不能让数据库抖动把所有人挡在门外。
    """
    cid = str(cid or "").strip()
    if not cid:
        return False
    try:
        import repo_db
        r = repo_db.db.rows("SELECT status FROM company WHERE id=%s", (cid,))
        return bool(r) and str(r[0].get("status") or "active") != "active"
    except Exception:
        return False


def _cleanup() -> None:
    """顺手清过期会话（每次登录/校验都会调，量小无压力）。"""
    t = _now()
    for k in [k for k, v in _sessions.items() if v.get("expires", 0) <= t]:
        _sessions.pop(k, None)


def _session_of(user: dict, expires: float) -> dict:
    """用户记录 → 会话 info。**唯一构造出口**。

    登录（`login`）、续期（`refresh_role`）、智能体令牌（`agent_tokens.resolve`）
    三处都必须走这里 —— 原来的问题是 login 和 refresh_role 各写了一份同形 dict，
    真要加字段（比如将来带部门）必然漏一处。结构一漂移，`/api/me`、
    `_visible_cids` 的缓存键、审计里的 role 就会各自看到不同的"我"。

    ⚠️ 键顺序不能动：`/api/me` 直接把它当 JSON 返回，顺序变了黄金快照就对不上。
    """
    return {"user_id": user.get("user_id", ""), "name": user.get("name", ""),
            "role": user.get("role", U.ROLE_CLERK),
            "zones": list(U.zones_of(user)),
            "owner_key": U.owner_key_of(user),
            # 多企业隔离：会话里带上企业归属，后续所有查询按它过滤
            "company_id": str(user.get("company_id") or ""),
            "expires": expires}


def login(account: str, password: str, ledger_dir=None) -> LoginResult:
    acct = str(account or "").strip()
    if not acct or not password:
        return LoginResult(False, error="请输入账号和密码")
    user = U.find_by_account(acct, ledger_dir)
    if user is None:
        return LoginResult(False, error="账号或密码不正确")
    if str(user.get("status", "")) == U.ST_DISABLED:
        return LoginResult(False, error="该账号已停用，请联系经营部管理员")
    if not U.verify_password(str(password), user.get("pass_hash", ""), user.get("salt", "")):
        return LoginResult(False, error="账号或密码不正确")
    if _company_disabled(user.get("company_id")):
        return LoginResult(False, error="所属企业已停用，请联系超级管理员")

    token = secrets.token_urlsafe(32)
    info = _session_of(user, _now() + SESSION_TTL)
    with _lock:
        _cleanup()
        _sessions[token] = info
    return LoginResult(True, token=token, user=info)


def login_user(user: dict) -> LoginResult:
    """外部认证（企业微信等）**已确认身份**后，直接建会话 —— 不校验口令。

    与 `login()` 的差别只有"密码校验"这一步，其余（停用判断、企业停用、会话结构、TTL）
    完全同一条路径，避免两套登录逻辑慢慢漂移。
    """
    if str(user.get("status", "")) == U.ST_DISABLED:
        return LoginResult(False, error="该账号已停用，请联系经营部管理员")
    if _company_disabled(user.get("company_id")):
        return LoginResult(False, error="所属企业已停用，请联系超级管理员")
    token = secrets.token_urlsafe(32)
    info = _session_of(user, _now() + SESSION_TTL)
    with _lock:
        _cleanup()
        _sessions[token] = info
    return LoginResult(True, token=token, user=info)


def logout(token: str) -> None:
    with _lock:
        _sessions.pop(token or "", None)


def resolve(token: str) -> dict | None:
    """token → 会话信息；过期/不存在返回 None。"""
    if not token:
        return None
    with _lock:
        info = _sessions.get(token)
        if not info:
            return None
        if info.get("expires", 0) <= _now():
            _sessions.pop(token, None)
            return None
        return dict(info)


def refresh_role(token: str, ledger_dir=None) -> dict | None:
    """权限被改动后，让在线的会话**立刻跟上**（否则降级要等 12 小时才生效）。

    每次请求解析会话时调用一次：从 users.csv 现读角色/片区，
    这样管理员一保存，对方下一次点击就以新权限为准。
    """
    info = resolve(token)
    if not info:
        return None
    user = next((u for u in U.load_users(ledger_dir)
                 if str(u.get("user_id", "")) == str(info.get("user_id", ""))), None)
    if user is None:
        logout(token)                       # 账号被删 → 会话直接失效
        return None
    if str(user.get("status", "")) == U.ST_DISABLED:
        logout(token)
        return None
    if _company_disabled(user.get("company_id")):
        logout(token)                       # 企业被停用 → 在线会话立刻失效
        return None
    fresh = _session_of(user, info.get("expires", _now() + SESSION_TTL))
    with _lock:
        if token in _sessions:
            _sessions[token] = fresh
    return fresh


def resolve_agent(raw: str) -> dict | None:
    """智能体令牌 → 会话 info（2026-12-07）。**第二道门，与 Cookie 门同构。**

    为什么放在这里而不是 server.py：身份解析是全系统唯一的"你是谁"入口，
    分成两处早晚会漂移（一处带 company_id、一处不带，就是跨企业越权）。
    这里只做转发，判据全在 `agent_tokens.resolve`（哈希 / 撤销 / 账号活着 / 企业没停用）。

    ⚠️ 令牌**不进** `_sessions` 内存表：令牌是长期的，内存会话是 12 小时的，
       混在一起会让「重启后令牌还能用」这件事变得不可解释。
       每次调用都现读 users 表，所以权限改动立刻生效。
    """
    try:
        import agent_tokens
        return agent_tokens.resolve(raw)
    except Exception:
        return None


def resolve_agent_ex(raw: str) -> tuple[dict | None, str]:
    """同 `resolve_agent`，但带失败原因（给 MCP 启动诊断用）。

    鉴权主链路用不带原因的版本（不向调用方泄漏"这枚令牌存在与否"）；
    本地启动的 MCP server 需要原因，否则"令牌无效"会把数据库故障也盖进去。
    """
    try:
        import agent_tokens
        return agent_tokens.resolve_ex(raw)
    except Exception as e:
        return None, f"鉴权模块异常（{type(e).__name__}: {e}）"


# ---------------------------------------------------------------- Cookie
def parse_cookie(header: str) -> dict:
    out = {}
    for part in str(header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def cookie_header(token: str, *, secure: bool = False, max_age: int = SESSION_TTL) -> str:
    bits = [f"{COOKIE_NAME}={token}", "Path=/", "HttpOnly", "SameSite=Lax",
            f"Max-Age={max_age}"]
    if secure:
        bits.append("Secure")
    return "; ".join(bits)


def clear_cookie_header() -> str:
    return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"


# ---------------------------------------------------------------- 请求上下文
def set_request_user(info: dict | None) -> None:
    _ctx.user = info or {}


def get_request_user() -> dict:
    return getattr(_ctx, "user", None) or {}


def clear_request_user() -> None:
    _ctx.user = {}


# ---------------------------------------------------------------- 初始化
def needs_setup(ledger_dir=None) -> bool:
    """一个账号都没有 → 需要先创建经营部管理员（否则谁登录都进不来）。"""
    return len(U.load_users(ledger_dir)) == 0


def create_first_admin(account: str, password: str, name: str, ledger_dir=None) -> dict:
    """首次初始化：只在**系统里一个用户都没有**时允许，避免被当成开放注册口子。"""
    if not needs_setup(ledger_dir):
        return {"ok": False, "error": "系统已有账号，不能再用初始化入口创建"}
    acct = str(account or "").strip()
    pwd = str(password or "")
    nm = str(name or "").strip() or acct
    if not acct:
        return {"ok": False, "error": "请填账号"}
    if len(pwd) < 6:
        return {"ok": False, "error": "口令至少 6 位"}
    h, s = U.hash_password(pwd)
    row = dict(user_id=secrets.token_hex(8), name=nm, account=acct, phone="", email="",
               pass_hash=h, salt=s, role=U.ROLE_SUPER, zones="", owner_key=nm,
               status=U.ST_ACTIVE)
    # upsert 只认 USER_COLS，这里直接落盘
    rows = U.load_users(ledger_dir)
    rows.append(row)
    U.save_users(rows, ledger_dir)
    return {"ok": True, "user": U.public_view(row)}
