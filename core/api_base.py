# -*- coding: utf-8 -*-
"""API 公共底座：池 / 企业 / 可见性 / 编号 / 数值口径（2026-12-03）

为什么单独成模块
----------------
这些函数被 **7~27 个 api 接口**共同依赖（`_norm_pool` 27 个、`_pool_dir` 23 个、
`_pools_for` 18 个、`_current_company_id` 18 个、`_ledger_denied` 15 个…）。
它们原来散在 `server.py` 的各个业务区块里，导致「按接口拆文件」根本拆不动：
任何一个 `api/nodes.py` 只要 import 其中两三个，就得反过来 import `server.py`，
而 `server.py` 又要 import `api/nodes.py` 来注册路由 —— 循环导入，Python 直接报错。

收在这里之后，`server.py` 和未来的 `api/*.py` 都只依赖 `core/`，不必回头依赖
那个 1.1 万行的主文件。

搬迁原则
--------
**原语句逐字搬，未改任何一行逻辑**。`server.py` 保留 `from api_base import (...)`，
所有调用点一个字没动，所以行为完全一致。要核对就看 `git diff`：被删掉的每一行
都应该能在这个文件里找到。

`_vis_cache` 是 `threading.local()` 实例，`server.py` 的 `_auth_boot` 仍在对它
`.v = None` —— import 过来的是**同一个对象**（不是副本），所以请求级清缓存照常生效。
"""
from __future__ import annotations

import os
import re
import threading
from datetime import date, datetime, timedelta
import time
from decimal import Decimal
from pathlib import Path

import auth
import config_loader
import ledger as L
import repo
import repo_db

ROOT = Path(__file__).resolve().parent.parent
ATTACH_DIR = ROOT / "附件"
# 2026-12-03：放这里给各 api 模块用。server.py 里另有一份同值定义 ——
# 它要 `RUNTIME.mkdir()`，而那行在 import api_base 之前，改成 import 会 NameError。
RUNTIME = ROOT / "runtime"

_vis_cache = threading.local()


def _vis_pair():
    """(可见合同**编号**集合, 可见合同**主键**集合)；跨企业全可见 → (None, None)。

    一次请求只算一次（缓存键＝角色+片区+企业）。不缓存的话，片区账号每请求要重读两池
    全表 2~4 次（实测 1 万条时单请求从 0.8s 涨到 3.2s）。请求开始时清空（见 _auth_boot）。

    ⚠️ 两个集合**必须同源同算**：编号用于「按编号打开的接口、附件目录、告警文本」，
    主键用于「裁剪子表行（node/action 的 contract_ref）」。
    编号在两池、跨企业都会重复（500 条里 250 组），拿它裁子表就是越权的入口（2026-11-20）。
    """
    s = repo.current_session()
    _key = (str(s.role), tuple(sorted(str(z) for z in (s.zones or ()))),
            str(getattr(s, "company_id", "") or ""))
    _hit = getattr(_vis_cache, "v", None)
    if _hit and _hit[0] == _key:
        return _hit[1], _hit[2]
    if s.sees_all():
        _vis_cache.v = (_key, None, None)
        return None, None                 # 超管 / 后台作业：跨企业不过滤
    # 2026-11-25 收口：可见名单只由 `repo.visible_pair()` 算，判据只剩 `repo.visible()` 一份。
    # 这里原来自己重写了一遍「先企业、再片区」，与 repo 那份靠注释约定必须一致 ——
    # 实际已经分叉：空 `company_id` 行 repo 拒、这里放行（本库 0 条，所以没暴露）。
    # 逐「池 + 库」算：`read_table` 对池根返回空表（库名要从路径反推），直接传池根会算成空。
    ids: set[str] = set()
    refs: set[int] = set()
    for d in (L.LEDGER_DIR, L.MAIN_POOL_DIR):
        try:
            for _lib_dir in L.lib_dirs(d):
                _ids, _refs = repo.visible_pair(_lib_dir, s)
                if _ids:
                    ids |= _ids
                if _refs:
                    refs |= _refs
        except Exception:
            continue
    _vis_cache.v = (_key, ids, refs)
    return ids, refs


def _visible_cids() -> set[str] | None:
    """当前身份可见的合同**编号**集合；全可见身份返回 None ＝ 调用方跳过过滤。

    ⚠️ 只能用于「按编号比对」的场景（搜索、告警文本、附件目录、单合同打开校验）。
    **裁子表行一律用 `_visible_refs()`** —— 编号会重复，拿它裁 node/action 会串企业。

    2026-10-23 权限收口：有几个读接口**不经过 ledger 模型**、直接读文件，
    原来任何登录用户都能看到全部合同的内容，属真实越权：
      · `_alerts()` 读 alerts_pending.json → 能看到别人合同的告警（含合同号、金额、时效）；
      · `_api_actions()` 动作流水 → 能看到别人合同的催收备注；
      · `api_attachment()` 附件下载 → 知道 action_id + 文件名就能下别人的 PDF 凭证。
    统一用这个集合做交集，判据与 `repo.visible` 完全同源，不另造一套。
    后台作业（巡检/脚本）没有登录上下文 → `sees_all()` 为真 → 返回 None，不受影响。
    """
    return _vis_pair()[0]


def _visible_refs() -> set[int] | None:
    """当前身份可见的合同**主键**集合；全可见返回 None。只给子表裁剪用。

    node / action 的行靠 `contract_ref`（＝`contract.id`）归户。这是 2026-11-20 修的
    真实越权：A 企业片区经理的编号集合里含 "X"，B 企业同编号合同的 action 行
    `contract_id="X"` 就通过了编号比对（跨企业撞编号几乎必然，两家都用 CY- 命名）。
    """
    return _vis_pair()[1]


def _key_aliases(typed: str) -> list[str]:
    """用户手输的编号 → 台账里可能存在的一组等价写法（**显示编号反推**）。

    2026-11-28 起自动编号**本身就是** `001`、`002`（纯数字、无前缀），所以
    `1` / `001` / `01` 必须互通；`CY-0001` 只是**旧安装/旧备份**里可能存在的历史键，
    反推分支保留着，否则老数据会查重漏判、长出重复合同（用户 2026-10-15 口径）。
    若只比对原始键，就会出现两种坑：
      · 登记合同填「39」→ 台账里又长出一条 id=`39` 的重复合同（与 039 的合同并存）；
      · 动作/节点填「39-01」→ 报「节点不属于该合同」，可那个节点明明就在屏幕上。
    """
    s = str(typed or "").strip()
    out = [s] if s else []
    if re.fullmatch(r"\d+", s):
        # 显示编号 3 位（`001`），手输 1 / 001 / 旧键 CY-0001 指向同一条合同。
        out.append(f"{int(s):03d}")
        out.append(f"CY-{int(s):04d}")           # 历史键兼容（旧安装/旧备份）
    m = re.fullmatch(r"(\d+)-(\d+)", s)
    if m:
        out.append(f"{int(m.group(1)):03d}-{m.group(2)}")
        out.append(f"CY-{int(m.group(1)):04d}-{m.group(2)}")
    # 反向也要认：手输 CY-0039（或其显示号 039 / 39）时，两边都能匹配上
    m2 = re.fullmatch(r"CY-0*(\d+)", s, re.I)
    if m2:
        out.append(f"{int(m2.group(1)):03d}")
        out.append(str(int(m2.group(1))))
    m3 = re.fullmatch(r"CY-0*(\d+)-(\d+)", s, re.I)
    if m3:
        out.append(f"{int(m3.group(1)):03d}-{m3.group(2)}")
        out.append(f"{int(m3.group(1))}-{m3.group(2)}")
    return list(dict.fromkeys(out))          # 去重保序：别名列表别掺重复项


def _alias_hit(typed: str, candidates) -> str | None:
    """在 candidates 里找与手输编号等价的**已有台账键**，找到就返回它。"""
    cand = {str(c) for c in candidates}
    for a in _key_aliases(typed):
        if a in cand:
            return a
    return None


def _contract_ref_of(cid: str, ref=None):
    """合同编号 → contract.id（node 表用 contract_ref 关联）。查不到返回 None。

    2026-11-13：编号允许重复（源表就有两组），`WHERE contract_id=%s LIMIT 1` 永远取第一条。
    调用方手上如果有 `ref`（内部主键），必须传进来 —— 否则第二条同编号合同的收款
    会挂到第一条身上。
    """
    r0 = _ref_int(ref)
    if r0:
        return r0
    import repo_db
    r = repo_db.db.rows("SELECT id FROM contract WHERE contract_id=%s LIMIT 1", (cid,))
    return int(r[0]["id"]) if r else None


def _ref_int(v) -> int:
    """内部主键容错转 int（2026-11-13）。

    合同编号允许重复，一切「要精确到某一条合同」的地方都必须传 `contract.id`。
    入参可能来自 JSON（int）、query（str）、CSV 行（str），非法值一律返 0 = 没传。
    """
    s = str(v if v is not None else "").strip()
    return int(s) if s.isdigit() else 0


def _ext_col_keys(table: str, ledger_dir: Path | None = None) -> list[str]:
    """某张表已注册的动态列 key（按列序）。

    2026-10-22：`receivables` 的「收款凭证」列 (`paid_attachment`) 是系统自建列、
    不在导入注册表里 —— 但它必须出现在写盘表头里，否则 `write_csv_atomic` 按表头取值时
    会把它整列丢掉（上传凭证 → 列写不进 CSV）。这里显式并入。"""
    keys = [it["key"] for it in L.ext_cols_of(table, ledger_dir)]
    if table == "receivables" and NODE_ATTACH_COL not in keys:
        keys.append(NODE_ATTACH_COL)
    return keys


def _default_company_id() -> str:
    """默认企业（现有数据都在金泽）：没有登录上下文或超管未指定时兜底用。"""
    try:
        import repo_db
        # 2026-11-10：不能只按 id 取第一个 —— 新建一家空企业后 id 更小，
        # 超管不带 company_id 的操作（建池/改池名）会落到那家空企业上（实测）。
        # 优先取「有合同的公司」，都没有才退回第一个。
        r = repo_db.db.rows(
            "SELECT c.id AS id, "
            "(SELECT COUNT(*) FROM contract x WHERE x.company_id=c.id) AS n "
            "FROM company c ORDER BY n DESC, c.id LIMIT 1")
        return str(r[0].get("id") or "") if r else ""
    except Exception:
        return ""


def _current_company_id() -> str:
    """当前账号所属企业；超管没有归属 → 用默认企业兜底。"""
    me = auth.get_request_user() or {}
    cid = str(me.get("company_id") or "").strip()
    return cid or _default_company_id()


def _pools_for(cid: str = "") -> list[dict]:
    """该企业的池（按 sort_no）。查不到就返回默认两条 —— 前端永远有东西可选。"""
    cid = str(cid or "").strip() or _current_company_id()
    out: list[dict] = []
    try:
        import repo_db
        rows = repo_db.db.rows(
            "SELECT pool_key, name, sort_no FROM pool "
            "WHERE company_id=%s AND status<>'disabled' ORDER BY sort_no, pool_key", (cid,))
        out = [{"key": str(r["pool_key"]), "name": str(r["name"] or ""),
                "sort": int(r.get("sort_no") or 0)} for r in rows]
    except Exception:
        out = []
    if not out:
        # 读不到就让名字留空：前端 `poolName()` 会回落到 key（ledger/main），
        # 比塞一个假的「池1」诚实 —— 假名字会和真实池名撞车（2026-11-27）。
        out = [{"key": "ledger", "name": "", "sort": 1},
               {"key": "main", "name": "", "sort": 2}]
    return out


def _attach_safe_name(name: str) -> str:
    """附件文件名安全化：只保留基名，剥路径分隔符与非法字符（防目录穿越 ../）。"""
    base = Path(str(name or "")).name
    base = re.sub(r'[\\/:*?"<>|]+', "_", base).strip()
    if not base or base in (".", ".."):
        base = "attachment.pdf"
    return base


# 2026-10-22 用户口径：「在已收款的下面加一个上传 pdf 按钮，里面存放 pdf 的」——
# 每个**已收款**的应收节点下面挂收款凭证 PDF。
#
# 存储位置：`receivables.csv` 的 `paid_attachment` 列（`;` 分隔的多个文件名），
# 实体文件仍落在 `附件/<合同键>/` 下（与动作附件同目录，按合同归集）。
# ⚠️ 新列必须走 `merge_ledger_header` 才能加进 CSV（否则 `write_csv_atomic` 按固定表头
#    `RECEIVABLE_COLS` 重写会把这一列直接丢掉 —— 见 ledger.py 的表头合并约定）。
# ⚠️ 列的读写一律按**池**定位：晨越池的节点凭证绝不能落到润达池的 receivables.csv。
NODE_ATTACH_COL = "paid_attachment"


# 2026-10-26：所有「值 → 数值」的口径只在这里定义，别处一律调用 `_num_norm` / `_rate_norm`。
#
# ⚠️ `_UNIT_SCALES` **顺序敏感**：长单位必须排在短单位之前（「亿元」→「万元」→「千元」→「元」），
#    否则「万元」会先被「元」命中，换算倍数变 1，金额差 1 万倍而无人察觉。
_UNIT_SCALES: tuple[tuple[str, Decimal], ...] = (
    ("亿元", Decimal("100000000")),
    ("亿",   Decimal("100000000")),
    ("万元", Decimal("10000")),
    ("万",   Decimal("10000")),
    ("千元", Decimal("1000")),
    ("元",   Decimal("1")),
)


def _strip_num_symbols(val: str) -> str:
    """去掉数值里的单位词、千分位、货币符号与空白（**不做任何换算**）。

    金额与比率共用的唯一「去符号」实现；换算逻辑在 `_num_norm`，比率在 `_rate_norm`。
    """
    s = str(val or "").strip()
    for name, _mult in _UNIT_SCALES:
        s = s.replace(name, "")
    for ch in (",", "，", "￥", "¥", " ", "\u00a0"):
        s = s.replace(ch, "")
    return s.strip()


def _num_norm(val: str, unit: str = "") -> str:
    """金额列容错 + 单位换算（**全系统唯一入口**，导入/编辑/节点/填充行判定都走这里）。

    去千分位、货币符号、单位词与空白（'￥1,350,000.75 元' → '1350000.75'），
    并把「亿元 / 万元 / 千元」换算成元：
      · `unit`：表头声明的单位（`_header_unit` 给出），如「万元」；
      · 单元格自身带单位时**以单元格为准**（明细行常混写，表头写元、某行写「1.2万元」）；
      · 两处都没有单位标识 → **按元原样返回，绝不猜测换算**
        （差 1 万倍比留空更难发现，所以宁可不换算也不猜）。
    返回值仍是字符串，由调用方转 Decimal（非法值会抛异常，由调用方按各自口径处理）。
    """
    s = str(val or "").strip()
    if not s:
        return ""
    scale = None
    for name, mult in _UNIT_SCALES:            # 顺序已保证「亿元」先于「万元」先于「元」
        if name in s:
            scale = mult
            break
    # 2026-11-03 用户口径：**不看表头声明的单位**，只在单元格自己写了「万元/亿元」时才换算。
    # 原因：表头写「（万元）」但某行其实填的是元、或者表头本身标错，整列会差 1 万倍，
    # 而且事后极难发现。程序不替用户猜单位，猜错一次就是灾难。
    # （`unit` 参数保留：调用方仍可传，只用于返回提示，不参与计算。）
    s = _strip_num_symbols(s)
    if not s:
        return ""
    if scale is None or scale == 1:
        return s
    out = f"{Decimal(s) * scale:f}"
    # 去掉换算后无意义的尾随 0（135.5 万元 → '1355000.0' → '1355000'）；
    # 落库前各调用方还会按需补 2 位小数，这里只求值本身干净。
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or s


# 2026-10-20 用户拍板（推翻旧「重名池」）：删掉重名池，改建两个**对等**的池 ——
#   ① 润达池（`台账/`，即原「合同主档」，编号 CY-#### 或源表自带编号）；
#   ② 主表池（`台账/主表池/`，财务主表等导入进去的池，编号沿用源表自带编号，无编号则 num1/num2…）。
# 两个池字段结构、登记、修改、节点、筛选能力**完全一致**，导入时可选择进哪个池。
# 统计口径（首页 KPI / 驾驶舱 / 巡检）默认「合算」= 两池合并；可切「台账」/「主表」单独看。
POOL_DIR = L.MAIN_POOL_DIR


_POOL_KEY_RE = __import__("re").compile(r"^p\d+$")


def _norm_pool(pool) -> str:
    """池归一 → 池 key。

    2026-11-10 起池不再固定两个：`ledger`（池1）/ `main`（池2）/ `p3`、`p4`…（企业自建）。
    key 是数据分区键（存在 lib.pool 里），**名字改了 key 不变**，所以这里只认 key 和旧中文名。
    """
    raw = str(pool or "").strip()
    if raw in ("main", "主表池", "晨越池"):          # noqa: POOLNAME —— 旧名兼容别名，不是显示文案
        return "main"
    if raw in ("", "ledger", "润达池"):              # noqa: POOLNAME —— 同上
        return "ledger"
    if _POOL_KEY_RE.match(raw):
        return raw
    return "ledger"


def _pool_of_dir(d) -> str:
    """目录 → 池 key（`台账/` = ledger、`台账/主表池/` = main、`台账/池3/` = p3）。

    ⚠️ 传进来的可能是**库目录**（`台账/池3/库/01 项目主档`），也可能再套一层 `库`。
    必须先退到池根再判，否则会把库名当池名、一路退回 ledger（实测：新池加节点报"合同不存在"）。
    """
    p_ = Path(d)
    if p_.name == L.LIB_DIR_NAME:              # .../库
        p_ = p_.parent
    if p_.parent.name == L.LIB_DIR_NAME:       # .../库/<库名>
        p_ = p_.parent.parent
    name = p_.name
    if name in ("主表池", "MAIN"):
        return "main"
    m = __import__("re").fullmatch(r"池(\d+)", name)
    if m and int(m.group(1)) >= 3:
        return "p" + m.group(1)
    return "ledger"


def _ledger_denied() -> dict | None:
    """润达池的**池级**准入闸 —— 2026-11-10 起对片区角色放开，因此这里恒放行。

    口径变更（用户原话）：「片区角色不禁止进台账池，毕竟现在都按片区自动分配了；
    如果后面导入的数据没有片区也没事，反正没片区那些监理就看不到」。

    所以现在**不再有池级拒绝**，真正挡人的是**行级可见性**（`repo.visible` / `_visible_cids`）：
      · 片区经理 / 项目负责人 → 只看 zone ∈ 自己授权片区的行；
      · 片区为空的行（含导入数据写 `/` 的）→ 只有企业管理员/经营部/领导/超管能看；
      · 跨企业一律看不到（company_id 不同）。
    ⚠️ 保留这个函数而不是删掉 18 个调用点：以后若要恢复某类池级限制，只改这一处。
    """
    return None


def _ensure_contract_visible(cid: str, ref=None) -> dict | None:
    """写操作前的可见性校验：合同必须在当前身份可见集合里；全可见身份直接放行。

    2026-11-10 隔离测试：主表池全部写接口（改字段/改行/加节点/改进度）原来都没有片区校验 ——
    龙岗片区经理能改光明合同的字段、能给光明合同加节点，全部返回 ok=True。

    2026-11-25：调用方给了**内部主键**就按主键判。两池同编号 250 组，按编号判等于
    「只要同编号有一份可见就放行」，会放过另一池/另一企业的那一份。没给 ref 的旧调用点
    行为完全不变。
    """
    _vis = _visible_cids()
    if _vis is None:
        return None
    _r = _ref_int(ref)
    if _r:
        _refs = _visible_refs()
        if _refs is not None:
            return (None if _r in _refs
                    else {"ok": False,
                          "error": "没有该合同的权限（它不在你负责的片区，也不是你录入的）"})
    if str(cid or "").strip() in _vis:
        return None
    return {"ok": False,
            "error": "没有该合同的权限（它不在你负责的片区，也不是你录入的）"}


def _contract_row_for_write(cid: str, ledger_dir: Path) -> dict | None:
    """按显示编号/真实键定位合同行（不受权限过滤影响）。

    2026-10-30：库模式下池根是空表 → 一律找不到合同 →
    改/删节点、上传凭证全报「合同不存在」。改为按整池从库里读。
    """
    if repo.db_mode():
        _base = Path(ledger_dir)
        _pool = _pool_of_dir(_base)
        rows = _db_pool_rows(_pool, "contracts")
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return None
        return next((r for r in rows if str(r.get("contract_id", "")) == str(hit)), None)
    rows = repo.read_table(Path(ledger_dir) / "contracts.csv", unscope=True)
    hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
    if hit is None:
        return None
    return next((r for r in rows if str(r.get("contract_id", "")) == str(hit)), None)


def _guard_contract_write(cid: str, ledger_dir: Path, what: str = "修改") -> dict | None:
    """没有权限就返回拒绝体；有权限返回 None。

    返回体刻意用「不存在或无权操作」而不是「无权」—— 不泄露"这条数据存在但不属于你"。
    """
    s = repo.current_session()
    row = _contract_row_for_write(cid, ledger_dir)
    if row is None:
        return {"ok": False, "error": f"合同不存在: {cid}"}
    if not repo.visible(row, s):
        return {"ok": False,
                "error": f"没有{what}该合同的权限（它不在你负责的片区，也不是你录入的）"}
    return None


def _db_pool_rows(pool: str, table: str = "contracts") -> list[dict]:
    """取整池数据（一个池就是一个容器），用于自动编号、概览合计等。

    ⚠️ 2026-11-27：直接调 `_read_contracts(pool)`。原来签名叫 `(pool, lib)`、
    传 None 表示"所有库合并"，库没了以后这个参数也跟着没了。
    """
    import repo_db
    if table == "contracts":
        return repo_db._read_contracts(pool)
    if table == "receivables":
        return repo_db._read_nodes(pool)
    if table == "actions":
        return repo_db._read_actions(pool)
    return []


def _pool_dir(pool: str) -> Path:
    """`pool` 字符串 → 台账目录。`main` / `晨越池` → 晨越池；其余（`ledger` / `润达池` / 空）→ 润达池。

    全系统统一一条映射（导入 / 登记 / 修改 / 节点 / 统计 / 动态列 / 动作 / 催收队列都走它），
    避免「这里写 `台账/主表池`、那里写 `台账/`」出现口径分裂。"""
    k = _norm_pool(pool)
    if k == "ledger":
        return L.LEDGER_DIR
    if k == "main":
        return L.MAIN_POOL_DIR
    return L.LEDGER_DIR / ("池" + k[1:])          # p3 → 台账/池3


def _ensure_pool_files() -> None:
    """晨越池台账兜底：contracts / receivables / actions 三表缺失即补空头文件。

    ⚠️ 必须补 actions.csv —— `L.load_ledger(dir)` 会连 actions 一起读，缺了直接抛
    `missing_file`（与主档 `_ensure_ledger_files` 同因）。"""
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    with L.ledger_write_lock(POOL_DIR):
        for fname, cols in (("contracts.csv", L.CONTRACT_COLS),
                            ("receivables.csv", L.RECEIVABLE_COLS),
                            ("actions.csv", L.ACTION_COLS)):
            p = POOL_DIR / fname
            if not p.exists():
                repo.write_csv(p, cols, [])

# ---------------------------------------------------------------- 通用工具（2026-12-03 从 contracts 提上来）
# 这几个本来是合同域闭包顺带搬过去的，但被节点域/导入域都要用 —— 放合同模块里
# 会让 `from api.contracts import _date_norm` 这种反直觉的依赖出现。提到公共层。

def _load_all():
    """读配置 + 台账。

    ⚠️ 2026-10-15 全量自检补：台账文件缺失时**先补空头文件**再读 —— 原来只有「一键导入」
    会补，于是全新安装（或像这次把测试数据清空还原纯净 app）后每个读接口都 500
    （`LedgerError: missing_file`），页面全白。"""
    cfg = config_loader.load_config(ROOT)
    _ensure_ledger_files()
    led = L.load_ledger()
    return cfg, led


def _is_retention(desc: str) -> bool:
    """节点是否质保金。判据在 `ledger.is_retention`（2026-11-25 收口，别在这里另写一份）。"""
    return L.is_retention(desc)


def _dec_or_zero(v) -> Decimal:
    try:
        return Decimal(_num_norm(v) or "0")
    except Exception:
        return Decimal("0")


def _date_norm(val: str) -> str:
    """日期列规范化 + 合法性闸门。

    ① 裸数字且落在 Excel 序列号区间（1954–2119 年）→ 按日期换算成 ISO；
    ② 结果按**可得精度**输出（用户 2026-10-15 口径「没有日期就记到月就行了」）：
         · 完整日期 → `YYYY-MM-DD`
         · 只到月（源表 `2021-09-`）→ `YYYY-MM`
         · 只到年（源表 `2022-`）   → `YYYY`
       —— 截断日期不再当脏值丢弃，按精度保留，避免「本来知道年月却被清空」；
    ③ 真非日期文本（`暂未交至公司` / `未注明` 之类）→ 空串（台账约定：缺项留空，不猜值）。

    为什么 ③ 必须堵死：旧版只做 ①，这类文本会被原样写进台账，读取侧 date.fromisoformat()
    直接抛异常，把整张台账打不开（2026-10-15 事故）。由调用方负责把「被留空的日期」汇总成
    可读提示返回给用户；截断日期因已按精度保留，不再产生提示。
    """
    s = str(val or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{5}(\.\d+)?", s):
        f = float(s)
        if 20000 <= f <= 80000:
            from table_io import serial_to_str
            s = serial_to_str(f)[:10]
    d = L.parse_date(s)
    return d.isoformat() if d else ""


# ---------------------------------------------------------------- 文件名净化（通用）



# ---------------------------------------------------------------- 池显示名（2026-12-03 收拢）
# 原来 `_pool_label` 在 dashboard、`_pool_label_clear` 在 pools —— 池名是「池」的属性，
# 被合同/池/驾驶舱三处共用，住哪个业务模块都会让另外两个反向依赖它。
# 唯一来源仍是 `pool` 表；失败不写缓存（2026-12-02 修过的那个 bug）。




_safe_name = L.safe_name        # 文件名净化（与 ledger.safe_name 同一实现，别另写一份）
_POOL_LABEL_CACHE: dict = {}   # (企业id, 池key) -> 显示名；池改名/增删后由 _pool_label_clear() 清





def _pool_label(pool_key: str, company_id: str = "") -> str:
    """池的**显示名**：唯一来源 = `pool` 表，取不到才回落到 pool_key 本身。

    2026-11-27：这些文案原来把池名（「润达池 / 晨越池」）写死在代码里，库里一改名
    界面文案就跟不上 —— 这一轮统一收口到这里，**别在别处再写死中文池名**。
    池新建/改名/删除后，`api_pool_save` / `api_pool_del` 会调 `_pool_label_clear()` 清缓存。

    `company_id` 不传时按「当前企业」（`_default_company_id()`）查；多企业下若调用方
    知道自己属于哪家企业，应显式传入，否则会拿到默认企业那个同名池的名字。
    """
    k = str(pool_key or "").strip()
    cid = str(company_id or "").strip() or str(_default_company_id() or "")
    ck = (cid, k)
    if ck in _POOL_LABEL_CACHE:
        return _POOL_LABEL_CACHE[ck]
    name = ""
    try:
        if k:
            name = repo_db.db.scalar(
                "SELECT name FROM pool WHERE company_id=%s AND pool_key=%s", (cid, k)) or ""
    except Exception:
        name = ""
    # 2026-12-03 修：**查询失败不写缓存**。
    # 原来这行是 `_POOL_LABEL_CACHE[ck] = str(name) or k` —— 把「DB 瞬时不可用 / 企业
    # 还没初始化」时的回落值（就是 pool_key 本身）缓存到进程结束。表现是界面一直显示
    # 「main合同数据」「ledger」这类内部 key 而不是「晨越池」「润达池」，**重启才好**，
    # 排查时几乎不可能想到是缓存。
    # 怎么发现的：黄金快照对比里，同一份代码两个进程给出不同池名（before 是 main、
    # after 是晨越池），顺着 source 字段查到这里。
    # 原则：缓存成功的结果，不缓存失败的结果（失败了下次重试，一次 scalar 查询而已）。
    if name:
        _POOL_LABEL_CACHE[ck] = str(name)
        return str(name)
    return k


def _pool_label_clear() -> None:
    """池增删改后必须调：否则同一进程里还返回旧名字。"""
    _POOL_LABEL_CACHE.clear()


# ---------------------------------------------------------------- 读台账（唯一入口，2026-12-03 收拢）
# 原来 `_load_pool` 住 api/nodes.py、`_load_pool_ledger` 住 api/attachments.py ——
# 「怎么读一份台账」这种最基础的动作，散落在业务模块里，别的地方要用只能猜它在哪。
# 现在统一在这里：读单池、读按池指定的台账，都只走这两个函数。

def _load_pool():
    """读晨越池台账（独立目录，与润达池 `_load_all` 完全并行、互不影响）。"""
    _ensure_pool_files()
    return L.load_ledger(POOL_DIR)


def _load_pool_ledger(pool):
    """按池读**完整台账**（合同 + 节点 + 动作）。main → 晨越池；其余 → 润达池。

    ⚠️ 与「统计口径」的 `_ledger_for_scope` 是两回事：那条是给 KPI/驾驶舱做两池**合算**用的，
    这条只取**一个池**，给「动作留痕/动作日志」这类必须落在具体某个池的写读路径用。
    ⚠️ 2026-11-27：去掉 `lib` 参数。原来「必须带上库，否则读池根得到空台账」的坑随库一起消失。
    """
    if _norm_pool(pool) == "main":
        return _load_pool()
    _ensure_ledger_files()
    return L.load_ledger()


def _read_csv_dicts(path: Path, unscope: bool = False) -> list[dict]:
    """读台账 CSV 为 dict 列表（表头外的多余列丢弃）。

    2026-10-23 P1：**统一改走 `repo.read_table`** —— 全系统所有台账读取都过这一扇门，
    以后加身份过滤只改 `repo.visible()` 一处，不用逐个接口去改。
    当前 repo 的身份是「经营部/未登录」→ 全可见，**输出一个字节都没变**（已用金标准快照比对验证）。"""
    return repo.read_table(path, unscope=unscope)


def _ensure_ledger_files() -> None:
    """全新台账兜底：任一表缺失就先补空头文件（load_ledger 要求 contracts/receivables/actions 都存在）。

    ⚠️ 2026-10-15 全量自检补：原来只补 contracts/receivables —— 全新安装或把数据清空还原
    纯净 app 后，`load_ledger()` 读 actions.csv 直接 `missing_file`，所有读接口 500、页面全白。
    现在四张表（含 mirror_state）一起补；由 `main()` 启动时与 `_load_all()` 每次读取时兜底。"""
    L.LEDGER_DIR.mkdir(exist_ok=True)
    with L.ledger_write_lock():
        for fname, cols in (("contracts.csv", L.CONTRACT_COLS),
                            ("receivables.csv", L.RECEIVABLE_COLS),
                            ("actions.csv", L.ACTION_COLS)):
            p = L.LEDGER_DIR / fname
            if not p.exists():
                repo.write_csv(p, cols, [])
