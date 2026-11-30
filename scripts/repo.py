# -*- coding: utf-8 -*-
"""台账数据的**唯一访问入口**（2026-10-23 P1：先建门，把读写收进来）。

为什么要有这一层
----------------
原来 43 个接口各自去读 CSV / 各自写 CSV，做权限时就必须在每一处都记得加过滤条件——
漏一个接口，那个接口就漏数据，而且不会报错，事后很难发现。

这一层的目标：**所有台账读写都必须过这里**。等做三级权限时，只要在 `visible()` 里
加一条判断（`owner == 我` 或 `zone in 我管的片区`），全系统立刻生效，不需要改 43 个接口。

当前阶段（P1）的行为
-------------------
`Session` 默认是「经营部」全可见，`visible()` 恒为 True ——
**读出来的一行不差、一字不改，与改造前完全一致**。这样先证明"门"本身不改变任何行为，
下一阶段再往门上挂条件，出问题时才能分清是哪一步引入的。

存储无关
--------
本模块只暴露「按表读 / 按表写」，内部现在委托给 CSV（`ledger` 那套原子写）。
换 SQLite / Postgres 时只改这里的实现，调用方与权限逻辑都不用动。
"""
from __future__ import annotations

import csv
import threading
from dataclasses import dataclass, field
from pathlib import Path

# 「当前线程是否处在读-改-写事务里」（由 ledger.ledger_write_lock 置位）。
# 置位期间 read_table 不做权限过滤 —— 否则整表写回会删掉用户看不见的行。
_local = threading.local()


def in_write() -> bool:
    return bool(getattr(_local, "writing", False))


def begin_write() -> None:
    _local.writing = True


def end_write() -> None:
    _local.writing = False

# 台账四张表（与 ledger.CONTRACT_COLS 等一一对应）
TABLE_FILES = {
    "contracts": "contracts.csv",
    "receivables": "receivables.csv",
    "actions": "actions.csv",
    "mirror_state": "mirror_state.csv",
}

# 2026-11-06 修复（测试报告 P0-2）：角色常量**只保留 users.py 一处定义**。
# 这里原来自己抄了一份，加「领导(leader)」角色时只改了 users.py —
# 结果 users 认为领导能看全部、repo 认为不能 → 建了领导账号也看不到数据。
# 现在统一从 users 导入，以后再改角色只改一个文件。
from users import (ROLE_SUPER, ROLE_HQ, ROLE_ZONE, ROLE_CLERK,  # noqa: F401
                   ROLE_ADMIN_ENT, CROSS_COMPANY_ROLES,
                   SEE_ALL_ROLES as SEES_ALL)


@dataclass(frozen=True)
class Session:
    """当前请求的「身份」。P1 阶段只有 hq（全可见），P3 接登录后才有真实用户。"""
    user: str = ""
    role: str = ROLE_HQ
    zones: tuple[str, ...] = field(default_factory=tuple)
    company_id: str = ""          # 企业归属（2026-11-10 多企业隔离）
    # 账号稳定标识（`app_user.user_id`）。2026-11-26 加：我方信息按账号隔离要用它。
    # 不能用 `user`（那是 owner_key/姓名，改个名就换了身份），也不能用 company_id
    # （同企业同事要各存各的）。空串 = 后台作业 / 无登录上下文。
    user_id: str = ""

    def sees_all(self) -> bool:
        """是否**跨企业**可见全部数据（只有超管 / 后台作业）。

        2026-11-10 起语义收窄：原来「经营部也能看全部」在多企业下不成立 ——
        经营部只在**本企业**全可见，跨企业仍然要被拦住。
        """
        return (not self.user) or self.role in CROSS_COMPANY_ROLES

    def sees_company_all(self) -> bool:
        """本企业内是否全可见（超管 / 企业管理员 / 经营部 / 领导）。"""
        return self.sees_all() or self.role in SEES_ALL


# 系统身份：后台作业（巡检 / 队列重建 / 命令行脚本）用，全可见。
# ⚠️ 它与「未登录的用户请求」不是一回事 —— 后者在 HTTP 层就被挡住了（见 auth / server）。
SYSTEM = Session(user="", role=ROLE_HQ)
ANONYMOUS = SYSTEM       # 兼容旧名


def current_session() -> Session:
    """当前请求身份。

    2026-10-23：接登录后从 `auth` 的请求上下文取；**没有登录上下文时返回 SYSTEM**
    （后台作业 —— 巡检、催收队列重建、脚本 —— 一律全可见）。
    安全边界在 HTTP 层（未登录的请求根本进不来），这一层只负责「登录后能看哪些行」。
    """
    try:
        import auth
        u = auth.get_request_user()
    except Exception:
        u = {}
    if not u:
        return SYSTEM
    return Session(user=str(u.get("owner_key") or u.get("name") or ""),
                   role=str(u.get("role") or ROLE_CLERK),
                   zones=tuple(u.get("zones") or ()),
                   company_id=str(u.get("company_id") or ""),
                   user_id=str(u.get("user_id") or ""))


def visible(row: dict, session: Session | None = None) -> bool:
    """单行是否对当前身份可见。

      hq    经营部   → 全部
      zone  片区经理 → 本片区（zone ∈ 授权片区）**或**自己录入的（owner == 我）
      clerk 监理     → **只有自己录入的**（降级后的默认形态）

    没有责任人（owner 为空）的行，只有经营部能看到 —— 这是刻意的：
    「说不清是谁的」不该随手给某个监理看。
    """
    s = session or current_session()
    if s.sees_all():
        return True
    # 2026-11-10 多企业隔离：**先判企业，再判片区**。
    # 2026-11-21 修：行的 company_id 为空（历史/异常数据）时，原来放行给本企业规则，
    # 导致「空归属行对所有企业可见」。现在空归属行**只对无企业归属的账号（超管/system）可见**，
    # 有企业的账号一律看不到 —— 避免靠「没人踩」而不是靠机制挡住越权。
    rc = str(row.get("company_id", "") or "").strip()
    if not rc:
        return not s.company_id          # 空归属行：无企业账号可见，有企业账号不可见
    if s.company_id and rc != s.company_id:
        return False
    if s.sees_company_all():
        return True
    # 2026-10-24 用户口径：**取消「负责人」，一律按片区**。
    # 项目负责人与片区经理都只看自己绑定片区的数据；片区为空的数据只有经营部/超管可见。
    zone = str(row.get("zone", "") or "").strip()
    if not zone:
        return False
    return zone in s.zones


# 2026-10-29 数据层迁移：读写走 MySQL（见 repo_db.py）。
# 2026-11-27：`first_lib()` 已删 —— 库概念下线，池是唯一容器，没有「第一个库」这回事。
def db_mode() -> bool:
    """是否走 MySQL —— 恒为 True（2026-11-18：CSV 模式已下线）。

    保留函数只为兼容既有调用点；不要再写 `if db_mode():` 的分支，
    那种分支的另一半永远不会执行。
    """
    return True


_DB_TABLES = ("contracts", "receivables", "actions", "users", "notices",
              "node_requests", "company_requests")


def table_path(ledger_dir: Path | str, table: str) -> Path:
    return Path(ledger_dir) / TABLE_FILES[table]


def _ref_of(row: dict) -> int:
    """行内 `contract_ref`（合同内部主键）→ int；没有/非法 → 0。

    2026-11-20：子表（node / action）一律用它定位「这一行属于哪一份合同」。
    **不能用编号**：两个池各存一份同名合同是设计（500 条里 250 组同编号），
    跨企业撞编号时按编号归户会串到别人家的合同上。
    """
    try:
        return int(str(row.get("contract_ref") or "").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _apply_scope(rows: list[dict], path: Path, unscope: bool,
                 session: Session | None) -> list[dict]:
    """行级权限过滤 —— 唯一的一道行级门（所有读表都过这里）。

    口径：写锁内不过滤；辅助表不过滤；子表（节点/动作）跟随其合同的可见性。
    2026-11-20 修：子表原来按**合同编号**归户，跨企业撞编号即越权（A 企业的片区经理
    能看到 B 企业同编号合同下的动作流水/节点）。现在按 `contract_ref`（合同主键）判，
    只有确实没有 ref 的老行才回落到编号。
    """
    s = session or current_session()
    if unscope or in_write() or s.sees_all():
        return rows
    if path.stem not in TABLE_FILES:
        return rows
    if path.stem in ("receivables", "actions"):
        # 2026-11-25：判据收到 `sub_visible` 一处（server._sub_visible 也调它），
        # 编号集与主键集一次算完（visible_pair），不再在这里手写两套分支。
        vis_ids, refs = visible_pair(path.parent, s)
        if refs is None:
            return rows
        return [r for r in rows if sub_visible(r, refs, vis_ids)]
    return [r for r in rows if visible(r, s)]


def read_table(ledger_dir_or_path: Path | str, table: str | None = None,
               session: Session | None = None, normalize: bool = True,
               unscope: bool = False) -> list[dict]:
    """读整张表 → dict 列表（默认按身份过滤）。

    `unscope=True`：**不做权限过滤**，返回全量。写路径必须用它——
    否则「读出可见行 → 整表写回」会把当前用户看不见的行整个删掉（2026-10-23 实测：
    片区经理加一个节点，合同表 240 行被削成 95 行）。

    ⚠️ 进入 `ledger_write_lock()` 后会自动 `unscope`（见 begin_write/end_write），
    因为写锁里做的必然是"读-改-写"，此时读全量才安全；写之前该做的权限校验是另一回事。
    """
    p = Path(ledger_dir_or_path)
    if table is None:
        table = p.stem
        path = p
    else:
        # 调用方可能传「库目录」也可能直接传「文件路径」——传文件时不能再拼一次，
        # 否则变成 contracts.csv/contracts.csv，库名解析成文件名，读出来 0 行（实测踩过）。
        path = p if p.name == TABLE_FILES.get(table) else table_path(p, table)

    # 2026-10-30 用户口径：「彻底转型 MySQL，CSV 彻底删除」。
    # 原来这里判 db_mode() 后还要落一段 CSV 读取兜底，现在直接删掉：
    # 数据只有一处（MySQL），不存在「文件还在就偷偷读文件」的分支。
    if table in _DB_TABLES:
        import repo_db
        rows_db = repo_db.read(path, table)
        return _apply_scope(rows_db, path, unscope, session)

    return []


def _visible_rows(ledger_dir: Path | str, session: Session | None) -> tuple[list[dict], Session]:
    """全量合同行 + 当前身份 —— 可见判定的**唯一取数口**（编号集合与主键集合同源）。"""
    p = Path(ledger_dir) / TABLE_FILES["contracts"]
    # 库模式下这个文件永远不存在 —— 原来靠 exists() 拦，会让「片区可见合同集合」恒为空，
    # 连带节点/动作子表也全被过滤掉（2026-10-30 实测：节点 CRUD 全面失效）。
    return read_table(p, unscope=True), (session or current_session())


def _row_id(row: dict) -> int:
    try:
        return int(str(row.get("id") or "").strip() or 0)
    except (TypeError, ValueError):
        return 0


def visible_refs(ledger_dir: Path | str, session: Session | None = None) -> set[int] | None:
    """当前身份能看到的合同**主键**（`contract.id`）集合；跨企业全可见返回 None。

    只给**子表裁剪**用：node / action 是用 `contract_ref = contract.id` 关联的，
    必须按主键归户。与 `visible_contract_ids` 同一套判据（同一份行、同一个 `visible()`），
    区别只是收集 id 而不是编号 —— 编号在两池/跨企业会重复，不能当归户依据。
    """
    rows, s = _visible_rows(ledger_dir, session)
    if s.sees_all():
        return None
    out: set[int] = set()
    for r in rows:
        if not visible(r, s):
            continue
        rid = _row_id(r)
        if rid:
            out.add(rid)
    return out


def visible_contract_ids(ledger_dir: Path | str, session: Session | None = None) -> set[str]:
    """当前身份能看到的合同**编号**集合（按编号打开的旧接口 / 附件目录名要用）。

    ⚠️ 它**不能**用来裁子表行：编号在两池、跨企业都会重复（500 条里 250 组）。
    子表一律用 `visible_refs()`。
    """
    rows, s = _visible_rows(ledger_dir, session)
    if s.sees_all():
        return {str(r.get("contract_id", "")) for r in rows}
    return {str(r.get("contract_id", "")) for r in rows if visible(r, s)}


def visible_pair(ledger_dir: Path | str,
                 session: Session | None = None) -> tuple[set[str] | None, set[int] | None]:
    """一次算出（可见编号集, 可见主键集）；跨企业全可见返回 `(None, None)`。

    全系统只此一处「把可见名单算出来」的实现（2026-11-25 收口）。此前
    `server._vis_pair()` 为「不读表的接口」（附件、告警文本、按编号打开）另写了一遍
    「先判企业再判片区」，两份靠注释约定必须一致 —— 实际上已经分叉：空 `company_id` 行
    这里拒、那边放行。现在那边调这个函数，判据只剩 `visible()` 一份。
    """
    rows, s = _visible_rows(ledger_dir, session)
    if s.sees_all():
        return None, None
    ids: set[str] = set()
    refs: set[int] = set()
    for r in rows:
        if not visible(r, s):
            continue
        ids.add(str(r.get("contract_id", "")))
        rid = _row_id(r)
        if rid:
            refs.add(rid)
    return ids, refs


def sub_visible(row, refs: set[int] | None, vis: set[str] | None) -> bool:
    """子表行（node / action）是否可见 —— **全系统唯一判据**。

    `row` 可以是 dict，也可以是 `ReceivableNode` / `ActionRecord` 对象
    （两边字段名一样：`contract_ref` / `contract_id`）。

    判据：有 `contract_ref`（= `contract.id`）就按主键判；没有 ref 的老行才回落编号。
    编号在两池/跨企业会重复，拿它主体归户就是越权入口（2026-11-20 实测）。
    """
    if isinstance(row, dict):
        raw_ref = row.get("contract_ref")
        cid = row.get("contract_id")
    else:
        raw_ref = getattr(row, "contract_ref", 0)
        cid = getattr(row, "contract_id", "")
    try:
        rid = int(str(raw_ref or "").strip() or 0)
    except (TypeError, ValueError):
        rid = 0
    if rid and refs is not None:
        return rid in refs
    return str(cid or "") in (vis or ())


def write_table(ledger_dir_or_path: Path | str, table: str | None,
                header: list[str], rows, session: Session | None = None) -> None:
    """写整张表（委托给 `ledger.write_csv_atomic`，原子写语义不变）。

    写操作同样过这道门：将来做权限时，越权的行在写之前就该被拒绝，
    而不是等写进库里再靠前端不显示。
    """
    p = Path(ledger_dir_or_path)
    path = p if table is None else table_path(p, table)
    write_csv(path, header, rows, session)


def write_csv(path: Path | str, header: list[str], rows,
              session: Session | None = None,
              replace_scope: dict | None = None) -> None:
    """按 CSV 路径写整表 —— 与原 `ledger.write_csv_atomic(path, header, rows)` **签名一致**，
    调用点只需换个名字就能把写入收进门（2026-10-23 P1）。

    语义、原子性（临时文件 + fsync + os.replace）完全沿用 ledger 那套，不重写。
    """
    path = Path(path)
    if path.stem in _DB_TABLES:
        import repo_db
        # replace_scope：声明"本次写回替换哪个范围"，由存储层统一做差集删除。
        #   {"lib": True}             → 该库范围（11-06 护栏：本次行数 ≥ 库内现有行数才删）
        #   {"contract_refs": [id]}   → 这些合同范围（keep 为空即清空它们的节点）
        # 不声明就只 UPSERT 不删（"补空表头"这类空写入才不会误清库）。
        # 2026-11-13 实测的坑：节点全删时 keep 为空，旧代码 `if keep:` 直接跳过 DELETE，
        # 接口返回 removed 两条、库里还在。
        repo_db.write(path, path.stem, list(rows), replace_scope=replace_scope)
        return
    # 非业务表（极少见）不再落 CSV —— 走库没建表就是明确的 bug，让它报出来
    raise RuntimeError(f"未登记的数据表：{path.stem}（CSV 存储已下线）")
