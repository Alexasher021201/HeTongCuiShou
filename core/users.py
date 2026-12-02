# -*- coding: utf-8 -*-
"""用户与权限分配（2026-10-23 P3 第一步：数据层）。

为什么单独一张表
----------------
三级权限要回答两个问题：**你是谁**、**你能看哪些行**。
前者需要「账号 ↔ 身份 ↔ 片区」的对应关系，这是组织数据、不是合同数据，
所以单独放 `台账/users.csv`，不和 contracts 混在一张表里。

身份与可见范围（与 repo.visible 的口径一致）
-------------------------------------------
  hq    经营部   —— 全部数据；只有 hq 能分配权限
  zone  片区经理 —— 本片区的数据 + 自己录入的
  clerk 项目负责人     —— **只有自己录入的**（降级后的默认身份就是它）

`owner_key` 是「台账 contracts.owner 字段里存的名字」。默认取 `name`，
但允许不一样（例如姓名「张三」在台账里写成「张三（南山）」时可以对上）。

⚠️ 本模块**只负责存取**，不判断权限；（权限判断在 repo.visible / 将来的登录会话里）。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime
from pathlib import Path

USERS_FILE = "users.csv"

# 身份
ROLE_SUPER = "super"       # 超级管理员：**跨企业**全可见 + 建企业/建账号
ROLE_ADMIN_ENT = "ent_admin"  # 企业管理员：本企业最高权限（含建本企业账号），2026-11-10
ROLE_HQ = "hq"             # 经营部：本企业全部数据（不能建账号）
ROLE_LEADER = "leader"     # 领导：本企业全部数据 + 能导出，但**不能改**
ROLE_ZONE = "zone"         # 片区经理：本企业 + 本片区
ROLE_CLERK = "clerk"       # 项目负责人：本企业 + 本片区
ROLES: tuple[str, ...] = (ROLE_SUPER, ROLE_ADMIN_ENT, ROLE_HQ, ROLE_LEADER,
                          ROLE_ZONE, ROLE_CLERK)
ROLE_CN = {ROLE_SUPER: "超级管理员", ROLE_ADMIN_ENT: "企业管理员",
           ROLE_HQ: "经营部", ROLE_LEADER: "领导",
           ROLE_ZONE: "片区经理", ROLE_CLERK: "项目负责人"}
# 权限高低（用于判断"这次改动是升级还是降级"）
ROLE_RANK = {ROLE_SUPER: 5, ROLE_ADMIN_ENT: 4, ROLE_HQ: 3, ROLE_LEADER: 3,
             ROLE_ZONE: 2, ROLE_CLERK: 1}
# **跨企业**全可见：只有超管（后台作业无身份时也是全可见，见 repo.Session）
CROSS_COMPANY_ROLES = (ROLE_SUPER,)
# **本企业内**全可见：超管 / 企业管理员 / 经营部 / 领导
SEE_ALL_ROLES = (ROLE_SUPER, ROLE_ADMIN_ENT, ROLE_HQ, ROLE_LEADER)
# 只读身份：能看、能导出，**不能改**。后端所有写接口统一在这一处拦。
# 2026-11-10 用户口径：片区经理、项目负责人也并入只读 ——
#   「只能看被分配的项目，节点也能看，但不能删/改/创建」。
READ_ONLY_ROLES = (ROLE_LEADER, ROLE_ZONE, ROLE_CLERK)

# ---------------------------------------------------------------- 界面能力（2026-11-16）
# 用户 2026-11-11 口径：「权限判定的唯一真相源只在后端，前端那份只能是后端下发的副本」。
# 下面三个集合 = 前端**不该自己判断**的三处，改为随 `/api/me` 的 caps 下发：
#   · NO_DRAFTS_ROLES  → caps.drafts      = 有没有「文书工作台」这个视图
#   · NOTICE_SUPER_ROLES → caps.notice_super = 发通知时能不能勾「超级管理员」这个接收方
#   · 超管专属卡（云端模型/ima/WorkBuddy、巡检、队列重建）→ caps.super_only
# 前端只认**显式 false**；字段缺失按"有权限"处理（前端新、后端旧的兼容口径）。
NO_DRAFTS_ROLES = (ROLE_ZONE, ROLE_CLERK)
NOTICE_SUPER_ROLES = (ROLE_ADMIN_ENT, ROLE_LEADER, ROLE_SUPER)
# 能进「系统与设置」的身份 —— **只有超管**（2026-10-23 用户口径）
SYSTEM_ROLES = (ROLE_SUPER,)

# 账号状态
ST_ACTIVE = "active"        # 可用
ST_PENDING = "pending"      # 已注册、待经营部分配（此时无任何数据可见）
ST_DISABLED = "disabled"    # 停用

USER_COLS = ["user_id", "name", "account", "phone", "email", "pass_hash", "salt",
             "role", "zones", "owner_key", "status", "company_id",
             "created_at", "updated_at"]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def path_of(ledger_dir: Path | str | None = None) -> Path:
    from ledger import LEDGER_DIR
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    return d / USERS_FILE


def _write(path: Path, rows: list[dict]) -> None:
    import repo
    path.parent.mkdir(parents=True, exist_ok=True)
    repo.write_csv(path, USER_COLS, rows)


def load_users(ledger_dir: Path | str | None = None) -> list[dict]:
    p = path_of(ledger_dir)
    # 2026-11-18：账号只存 MySQL。原来这里还有一段"库里读不到就退回 users.csv"的兜底，
    # 那种兜底只会掩盖问题（库里明明没账号，却从容器里的旧文件读出一堆）——已删。
    import repo
    return repo.read_table(p, unscope=True)


def save_users(rows: list[dict], ledger_dir: Path | str | None = None) -> None:
    _write(path_of(ledger_dir), rows)


# ---------------------------------------------------------------- 内置超管
# 2026-10-28 用户口径：「清理数据后这个初始账号还是在的」——
# 系统里**一个账号都没有**时（例如清空台账后 users.csv 被删），自动重建这个超管，
# 不再走「初始化经营部管理员」页面。
# 2026-11-09 用户口径：默认账号改成 superadmin，密码换成 18 位强口令。
# 口令支持用环境变量 HTCS_ADMIN_PASSWORD 覆盖（换库/交付时可先设变量再初始化，
# 避免用代码里这个默认值）。格式要求：≥16 位，数字 + 大写 + 小写 三类齐全。
BUILTIN_ADMIN = {
    "account": "superadmin",
    "password": os.environ.get("HTCS_ADMIN_PASSWORD", "CDkAW93vLjTwbQUTDR"),
    # 2026-12-02：王凯煜已离职，换魏千翔（weiqianxiang）。
    # 这个 name 只是**新建账号时的默认显示名**，不影响库里已存在的账号。
    "name": "魏千翔",
}


def ensure_builtin_admin(ledger_dir: Path | str | None = None) -> bool:
    """没有账号时自动建内置超管。返回是否新建。

    ⚠️ 只在**账号表为空**时补建：如果管理员主动删掉了这个账号但还留着别人，
    不会把它复活（避免"删了又冒出来"）。
    """
    import secrets as _secrets
    rows = load_users(ledger_dir)
    if rows:
        return False
    h, s = hash_password(BUILTIN_ADMIN["password"])
    row = dict(user_id=_secrets.token_hex(8), name=BUILTIN_ADMIN["name"],
               account=BUILTIN_ADMIN["account"], phone="", email="",
               pass_hash=h, salt=s, role=ROLE_SUPER, zones="",
               owner_key=BUILTIN_ADMIN["name"], status=ST_ACTIVE)
    save_users([row], ledger_dir)
    return True


# ---------------------------------------------------------------- 口令
def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """口令 → (hash, salt)。用 PBKDF2-HMAC-SHA256（标准库，不引第三方）。

    迭代 20 万次：手机上登录也多花不了几十毫秒，但把爆破成本拉高几个数量级。
    """
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"),
                             bytes.fromhex(s), 200_000)
    return dk.hex(), s


def verify_password(password: str, pass_hash: str, salt: str) -> bool:
    if not pass_hash or not salt:
        return False
    try:
        calc, _ = hash_password(password, salt)
    except Exception:
        return False
    return hmac.compare_digest(calc, pass_hash)


# ---------------------------------------------------------------- 查询
def find_by_account(account: str, ledger_dir: Path | str | None = None) -> dict | None:
    a = str(account or "").strip().lower()
    if not a:
        return None
    for u in load_users(ledger_dir):
        if str(u.get("account", "")).strip().lower() == a:
            return u
    return None


def zones_of(user: dict) -> tuple[str, ...]:
    """用户的片区（多片区用 `|` 分隔）。"""
    raw = str((user or {}).get("zones", "") or "")
    return tuple(z for z in (s.strip() for s in raw.split("|")) if z)


def owner_key_of(user: dict) -> str:
    """用户在台账 `owner` 列里对应的名字（空 → 退回姓名）。"""
    u = user or {}
    return str(u.get("owner_key") or u.get("name") or "").strip()


def public_view(u: dict) -> dict:
    """给前端的用户信息：**绝不带口令散列**。"""
    role = u.get("role", ROLE_CLERK)
    return {"user_id": u.get("user_id", ""), "name": u.get("name", ""),
            "account": u.get("account", ""), "phone": u.get("phone", ""),
            "email": u.get("email", ""), "role": role,
            "role_cn": ROLE_CN.get(role, role),
            "zones": list(zones_of(u)), "owner_key": owner_key_of(u),
            "company_id": str(u.get("company_id") or ""),
            "status": u.get("status", ST_PENDING),
            "can_system": role in SYSTEM_ROLES,
            "updated_at": u.get("updated_at", "")}


def upsert(user: dict, ledger_dir: Path | str | None = None) -> dict:
    """新增或更新一个用户；返回落盘后的行（不含 hash）。

    按 `user_id` 定位（新用户由调用方生成）；找不到就用 `account` 兜底。
    **降级即减权**：把 role 从 hq/zone 改成 clerk 时，zones 一并清空 ——
    否则残留的片区会让"降级后只能看自己"这条失效。
    """
    rows = load_users(ledger_dir)
    uid = str(user.get("user_id", "") or "").strip()
    acct = str(user.get("account", "") or "").strip()
    tgt = None
    if uid:
        tgt = next((r for r in rows if str(r.get("user_id", "")) == uid), None)
    if tgt is None and acct:
        tgt = next((r for r in rows if str(r.get("account", "")).lower() == acct.lower()), None)

    role = str(user.get("role") or ROLE_CLERK)
    if role not in ROLES:
        role = ROLE_CLERK
    zones = user.get("zones")
    if isinstance(zones, (list, tuple)):
        zones = "|".join(str(z).strip() for z in zones if str(z).strip())
    zones = str(zones or "")
    # 2026-10-23 用户口径：**项目负责人与片区经理都可以配片区**
    #   · 片区经理：zones 决定"能看哪些片区"
    #   · 项目负责人：zones 只作**新建数据时的默认片区**（可见范围仍只有自己写的）
    # 超管/经营部看全部，不需要片区。
    if role in (ROLE_SUPER, ROLE_ADMIN_ENT, ROLE_HQ):
        zones = ""

    if tgt is None:
        tgt = {k: "" for k in USER_COLS}
        tgt["user_id"] = uid or secrets.token_hex(8)
        tgt["created_at"] = _now()
        rows.append(tgt)
    tgt["name"] = str(user.get("name", tgt.get("name", "")) or "").strip()
    if acct:
        tgt["account"] = acct
    for k in ("phone", "email", "owner_key", "status", "company_id"):
        if k in user and user[k] is not None:
            tgt[k] = str(user[k] or "").strip()
    # 口令散列只由 server 层算好后传进来（本模块不存明文）
    for k in ("pass_hash", "salt"):
        if user.get(k):
            tgt[k] = str(user[k])
    tgt["role"] = role
    tgt["zones"] = zones
    tgt["owner_key"] = tgt.get("owner_key") or tgt["name"]
    tgt["status"] = tgt.get("status") or ST_PENDING
    tgt["updated_at"] = _now()

    _write(path_of(ledger_dir), rows)
    return public_view(tgt)


def delete(user_id: str, ledger_dir: Path | str | None = None) -> bool:
    rows = load_users(ledger_dir)
    keep = [r for r in rows if str(r.get("user_id", "")) != str(user_id)]
    if len(keep) == len(rows):
        return False
    _write(path_of(ledger_dir), keep)
    return True
