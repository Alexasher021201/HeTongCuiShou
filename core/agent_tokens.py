# -*- coding: utf-8 -*-
"""智能体令牌（2026-12-07）

为什么不用 Cookie 会话
----------------------
`auth.py` 的会话活在进程内存里：12 小时过期、重启即失效 —— 那是**给人用浏览器**的形态。
智能体是"长期在线的第二张脸"：用户把它配进 WorkBuddy 或外部系统，
下次开口可能是几天以后，且中间服务可能重启过。所以令牌必须落库、可撤销、能审计。

口径（与 auth.py 一致，不另立第二套）
------------------------------------
· 库里只存 `sha256(明文)`，明文只在生成时返回一次，不可恢复；
· 解析出来的 info dict **与 Cookie 会话结构逐字段相同**（由 `auth._session_of` 唯一构造），
  于是 `_visible_cids` / `_scope_of` / 所有 `api.*` 一行都不用改 ——
  "以该用户身份执行"是结构保证，不是约定；
· 每次解析都从库现读角色/片区/企业（等价于 `auth.refresh_role`）：管理员一改权限，
  智能体下一次调用就以新权限为准，不需要等令牌过期；
· 用户停用 / 企业停用 → 立即失效，判据复用 auth 的同一批函数，不复制一份。

⚠️ 这里**不做**任何"智能体专属权限"。令牌就是那个人的第二把钥匙，
   给令牌开小灶＝给越权开后门。
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time

import repo_db

PREFIX = "htcs_ag_"          # 前缀只用于人眼识别与日志检索，不参与校验
DEFAULT_TTL_DAYS = 90        # 只是个提示值：令牌不自动过期，靠撤销 + 用户停用失效
_TOUCH_EVERY = 300           # 秒：last_used_at 最多 5 分钟写一次，避免每个工具调用打一次 UPDATE

_touch_at: dict[str, float] = {}
_touch_lock = threading.Lock()


def hash_token(raw: str) -> str:
    """明文 → 落库值。唯一的散列出口，别在别处再写一遍 sha256。"""
    return hashlib.sha256(str(raw or "").strip().encode("utf-8")).hexdigest()


def _new_raw() -> str:
    return PREFIX + secrets.token_urlsafe(32)


_ENSURED = False


def _ddl() -> str:
    """从 `sql/01_schema.sql` 里取 `agent_token` 那段建表语句。

    **不在这里另写一份 DDL** —— 表结构只允许一个源（这个项目在版本号/编号上各踩过一次）。
    取法：定位 `CREATE TABLE IF NOT EXISTS agent_token`，截到下一个分号。
    """
    from api_base import ROOT
    p = ROOT / "sql" / "01_schema.sql"
    s = p.read_text(encoding="utf-8")
    i = s.find("CREATE TABLE IF NOT EXISTS agent_token")
    if i < 0:
        raise RuntimeError("sql/01_schema.sql 里找不到 agent_token 的建表语句")
    j = s.find(";", i)
    if j < 0:
        raise RuntimeError("agent_token 建表语句没有结尾分号")
    # 把紧贴在语句上方的注释一起带上无害，但保持干净：只取语句本身
    return s[i:j + 1]


def ensure_table() -> tuple[bool, str]:
    """确保 `agent_token` 表存在（幂等，进程内只做一次）。

    2026-12-08 云上真实事故：老库升级后没有这张表 → `issue` 报
    `Table 'htcs.agent_token' doesn't exist`，而发版流程只换镜像不动表。
    这条路径让"老库 + 新镜像"自己补齐，不用每次都记得手工跑迁移。
    失败不抛异常（返回原因），由调用方决定怎么提示。
    """
    global _ENSURED
    if _ENSURED:
        return True, ""
    try:
        repo_db.db.run(_ddl())
        _ENSURED = True
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def create(user_id: str, label: str = "", ttl_days: int = DEFAULT_TTL_DAYS) -> dict:
    """签发一枚令牌。返回值里的 `token` 是**明文，只此一次**。

    不做唯一性重试：32 字节随机值撞库概率可忽略，撞了 UNIQUE 会直接报错 —— 那也比静默换一个值好。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return {"ok": False, "error": "缺少 user_id"}
    _okt, _why = ensure_table()
    if not _okt:
        return {"ok": False, "error": f"缺 agent_token 表且自动建表失败（{_why}）。"
                                      f"可手工执行：python tools/agent_dbinit.py"}
    raw = _new_raw()
    tid = secrets.token_hex(8)
    try:
        repo_db.db.run(
            "INSERT INTO agent_token (id, user_id, label, token_hash) VALUES (%s, %s, %s, %s)",
            (tid, uid, str(label or "")[:64], hash_token(raw)))
    except Exception as e:
        return {"ok": False, "error": f"写入令牌失败：{type(e).__name__}: {e}"}
    return {"ok": True, "id": tid, "user_id": uid, "label": str(label or "")[:64],
            "token": raw, "ttl_days": int(ttl_days or DEFAULT_TTL_DAYS)}


def list_of(user_id: str | None = None) -> list[dict]:
    """某人（或全部）的令牌清单。**永不返回 token_hash** —— 它没有任何展示价值。"""
    sql = ("SELECT id, user_id, label, created_at, last_used_at, revoked_at FROM agent_token")
    args: tuple = ()
    uid = str(user_id or "").strip()
    if uid:
        sql += " WHERE user_id=%s"
        args = (uid,)
    sql += " ORDER BY created_at DESC"
    try:
        rows = repo_db.db.rows(sql, args)
    except Exception:
        return []
    out = []
    for r in rows:
        out.append({
            "id": str(r.get("id") or ""),
            "user_id": str(r.get("user_id") or ""),
            "label": str(r.get("label") or ""),
            "created_at": _dt(r.get("created_at")),
            "last_used_at": _dt(r.get("last_used_at")),
            "revoked": bool(r.get("revoked_at")),
        })
    return out


def revoke(token_id: str, user_id: str | None = None) -> dict:
    """撤销。带 user_id 时只允许撤自己的（前端"我的令牌"走这条）。"""
    tid = str(token_id or "").strip()
    if not tid:
        return {"ok": False, "error": "缺少令牌 id"}
    sql = "UPDATE agent_token SET revoked_at=NOW() WHERE id=%s AND revoked_at IS NULL"
    args: tuple = (tid,)
    uid = str(user_id or "").strip()
    if uid:
        sql += " AND user_id=%s"
        args = (tid, uid)
    n = repo_db.db.run(sql, args)
    if not n:
        return {"ok": False, "error": "令牌不存在或已撤销"}
    return {"ok": True, "id": tid}


def resolve(raw: str) -> dict | None:
    """明文令牌 → 会话 info（结构同 Cookie 会话）；无效一律 None。

    要**原因**请用 `resolve_ex`。这个薄封装是给鉴权主链路用的：
    那里只需要"能用/不能用"，原因不该泄漏给调用方。
    """
    return resolve_ex(raw)[0]


def resolve_ex(raw: str) -> tuple[dict | None, str]:
    """同 `resolve`，但返回 (会话, 失败原因)。

    ⚠️ 为什么需要它：原来所有异常都被吞掉，**数据库连不上也报"令牌无效"**。
    2026-12-08 实测踩过：宿主环境里少一个环境变量导致 pymysql 导入失败，
    排查方向全跑偏了。鉴权链路必须能区分"这枚令牌不对"和"后端根本没连上"。
    """
    raw = str(raw or "").strip()
    if not raw:
        return None, "没有提供令牌"
    if not raw.startswith(PREFIX):
        return None, f"格式不对（应以 {PREFIX} 开头）"
    # 老库可能还没有这张表：先补（进程内只做一次），否则会把"缺表"错报成令牌问题
    ensure_table()
    try:
        rows = repo_db.db.rows(
            "SELECT id, user_id, revoked_at FROM agent_token WHERE token_hash=%s",
            (hash_token(raw),))
    except Exception as e:
        return None, f"数据库不可用（{type(e).__name__}: {str(e)[:120]}）"
    if not rows:
        return None, "令牌不存在（可能已被删除）"
    row = rows[0]
    if row.get("revoked_at"):
        return None, "令牌已撤销"
    uid = str(row.get("user_id") or "").strip()
    if not uid:
        return None, "令牌没有归属账号"

    # 现读用户：权限/状态以 users 表为唯一事实（等价于 auth.refresh_role）
    import auth
    import users as U
    try:
        user = next((u for u in U.load_users() if str(u.get("user_id") or "") == uid), None)
    except Exception as e:
        return None, f"读取账号失败（{type(e).__name__}）"
    if user is None:
        return None, "账号已不存在"
    if str(user.get("status") or "") != U.ST_ACTIVE:
        return None, "账号已停用"
    if auth._company_disabled(user.get("company_id")):
        return None, "所属企业已停用"

    _touch(str(row.get("id") or ""))
    return auth._session_of(user, time.time() + auth.SESSION_TTL), ""


def _touch(tid: str) -> None:
    """记一次使用。节流写库：同一令牌 5 分钟内只落一次盘。"""
    if not tid:
        return
    now = time.time()
    with _touch_lock:
        last = _touch_at.get(tid, 0.0)
        if now - last < _TOUCH_EVERY:
            return
        _touch_at[tid] = now
    try:
        repo_db.db.run("UPDATE agent_token SET last_used_at=NOW() WHERE id=%s", (tid,))
    except Exception:
        pass          # 记不上使用时间不影响鉴权主链路


def _dt(v) -> str:
    try:
        return v.strftime("%Y-%m-%d %H:%M") if v is not None else ""
    except Exception:
        return str(v or "")
