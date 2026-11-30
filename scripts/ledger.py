# -*- coding: utf-8 -*-
"""ledger.py —— 台账三表 + 动作流水的强类型读写层（设计 §9 数据结构）。

CSV 读取用 utf-8-sig（兼容 Excel 编辑后带 BOM），写出 utf-8。
contracts/receivables 对 Agent 只读；actions 只追加（append_action.py）。

⚠️ 并发写入（2026-10-15 全量自检发现并修复的严重缺陷）
--------------------------------------------------------
此前每个写入方（网页登记 / 一键导入 / 动作留痕 / 巡检子进程 / 命令行）都是
「读整表 → 改 → open("w") 整表覆写」，**既没有串行化也没有原子落盘**。实测 6 个并发登记：
只写进 3 条（丢 3 条）、1 个请求读到半截 UTF-8 报 500、随后 /api/overview 直接 500
（台账是唯一事实源，等于整站不可用）；另一次交错还写出了 7925 个 NUL 覆盖行（in-place 覆写
没截断的特征）。触发条件很日常：双击「一键导入/登记」按钮、**先点「立即巡检」再登记合同**
（巡检是子进程，与网页同时写）、开两个标签页操作。

现在所有写入都必须：
  1. `with ledger_write_lock():` 包住**整段**「读 → 改 → 写」（同进程多线程 + 跨进程都拦）；
  2. 用 `write_csv_atomic()` / `write_text_atomic()` 落盘（临时文件 + fsync + os.replace），
     读者要么看到旧文件、要么看到新文件，永远不会看到半截。
本文件的 save_* 已内置锁与原子写；server.py / append_action.py / collection_queue.py 的
写路径同样走这两个原语。
"""
from __future__ import annotations
import contextlib
import csv
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER_DIR = ROOT / "台账"
# 晨越池：与润达池（LEDGER_DIR）对等的第二份台账，字段结构完全一致。
# 2026-10-20 用户口径：删掉原「重名池」，改建成「晨越池」；两个池都是正常池，导入时可选择进哪个。
MAIN_POOL_DIR = LEDGER_DIR / "主表池"
LOCK_FILE_NAME = ".ledger.lock"

# 同进程内先排队：Windows 的文件锁是「进程级」的，同进程两个线程都去锁同一字节会互相放行，
# 所以进程内必须先过一把线程锁（RLock：允许 save_* 被已持锁的调用方嵌套调用）。
_THREAD_LOCK = threading.RLock()


def _lock_file(f, timeout: float) -> None:
    """给已打开的锁文件加排它锁（Windows 用 msvcrt，POSIX 用 fcntl），超时报错不静默。"""
    deadline = time.time() + timeout
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.time() >= deadline:
                raise TimeoutError(
                    f"台账写锁等待超时（{timeout:g}s）：另一个进程/线程正在写台账，请稍后重试")
            time.sleep(0.05)


def _unlock_file(f) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def ledger_write_lock(ledger_dir: Path | None = None, timeout: float = 30.0):
    """台账写锁：把「读 → 改 → 写」整段包起来（网页线程之间、与巡检子进程之间都互斥）。

    用法：
        with ledger_write_lock():
            rows = load(...)          # 读
            rows.append(...)          # 改
            write_csv_atomic(p, ...)  # 写
    """
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    d.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        f = open(d / LOCK_FILE_NAME, "a+b")
        try:
            _lock_file(f, timeout)
            # 2026-10-23：把这段标成「读-改-写」，期间 repo 读表**不做权限过滤**。
            # 否则「读出可见行 → 整表写回」会把当前用户看不见的行整个删掉（实测已复现）。
            try:
                import repo
                repo.begin_write()
            except Exception:
                repo = None
            try:
                yield
            finally:
                if repo is not None:
                    repo.end_write()
                _unlock_file(f)
        finally:
            f.close()


def write_csv_atomic(path: Path, header: list[str], rows) -> None:
    """原子写 CSV：写同目录临时文件 → flush+fsync → os.replace 顶上。

    rows 可以是 dict（按 header 取键，缺键写空）或 list/tuple（按 header 顺序）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            for r in rows:
                if isinstance(r, dict):
                    w.writerow([r.get(k, "") if r.get(k) is not None else "" for k in header])
                else:
                    w.writerow(list(r))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_text_atomic(path: Path, text: str) -> None:
    """原子写文本（配置 / JSON / 快照）：同目录临时文件 + os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


CONTRACT_COLS = ["id", "contract_id", "contract_no", "name", "counterparty", "cp_type", "amount",
                 "sign_date", "delivery_date", "acceptance_date", "pay_term_days",
                 "interest_clause", "dispute_clause", "arbitrator", "status",
                 "amount_type",          # 固定 | 暂定（催款函「合同固定/暂定金额」用）
                 "progress",             # 项目现实进度（源表原样存；无应付日时据此判到期）
                 "source",               # 来源：manual=界面手动登记（主档序号后带「手」标）；空=导入
                 # ---------------------------------------------------------------
                 # 2026-10-17 用户口径：「导入表有多少表头，台账就落多少列，全栏可填可写回」。
                 # 源表 18 栏里，下面 12 栏原本在台账没有对应列（值只能从催收队列快照借来看，
                 # 卡片上渲染成「只读」）—— 现全部扩为**真实列**：两卡可填、可写回、可被导入
                 # 「同名整行刷新」。列名沿用语义化英文键，中文展示名见 server.EDIT_COL_CN。
                 "seq",                  # 序号（源表行序，原样存）
                 "proj_type",            # 项目类型
                 "amount_all",           # 全部合同金额
                 "amount_cy",            # 晨越合同金额
                 "paid_amount",          # 已回款金额（合同级快照；节点级已付在 receivables.csv）
                 # 2026-11-20：源表「合同额（元）」→ 原合同额。**不参与未收/回款率计算**
                 # （基数是实际合同额 amount）。实测同一份合同两者差 54 万，混用就是换口径。
                 "amount_orig",
                 "invoice_unpaid",       # 已开票未回款
                 "unpaid_by_contract",   # 未收款金额（依据合同额）
                 "unpaid_by_invest",     # 未收款金额（依据实际投资额）
                 "collect_rate",         # 回款率
                 "collect_rate_actual",  # 回款率（实际）
                 "invoice_count",        # 开票笔数
                 # 2026-11-20：源表「最后一次开票时间」。有字段才做得了「距上次开票多久」。
                 "last_invoice_date",
                 "zone",                 # 所属片区
                 # 2026-11-20：源表「省 / 市 / 区」—— 三列分开存，合并成一个「省市区」
                 # 字符串就没法按区域分级统计，也没法只按省筛。
                 "province", "city", "district",
                 # 2026-11-16：owner（责任人）删除。11-10 负责人功能整体下掉后，
                 # 这一列既没有写入口也没有读处，只剩"看起来像还有归属人"的误导。
                 # 数据库里对应列同步 DROP（两库都改过了）。
                 "company_id",           # 企业归属（2026-11-10 多企业隔离）
                 ]

# ---------------------------------------------------------------- 片区 / 责任人
# 2026-10-23 用户口径：片区**固定选项**（不用自由文本），避免「龙岗 」带空格导致
# 权限判断匹配不上。八项取自官方清单（《项目回款情况分析（按片区）》sheet1）。
ZONES: tuple[str, ...] = ("龙岗", "光明", "大鹏", "滨河", "龙华", "南山", "本部", "造价")

# 源表里表示「没有片区」的占位写法（历史数据实测：晨越池 72 个项目写 `/`）
_ZONE_BLANK_TOKENS = {"", "/", "\\", "-", "—", "无", "不适用", "N/A", "NA", "none", "null"}


def normalize_zone(v: str) -> str:
    """片区值归一化：占位写法 → 空串；其余**原样保留**（不猜、不改名）。

    ⚠️ 故意**不**把未知值强行塞成某一项 —— 源表可能有新片区，静默改写会骗人。
    未知值由调用方提示用户确认（见 server 导入分支）。"""
    s = str(v or "").strip()
    if s.lower() in _ZONE_BLANK_TOKENS:
        return ""
    return s


def is_known_zone(v: str) -> bool:
    """是否属于固定的 8 个片区之一（空串视为「无片区」，也算合法）。"""
    s = normalize_zone(v)
    return s == "" or s in ZONES

RECEIVABLE_COLS = ["node_id", "contract_id", "desc", "amount", "due_date",
                   "invoice_no", "request_date", "status", "paid_amount", "source"]
ACTION_COLS = ["action_id", "contract_id", "node_id", "action_type", "plan_date",
               "done_date", "executor", "statute_interrupt", "confirmed_by", "note",
               "attachment"]
MIRROR_COLS = ["contract_id", "rel_path", "sha256_local", "synced_at", "ima_ref", "status"]


class LedgerError(Exception):
    """missing_file | bad_row | dup_action_id"""
    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


class PartialDate(date):
    """「部分精度」日期：只有年 / 只有年月时，仍按可得精度记录（用户 2026-10-15 口径）。

    源表里常见 `2021-09-`（只到月）/ `2022-`（只到年）这种截断日期。此前一律当缺项留空，
    但用户明确「没有日期就记到月就行了」—— 验收报告时间不影响催收结论，节点变化主要看
    「项目现实进度」列。所以这里不再丢弃，而是记到能确定的最高精度：

        prec=3 → `2024-06-25`（完整日）   prec=2 → `2021-09`（只到月）   prec=1 → `2022`（只到年）

    未给出的位一律填其区间**起点**（月缺失→1 月、日缺失→1 日），使对象仍是合法 `date`，
    从而 `比较 / 排序 / 相减算天数 / +timedelta / replace / 作集合与字典键 / isinstance(x, date)`
    全部照旧可用（实测 date 的 C 实现对子类走通用路径）。`isoformat()`/`str()` 按 prec 输出。
    ⚠️ 运算结果（如 +timedelta、-date）会退化成普通 date、精度属性丢失，仅影响展示精度，
       不影响任何比较/计算正确性。
    """

    __slots__ = ("prec",)

    def __new__(cls, year: int, month: int = 1, day: int = 1, prec: int = 3):
        self = super().__new__(cls, year, month, day)
        self.prec = int(prec)
        return self

    def isoformat(self, sep: str = "-", timespec: str = "auto") -> str:
        if self.prec <= 1:
            return f"{self.year:04d}"
        if self.prec == 2:
            return f"{self.year:04d}-{self.month:02d}"
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"

    def __str__(self) -> str:
        return self.isoformat()


# 部分精度解析：只到月 / 只到年的截断写法 → PartialDate。放在模块级，server 侧导入复用。
_PARTIAL_RES = (
    (re.compile(r"^(\d{4})[-/.年](\d{1,2})[-/.月]?$"), 2),   # 2021-09- / 2021-09 / 2021年9月
    (re.compile(r"^(\d{4})[-/.年]?$"), 1),                    # 2022- / 2022 / 2022年
)


def parse_date(s: str | None) -> date | None:
    """日期列解析：合法 ISO 完整日 / 只到月 / 只到年 一律解析为 date（后者为 PartialDate），
    其余视为「缺项」返回 None。

    历史台账里可能混进「暂未交至公司」/「未注明」这类非日期文本（旧版导入侧只换算 Excel
    序列号、不校验文本合法性）。单行脏数据不再让 load_ledger() 整体抛 ValueError 把台账页
    打崩，也不再把可救的截断日期（2021-09- / 2022-）当垃圾丢掉 —— 按可得精度保留。
    """
    if not s or not str(s).strip():
        return None
    t = str(s).strip()
    # 先尝试严格完整日期（取前 10 位，容忍「2024-06-25 00:00:00」这类带时间戳的值）
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        pass
    # 再尝试部分精度（只到月 / 只到年）
    for rx, prec in _PARTIAL_RES:
        m = rx.match(t)
        if m:
            y = int(m.group(1))
            mo = int(m.group(2)) if prec >= 2 else 1
            if 1 <= mo <= 12:
                return PartialDate(y, mo, 1, prec)
    return None


def _d(s: str | None) -> date | None:
    """load_ledger 用的日期列解析（保留原名，转发到 parse_date）。"""
    return parse_date(s)


def _i(s: str | None) -> int | None:
    """整数列容错：非数字按「缺项」留空，不让单行脏数据拖垮整表读取。"""
    if not s or not str(s).strip():
        return None
    try:
        return int(str(s).strip())
    except ValueError:
        return None


def _dec(s: str | None) -> Decimal:
    """金额列 → Decimal。

    2026-11-21：金额格允许填文字（「待定」「按实际结算」）——
    解析不出**按 0 处理**，不让一格文字拖垮整张台账的读取。
    这是刻意的取舍：原文存在 `amount_raw` 里、界面照原样显示，
    这里只负责计算，而"没定下来的钱"本来就不该进合计。
    """
    if s is None or str(s).strip() == "":
        return Decimal("0")
    try:
        return Decimal(str(s).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _to_ref(v) -> int:
    """内部主键容错转 int：库读到的是 int，CSV/JSON 里可能是 "12"、"" 或 None。"""
    s = str(v if v is not None else "").strip()
    return int(s) if s.isdigit() else 0


def _fmt_date(d: date | None) -> str:
    return d.isoformat() if d else ""


def _fmt_dec(x: Decimal) -> str:
    return f"{x.quantize(Decimal('0.01'))}"


@dataclass
class Contract:
    contract_id: str
    name: str
    counterparty: str
    cp_type: str                 # ORGAN | PUBLIC_INST | LARGE_ENT | SME
    amount: Decimal
    sign_date: date
    delivery_date: date | None = None
    acceptance_date: date | None = None
    pay_term_days: int | None = None
    interest_clause: str | None = None
    dispute_clause: str = "LITIGATION"   # LITIGATION | ARBITRATION
    arbitrator: str | None = None
    status: str = "ACTIVE"       # ACTIVE | CLOSED
    amount_type: str = "固定"     # 固定 | 暂定（暂定=以财政评审/审计为准，催款函据此措辞）
    progress: str = ""           # 项目现实进度（源表原样，见 classify_progress）
    source: str = ""             # ""=导入（源表）; "manual"=界面手动登记（主档序号后带「手」标）
    # --- 2026-10-17 用户口径：导入表全量表头扩为真实列（全栏可填可写回）-------------
    seq: str = ""                # 序号
    proj_type: str = ""          # 项目类型
    amount_all: str = ""         # 全部合同金额
    amount_cy: str = ""          # 晨越合同金额
    paid_amount: str = ""        # 已回款金额（合同级快照）
    invoice_unpaid: str = ""     # 已开票未回款
    unpaid_by_contract: str = "" # 未收款金额（依据合同额）
    unpaid_by_invest: str = ""   # 未收款金额（依据实际投资额）
    collect_rate: str = ""       # 回款率
    collect_rate_actual: str = ""# 回款率（实际）
    invoice_count: str = ""      # 开票笔数
    company_id: str = ""         # 企业归属（多企业隔离；空=旧数据，按金泽处理）
    zone: str = ""               # 所属片区
    # --- 2026-11-20：源表有列、系统原本只在 extra 里的 5 个字段 -------------------
    # amount_orig 是「合同额（元）」原始口径，**不是计算基数**（基数是 amount）。
    # 建字段的目的是能按数值/日期排序与范围筛选；联动与否由后续功能决定。
    amount_orig: str = ""        # 原合同额（源表「合同额（元）」）
    last_invoice_date: str = ""  # 最后一次开票时间
    province: str = ""           # 省
    city: str = ""               # 市
    district: str = ""           # 区
    # --- 2026-11-21：原文列（一格里允许填「待定」这类文字）----------------------
    # 数值/日期列只放**能解析出来**的值；解析不出时这里存用户/源表写的那串字。
    # 显示层用它回落（见 contract_brief / repo_db._read_contracts），计算层永远不读它。
    amount_raw: str = ""
    sign_date_raw: str = ""
    delivery_date_raw: str = ""
    acceptance_date_raw: str = ""
    last_invoice_date_raw: str = ""
    pay_term_days_raw: str = ""
    # --- 动态列（2026-10-20 用户口径：导入时台账没有的新列自动扩容为真实列）---
    # key = 动态列注册表分配的 `x{序号}`；label = 源表头原文。见 _ext_cols.json。
    extra: dict = field(default_factory=dict)
    # 2026-11-12：内部主键。编号允许重复（源表就有），一律靠 id 区分。
    # 放最后是因为 dataclass 要求带默认值的字段排在无默认值字段之后。
    id: int = 0
    # 2026-11-27：所属池（动态列作用域）。库概念已下线，一个池就是一个数据容器。
    # 动态列 key（x1..xN）是**按池编号**的，同一个表头名曾因分库落在不同 xN（本地实测 17 个），
    # 所以「表头名 → xN」必须带池作用域。空 = 无上下文（导入预演），只能跨池首个命中。
    pool_key: str = ""

    def col(self, header: str) -> str:
        """按**源表表头原文**取本合同的动态列 key（限定在本合同所属池内）。

        2026-11-24：这是「表头名 → xN」的**唯一正确入口**。作用域跟着对象走，
        调用方不需要知道自己在哪个池，也就不可能忘记传（旧 `_ext_key_of_header`
        默认全库首个命中，跨库同名列会解析到别的库的 xN —— 主表池「未收款」实测被写进
        「其他附件」列）。取不到返回空串。
        """
        return ext_col_map(self.pool_key, self.company_id).get(
            re.sub(r"\s+", "", str(header or "")), "")

    @property
    def evidence_path(self) -> Path:
        return ROOT / "合同档案" / self.contract_id


@dataclass
class ReceivableNode:
    node_id: str
    contract_id: str
    desc: str
    amount: Decimal
    due_date: date | None = None
    invoice_no: str | None = None
    request_date: date | None = None
    status: str = "NOT_DUE"      # NOT_DUE | DUE | OVERDUE | PARTIAL | PAID
    paid_amount: Decimal = Decimal("0")
    # 2026-11-04：来源。import=Excel 导入时按行自动生成的「合同款」节点；
    # manual=在界面上新增/拆分的节点。开票笔数「源表值 + manual 个数」靠它区分。
    source: str = "import"
    # 2026-11-13：内部主键快照。源表编号允许重复（用户死律「表什么样导入就什么样」），
    # 合同唯一性只由 `contract.id` 保证；节点必须靠它才能分辨"是哪一份合同的节点"。
    # CSV 模式没有这一列 → 0，退回按 contract_id 查（此时编号必然唯一，否则 CSV 模式本就分不清）。
    contract_ref: int = 0
    # 动态列（2026-10-20）：台账里 RECEIVABLE_COLS 之外出现的列原样收进 extra。
    extra: dict = field(default_factory=dict)

    @property
    def unpaid(self) -> Decimal:
        return self.amount - self.paid_amount


def derive_node_status(due_date: "date | None", amount, paid_amount,
                       today: "date | None" = None, progress: str = "") -> str:
    """按「到期日 + 已付金额 + 项目进度兜底」推导节点状态：
    NOT_DUE | DUE | OVERDUE | PARTIAL | PAID。

    逾期须同时满足「到期日早于今天」与「仍有未付余额」两个条件；
    已付清（或超额付清）的节点一律记为 PAID，避免历史节点被误标逾期
    而把整份合同拉进催收漏斗、虚增逾期利息与告警。

    `progress` 是兜底：台账没有应付日时，项目现实进度已达「已完工 / 已竣工」
    （见 progress_payable）视为已到期，记 OVERDUE（用户 2026-10-14 口径）。
    """
    today = today or date.today()
    amt = amount if isinstance(amount, Decimal) else Decimal(str(amount or "0"))
    paid = paid_amount if isinstance(paid_amount, Decimal) else Decimal(str(paid_amount or "0"))
    if amt > 0 and paid >= amt:
        return "PAID"
    if due_date is None:
        if progress_payable(progress):
            return "OVERDUE"
        return "PARTIAL" if paid > 0 else "NOT_DUE"
    if due_date < today:
        return "OVERDUE"
    return "PARTIAL" if paid > 0 else "DUE"


# ---------------------------------------------------------------- 项目现实进度 → 收款语义
# 用户 2026-10-14 口径：应付日＝竣工日；无明确日期时看项目进度判到期——
#   在建 / 进行中          → 绿：付款条件尚未触发，不催
#   待验收                 → 黄：验收后即应付，预警
#   已完工 / 已完工待决算   → 红：工程已完成、款项应结未结，视为已到期
#   已竣工（含已竣工验收）  → 应付日＝竣工日（acceptance_date）
#   已完结 / 已结清         → 灰：项目已结清，不再催收
PROG_PROCEEDING = "proceeding"
PROG_PENDING = "pending"
PROG_COMPLETED = "completed"
PROG_FINISHED = "finished"
PROG_SETTLED = "settled"
PROG_UNKNOWN = ""

PROGRESS_STATE_CN = {PROG_PROCEEDING: "在建·进行中", PROG_PENDING: "待验收",
                     PROG_COMPLETED: "已完工·应结未结", PROG_FINISHED: "已竣工·应付",
                     PROG_SETTLED: "已结清", PROG_UNKNOWN: "未登记"}


def classify_progress(progress: str) -> str:
    """项目现实进度原文 → 收款语义枚举（判定顺序是有意的，别调换）。

    源表实际取值（用户 2026-10-14 截图）里几种写法会互相包含，必须按下面顺序判：
      · 「已完待验收 / 已完工待验收」同时含「已完」与「待验收」→ 必须先判「待验收」；
      · 「已完工有竣工报告」等含「竣工」但是"已完工"类 → 只认「已竣工」整词，
        不能用裸「竣工」把「已完工…竣工报告」误判成已竣工；
      · 「已竣工验收」含「验收」但是已竣工 → 「已竣工」要排在「验收」之前。
    """
    s = str(progress or "").strip()
    if not s:
        return PROG_UNKNOWN
    if "完结" in s or "结清" in s:
        return PROG_SETTLED
    if "待决算" in s or "等决算" in s:
        return PROG_COMPLETED
    if "待验收" in s or "待审计" in s:
        return PROG_PENDING
    if "已竣工" in s:
        return PROG_FINISHED
    if "在建" in s or "施工" in s or "进行中" in s:
        return PROG_PROCEEDING
    if "已完" in s or "完工" in s:
        return PROG_COMPLETED
    if "竣工" in s:
        return PROG_FINISHED
    if "验收" in s:
        return PROG_PENDING
    return PROG_UNKNOWN


def progress_payable(progress: str) -> bool:
    """无明确应付日时，该项目进度是否已到付款节点（已完工 / 已竣工 → 视为已到期）。"""
    return classify_progress(progress) in (PROG_COMPLETED, PROG_FINISHED)


def progress_color(progress: str) -> str:
    """项目进度对应的展示色：green | blue | orange | grey | ''（前端着色用）。

    2026-11-13 用户口径（配色方案 A）：**红色只留给「逾期状态」列**。
    原来 completed / finished 都映射成 red，一屏全是红标签，和右侧「逾期」列的红撞在一起，
    读者分不清哪个是「进度阶段」哪个是「风险」。现在按阶段着色：
      在建=绿 · 待验收=蓝 · 已完工/已竣工=橙（该结未结，需关注但不等于危险）· 已结清=灰。
    ⚠️ 与 web/app.js::progColorOf() 必须逐条一致，只影响展示，不参与任何判定。
    """
    st = classify_progress(progress)
    return {PROG_PROCEEDING: "green", PROG_PENDING: "blue",
            PROG_COMPLETED: "orange", PROG_FINISHED: "orange",
            PROG_SETTLED: "grey"}.get(st, "")


def resolve_due_date(node: "ReceivableNode", contract: "Contract") -> "date | None":
    """节点实际应付日：① 节点自带 due_date 最优先（有则以它为准）；
    ② 无则看项目进度——「已竣工 / 已完工」均以**竣工验收日**为应付日（用户 2026-10-15 口径
       「只要是竣工了就该结清」）；待验收 / 在建 / 已结清 / 未登记不产生明确日期。

    ⚠️ 覆盖 PROG_COMPLETED 而非仅 PROG_FINISHED：源表里大量「已完工有竣工报告」被
       classify_progress 归为 completed（只认「已竣工」整词，不把「…竣工报告」当已竣工），
       但它们**实质已竣工**，若不回竣工日，逾期天数/利息/文书「应付款日」全是空。
    """
    if getattr(node, "due_date", None):
        return node.due_date
    if classify_progress(getattr(contract, "progress", "")) in (PROG_COMPLETED, PROG_FINISHED):
        return getattr(contract, "acceptance_date", None)
    return None


def node_is_overdue(node: "ReceivableNode", contract: "Contract",
                    today: "date | None" = None) -> bool:
    """节点是否「逾期未付」——全系统统一的逾期判定入口。

    用户 2026-10-15 口径：**只要竣工了就该结清，没结清就是逾期**。
    ① 项目进度已达「已完工 / 已竣工」（progress_payable）→ 付款条件已触发，
       只要仍有欠款即为逾期，**不受日期质量影响**（避免竣工日缺失/填错造成漏判·假信号）；
    ② 否则有明确应付日 → 应付日早于今天且仍有欠款；
    ③ 其余（在建 / 待验收 / 已结清 / 未登记）不判逾期。
    """
    if node.unpaid <= 0:
        return False
    if progress_payable(getattr(contract, "progress", "")):
        return True
    d = resolve_due_date(node, contract)
    if d is not None:
        return d < (today or date.today())
    return False


def node_status(node: "ReceivableNode", contract: "Contract",
                today: "date | None" = None) -> str:
    """节点状态的**唯一入口**（2026-11-27 收口）：PAID / OVERDUE / PARTIAL / NOT_DUE。

    为什么必须有这一层：`node.status` 原来是**落库字段**，唯一写入点是巡检
    （`patrol.py` 把逾期节点改成 "OVERDUE" 后整表写回）。后果是**不跑巡检，页面就
    显示「未到期」，而旁边那行逾期天数照样算得出来** —— 同一行两个事实打架；
    AI 语料更离谱，会同时写出「状态 NOT_DUE | 节点逾期 36 天」。
    实测 500 份里 **51 个节点**的库值与真实情况不符（现算 OVERDUE 127 / 库 96，
    PAID 166 / 库 146），差额全来自「最后一次巡检之后发生的变化」。

    状态由「已付多少 + 是否过了应付日」决定，属于**派生值，不该落库**：
    落库就一定需要有人负责刷新，而这件事在软件里最终等于没人负责。
    判据与 `node_is_overdue` 同源；优先级 PAID > OVERDUE > PARTIAL > NOT_DUE
    （逾期比部分回款更该被看见，沿用旧巡检覆盖 PARTIAL 的展示口径）。
    """
    if node.unpaid <= 0:
        return "PAID"
    if node_is_overdue(node, contract, today):
        return "OVERDUE"
    if node.paid_amount and node.paid_amount > 0:
        return "PARTIAL"
    return "NOT_DUE"


def node_overdue_days(node: "ReceivableNode", contract: "Contract",
                      today: "date | None" = None) -> int:
    """逾期天数 = 今天 − 应付日（竣工类合同＝竣工验收日，见 resolve_due_date）。

    ⚠️ 无应付日（源表未登记竣工验收日）时返回 0：**不猜日期**（台账铁律），
       此时告警只表「已到期未付」，具体天数待补登竣工日后自然算出。
       例：进度「已完工有竣工报告」但验收日为空 → 判逾期、天数 0（真实缺项，非 bug）。
    """
    today = today or date.today()
    if not node_is_overdue(node, contract, today):
        return 0
    d = resolve_due_date(node, contract)
    # 竣工类合同：应付日即竣工日。若节点自带 due_date 为空或晚于今天（矛盾/脏数据），
    # 一律以竣工验收日起算，避免出现负数天数这种假信号。
    if progress_payable(getattr(contract, "progress", "")):
        acc = getattr(contract, "acceptance_date", None)
        if acc is not None and (d is None or d >= today):
            d = acc
    return max(0, (today - d).days) if d is not None else 0


RETENTION_MARK = "质保"       # 描述里出现即判质保金（用户 2026-10-21 口径：质保金不计入金额）
SUMMARY_NODE_DESC = "合同款"  # 导入生成的整份汇总节点；有明细时它不代表任何一笔


def is_retention(desc) -> bool:
    """节点是否质保金。全系统唯一判据（server / 前端 / 报表都按它）。"""
    return RETENTION_MARK in str(desc or "")


def contract_money(c, nodes) -> dict:
    """一份合同的「未收 / 已收 / 未收基数」—— **全系统唯一实现**（2026-11-25 收口）。

    此前这套算法有三份（台账 `contract_brief`、文书 `_fill_map`、驾驶舱 `_unpaid_of`），
    三处靠注释约定"必须一致"。已经因此出过事：2026-11-09 首页 8.54M、驾驶舱 10.51M，
    差 200 万，就是两处实现走偏。现在只此一份，改口径只改这里。

    口径（用户 2026-11-09 微信确认）：
      · 基数 = **实际合同额**（依据实际投资额），晨越合同金额只在它为 0/空时兜底；
      · 已收 = 节点已收合计，**排除质保金节点**；
      · 基数也没有（框架协议那类，Excel 写"/"或"下浮率"）→ 退回节点未付合计。

    细节全部是被实测事故逼出来的，别"简化"：
      · 「合同款」汇总节点在**有明细**时不计 —— 否则明细收清后它仍留着整份未收
        （实测 num1：明细 5 个节点全 PAID，汇总节点仍欠 23,678,299.73）；
      · 界面新增节点是"追加一笔"，不是重拆整份：已收 = 导入侧已收 + 手工节点已收。
        只算 counted 会让源表原有已收款凭空消失（实测欠款 33,527 → 123,273）；
      · 质保金节点既不计已收也不计未付（用户 2026-10-21「质保金不纳入金额」）。

    返回 `{"unpaid", "paid", "base", "has_nodes"}`；`has_nodes` = 排除汇总节点后还有没有节点，
    调用方用它决定「显示现算值」还是「回落到源表原值」。

    ⚠️ **`nodes` 必须传全部节点（含「合同款」汇总节点），不要先过 `effective_nodes`**。
       本函数内部要按 `source` 区分「导入侧已收」与「界面追加已收」，导入侧的兜底路径
       读的就是那个汇总节点；外面预先排除会让源表原有已收款凭空消失
       （2026-11-06 实测：加一个节点后欠款从 33,527 涨到 123,273）。
       `effective_nodes` 只用于「逾期判定 / 展示 / 时效起算日」，两者职责不同、不能合并。
    """
    nodes = list(nodes or ())
    detail = [n for n in nodes
              if str(getattr(n, "desc", "") or "").strip() != SUMMARY_NODE_DESC]
    counted = detail if detail else nodes
    base = _dec(getattr(c, "amount", "")) or _dec(getattr(c, "amount_cy", ""))
    _paid = sum((n.paid_amount for n in counted
                 if not is_retention(getattr(n, "desc", ""))), Decimal("0"))
    manual = [n for n in nodes if str(getattr(n, "source", "") or "") == "manual"]
    if manual:
        imported = [n for n in detail if str(getattr(n, "source", "") or "") != "manual"]
        imp = [n for n in imported if not is_retention(getattr(n, "desc", ""))]
        if imp:
            paid_imported = sum((n.paid_amount for n in imp), Decimal("0"))
        else:
            summary = [n for n in nodes
                       if str(getattr(n, "desc", "") or "").strip() == SUMMARY_NODE_DESC
                       and str(getattr(n, "source", "") or "") != "manual"]
            paid_imported = (sum((n.paid_amount for n in summary), Decimal("0")) if summary
                             else _dec(getattr(c, "paid_amount", "")))
        paid_manual = sum((n.paid_amount for n in manual
                           if not is_retention(getattr(n, "desc", ""))), Decimal("0"))
        _paid = paid_imported + paid_manual
    if not counted:
        _paid = _dec(getattr(c, "paid_amount", ""))
    if base > 0:
        unpaid = max(Decimal("0"), base - _paid)
    else:
        unpaid = sum((n.unpaid for n in counted
                      if not is_retention(getattr(n, "desc", ""))), Decimal("0"))
    return {"unpaid": unpaid, "paid": _paid, "base": base, "has_nodes": bool(counted)}


def overdue_days_text(node: "ReceivableNode", contract: "Contract",
                      today: "date | None" = None) -> str:
    """逾期天数的**展示文案**（用户 2026-10-16 口径，界面/文书/切片三处共用）。

    ① 有竣工验收报告时间（或节点自带应付日）→ 具体「N」天；
    ② 已竣工但**未登记竣工验收报告时间** → 「天数不详」（不猜天数）；
    ③ 未逾期 → "0"。

    ⚠️ 与 node_overdue_days 的区别：后者返回 int（无日期时 0），会把「天数不详」和
       「逾期 0 天」混为一谈（都是 0）→ 展示层必须用本函数才能区分这两种情形。
    """
    if not node_is_overdue(node, contract, today):
        return "0"
    if resolve_due_date(node, contract) is None:
        return "天数不详"
    return str(node_overdue_days(node, contract, today))


@dataclass
class ActionRecord:
    action_id: str
    contract_id: str
    node_id: str
    action_type: str
    plan_date: date
    done_date: date | None = None
    executor: str = "HUMAN"      # HUMAN | AGENT_DRAFT
    statute_interrupt: bool = False
    confirmed_by: str | None = None
    note: str = ""
    attachment: str = ""         # 备注附件文件名（PDF 等，落在 附件/<合同编号>/，2026-10-19 新增）
    # 2026-11-20：所属合同的**内部主键**（= contract.id）。编号允许重复（两池各一份、
    # 跨企业同编号），归户/裁权必须用它；0 表示这行是老数据或 CSV 回退，才按编号兜底。
    contract_ref: int = 0

    @property
    def interrupt_effective(self) -> bool:
        """时效中断计入硬条件：done_date 非空且 confirmed_by 非空（设计 §9.1）。"""
        return bool(self.statute_interrupt and self.done_date and self.confirmed_by)


@dataclass
class Alert:
    alert_id: str
    kind: str                    # OVERDUE_NEW | LEVEL_UP | STATUTE | INSTALLMENT_BREACH
    severity: int                # 3=红 / 2=黄 / 1=蓝
    contract_id: str
    node_id: str | None
    message: str
    suggested_action: str        # SOP 锚点 + 模板名

    def to_dict(self) -> dict:
        return {"alert_id": self.alert_id, "kind": self.kind, "severity": self.severity,
                "contract_id": self.contract_id, "node_id": self.node_id,
                "message": self.message, "suggested_action": self.suggested_action}


@dataclass
class MirrorState:
    contract_id: str
    rel_path: str
    sha256_local: str
    synced_at: datetime | None = None
    ima_ref: str | None = None
    status: str = "LOCAL_ONLY"   # LOCAL_ONLY | SYNCED | DIVERGED


@dataclass
class Ledger:
    contracts: list[Contract] = field(default_factory=list)
    receivables: list[ReceivableNode] = field(default_factory=list)
    actions: list[ActionRecord] = field(default_factory=list)
    # 查找索引（2026-11-10）：原来 contract() / nodes_of() 每次都线性扫全表，
    # 一万条合同跑列表页就是 O(n²)——实测 1 万条 contract_brief 耗时 7.9 秒。
    # 这里按列表长度做版本号，长度一变就重建（读路径不改列表，写路径重建后自然失效）。
    _index_ver: tuple | None = field(default=None, init=False, repr=False, compare=False)
    _by_cid: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    # 2026-11-13：按**内部主键**的索引。源表编号允许重复（两组真实重复：CY-JL-2020-009、
    # CY-QZ-2022-001），编号索引会让后者覆盖前者 → 列表里两条显示同一条、节点互相串。
    # 编号索引保留（按编号打开的旧接口仍要用），但列表/节点一律走 id。
    _by_id: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _nodes_by: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _nodes_by_ref: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _acts_by: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _acts_by_ref: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    def _index(self):
        ver = (len(self.contracts), len(self.receivables), len(self.actions))
        if self._index_ver != ver:
            self._by_cid = {}
            self._by_id = {}
            for c in self.contracts:
                self._by_cid[c.contract_id] = c          # 编号重复时仍是后者胜，仅作兜底
                if getattr(c, "id", 0):
                    self._by_id[int(c.id)] = c
            nodes: dict[str, list[ReceivableNode]] = {}
            nodes_ref: dict[int, list[ReceivableNode]] = {}
            for r in self.receivables:
                nodes.setdefault(r.contract_id, []).append(r)
                if getattr(r, "contract_ref", 0):
                    nodes_ref.setdefault(int(r.contract_ref), []).append(r)
            acts: dict[str, list[ActionRecord]] = {}
            acts_ref: dict[int, list[ActionRecord]] = {}
            for a in self.actions:
                acts.setdefault(a.contract_id, []).append(a)
                if getattr(a, "contract_ref", 0):
                    acts_ref.setdefault(int(a.contract_ref), []).append(a)
            self._nodes_by = nodes
            self._nodes_by_ref = nodes_ref
            self._acts_by = acts
            self._acts_by_ref = acts_ref
            self._index_ver = ver
        return self._by_cid, self._nodes_by, self._acts_by

    def contract(self, cid: str) -> Contract:
        """按**编号**取合同。编号可能重复（源表就这样），此时返回的是其中一条 ——
        只用于"按编号打开"的旧接口；列表/节点等需要精确的场景请用 `contract_by_id`。"""
        by_cid, _, _ = self._index()
        c = by_cid.get(cid)
        if c is None:
            raise LedgerError("bad_row", f"合同不存在: {cid}")
        return c

    def contract_by_id(self, ref) -> Contract | None:
        """按内部主键取合同（2026-11-13）。ref 非法或不存在返回 None，不抛异常。"""
        self._index()
        try:
            return self._by_id.get(int(ref))
        except (TypeError, ValueError):
            return None

    def nodes_of(self, cid: str) -> list[ReceivableNode]:
        """按**编号**取节点。编号重复时两份合同的节点会混在一起 —— 精确场景用 `nodes_of_ref`。"""
        _, nodes, _ = self._index()
        return list(nodes.get(cid, ()))

    def nodes_of_ref(self, ref) -> list[ReceivableNode]:
        """按内部主键取节点（2026-11-13）；没有 ref（CSV 模式）时返回空列表。"""
        self._index()
        try:
            return list(self._nodes_by_ref.get(int(ref), ()))
        except (TypeError, ValueError):
            return []

    def effective_nodes(self, contract) -> list[ReceivableNode]:
        """这份合同**算数**的节点清单 —— 全系统唯一取法（2026-11-26）。

        规则（用户 2026-10-22 口径）：导入时自动生成一个「合同款」汇总节点装着整份合同的钱；
        一旦有人在界面上拆出明细（预付款/进度款/结算…），汇总节点就成了重复的老账 ——
        明细全收清后它仍留着整份未收（实测：5 个明细全 PAID，汇总仍欠 23,678,299.73）。
        所以「有明细就排除汇总节点，没明细才用汇总节点」。

        ⚠️ **只给「哪些节点参与逾期判定 / 展示 / 起算日」用，不要拿它算金额**。
           金额一律走 `contract_money(c, 全部节点)` —— 它内部要区分导入侧已收与手工追加，
           拿不到汇总节点就会让源表原有已收凭空消失（2026-11-06 实测：欠款 33,527 → 123,273）。

        拿不到 id 的老数据（CSV 回退）按编号兜底，与 `nodes_of_ref` 同一套回退。
        """
        try:
            ref = int(getattr(contract, "id", 0) or 0)
        except (TypeError, ValueError):
            ref = 0
        nodes = (self.nodes_of_ref(ref) if ref
                 else self.nodes_of(getattr(contract, "contract_id", "") or ""))
        detail = [n for n in nodes if str(getattr(n, "desc", "") or "").strip() != SUMMARY_NODE_DESC]
        return detail if detail else list(nodes)

    def actions_of(self, cid: str) -> list[ActionRecord]:
        _, _, acts = self._index()
        return list(acts.get(cid, ()))

    def actions_of_ref(self, ref) -> list[ActionRecord]:
        """按内部主键取催收动作（2026-11-26）；编号重复时不会串到另一份合同。"""
        self._index()
        try:
            return list(self._acts_by_ref.get(int(ref), ()))
        except (TypeError, ValueError):
            return []

    def last_interrupt(self, cid: str) -> ActionRecord | None:
        eff = [a for a in self.actions_of(cid) if a.interrupt_effective]
        return max(eff, key=lambda a: a.done_date) if eff else None

    def last_interrupt_ref(self, contract) -> ActionRecord | None:
        """最近一次**有效时效中断**（按内部主键归户）。

        与 `last_interrupt(编号)` 的区别：两池各存一份同编号合同时，按编号会把另一池的
        催收动作算进本合同的时效中断 —— 起算日一错，时效天数就错（2026-11-26 收口）。
        没有 ref 的老行回落编号，行为与改前一致。
        """
        try:
            ref = int(getattr(contract, "id", 0) or 0)
        except (TypeError, ValueError):
            ref = 0
        acts = (self.actions_of_ref(ref) if ref
                else self.actions_of(getattr(contract, "contract_id", "") or ""))
        eff = [a for a in acts if a.interrupt_effective]
        return max(eff, key=lambda a: a.done_date) if eff else None



def _read_csv(path: Path, cols: list[str]) -> list[dict]:
    """读一张台账表（主键为空则报错）。

    2026-10-23 P1：**统一改走 `repo.read_table`** —— 这是全系统最主要的读取路径
    （`load_ledger()` 就是靠它读四张表的），走这里才谈得上"唯一入口"。
    `repo` 在函数内**延迟导入**，避免 ledger ←→ repo 循环导入。
    """
    import repo                                    # 延迟导入，避免循环
    if not path.exists():
        raise LedgerError("missing_file", str(path))
    # normalize=False：保持本函数**原来的**语义（原样 DictReader，不把 None 变空串）
    rows = repo.read_table(path, normalize=False)
    for i, row in enumerate(rows, start=2):
        if row.get(cols[0]) in (None, ""):
            raise LedgerError("bad_row", f"{path.name} 第{i}行主键为空")
    return rows


def _csv_header(path: Path) -> list[str]:
    """读 CSV 的表头（原样，去 BOM/首尾空白）。文件缺失返回 []（附属容错优先）。"""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        r = csv.reader(f)
        try:
            head = next(r)
        except StopIteration:
            return []
    return [str(c).strip() for c in head if str(c).strip()]


# ================================================================ 动态列注册表（2026-10-20）
# 用户口径（逐字）：「导入的数据自动扩容表头/多个展示栏的列+筛选功能/填充表/合同节点表的栏也
# 自动扩容，不填写再提交就是空白」。导入时台账没有的新表头列不再丢弃 —— 注册为动态列，
# 成为真实台账列（可写、可筛、可展示、可写回）。注册表落 `台账/_ext_cols.json`。
# 结构：{"contracts": [{key,label,col_index}...], "receivables": [...]}。
#   key = `x{序号}`（序号全局递增、跨批次稳定）；label = 源表头原文；col_index = 源表列序。
# 与 `_header_map.json`（源表头快照）不同：它是「源表 → 台账」的映射快照（会随导入被覆盖），
# 动态列注册表是**持久台账 schema 扩展**，只增不减（已写入的值不能被历史导入冲掉）。
# 2026-11-18：`_ext_cols.json` 这个文件名常量已删 —— 注册表只存 `ext_col` 表，不再落盘。


def _pool_of_dir(ledger_dir: Path | None = None) -> str:
    """表目录 → 池 key。2026-11-27 起作用域的唯一入口（库已下线，目录只用来认池）。"""
    import repo_db
    base = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    try:
        return repo_db.pool_of(base / "contracts.csv")
    except Exception:
        return "ledger"


def _pool_company(pool: str) -> str:
    """池的企业归属；多企业同名池时返回空（读取按池全取，靠行级权限过滤）。"""
    import repo_db
    try:
        return repo_db.pool_scope(pool)
    except Exception:
        return ""


_EXT_LABEL_CACHE: dict[str, dict[str, str]] = {}


def clear_ext_col_cache() -> None:
    """动态列映射缓存失效。写表头映射/导入注册新列后必须调用（2026-11-24）。"""
    _EXT_LABEL_CACHE.clear()


def ext_col_map(pool_key: str = "", company_id: str = "") -> dict[str, str]:
    """(企业, 池) → `{规范化表头名: 动态列 key}`，同名列取**先注册**的那个（id 最小）。

    🚨 2026-11-24 事故（本地实测）：动态列 key（`x1..xN`）是**按库编号**的，同一个表头名
    在两个库里可能落在不同 xN —— 本地 2 个库里有 17 个这样的列，例如「未收款」
    库1=`x21`、库2=`x15`。所以「表头名 → key」**必须带作用域**。
    2026-11-27：作用域从 lib_id 换成 (company_id, pool_key)。一池一库一一对应，
    xN 编号含义完全不变，`extra` 不需要迁移。

    传空 pool_key 保留旧的"跨池首个命中"语义，**只准导入预演**（表头还没归属任何池）使用；
    其余场合一律用 `Contract.col(header)`（作用域跟着对象走，忘不掉）。

    2026-11-18 起注册表只存 `ext_col` 表，不再有 `_ext_cols.json` 兜底。
    """
    pool = str(pool_key or "").strip()
    cid = str(company_id or "").strip()
    ck = f"{cid}|{pool}"
    hit = _EXT_LABEL_CACHE.get(ck)
    if hit is not None:
        return hit
    out: dict[str, str] = {}
    try:
        import repo_db
        where, args = ["tbl='contracts'"], []
        if pool:
            where.append("pool_key=%s")
            args.append(pool)
            if cid:
                where.append("company_id=%s")
                args.append(cid)
        if pool:
            rows = repo_db.db.rows(
                "SELECT col_key, label FROM ext_col WHERE " + " AND ".join(where)
                + " ORDER BY id", tuple(args))
        else:
            # 同名列取先注册的那个（= 第一列的 key）。不能按 col_index 排：那是"登记时的列位"，
            # 表头换序后已过时（实测会把第二列排到前面）。
            rows = repo_db.db.rows(
                "SELECT col_key, label FROM ext_col WHERE tbl='contracts' "
                "ORDER BY company_id, pool_key, id")
        for r in rows:
            label = re.sub(r"\s+", "", str(r.get("label") or ""))
            if label and label not in out:
                out[label] = str(r.get("col_key") or "")
    except Exception:
        out = {}
    _EXT_LABEL_CACHE[ck] = out
    return out


def load_ext_cols(ledger_dir: Path | None = None) -> dict:
    """读动态列注册表 → {表名: [{key,label,col_index}]}。缺失/损坏 → 空（附属容错优先，绝不抛错）。

    2026-11-18：删掉"库读不到就读 `_ext_cols.json`"的兜底。那份 json 从 11-14 搬进
    `ext_col` 表以后就不再写了，兜底分支永远读到空，只是让人误以为还有文件模式。
    现在唯一来源就是 `ext_col` 表。

    2026-11-27：作用域按 (企业, 池)。企业取不到（多企业同名池）时退化为只按池 ——
    动态列定义是同池共用的，多读几行不会串值，最差是多出几个候选列。
    """
    try:
        import repo_db
        pool = _pool_of_dir(ledger_dir)
        cid = _pool_company(pool)
        if not pool:
            return {}
        where, args = ["pool_key=%s"], [pool]
        if cid:
            where.append("company_id=%s")
            args.append(cid)
        rows = repo_db.db.rows(
            "SELECT tbl, col_key, label, col_index FROM ext_col WHERE "
            + " AND ".join(where) + " ORDER BY tbl, col_index, id", tuple(args))
    except Exception:
        return {}
    out: dict = {}
    for row in rows:
        table_name = str(row.get("tbl") or "").strip()
        column_key = str(row.get("col_key") or "").strip()
        if table_name not in ("contracts", "receivables") or not column_key:
            continue
        out.setdefault(table_name, []).append({
            "key": column_key,
            "label": str(row.get("label") or "").strip(),
            "col_index": int(row.get("col_index") or 0)})
    return out


def save_ext_cols(data: dict, ledger_dir: Path | None = None) -> None:
    """写动态列注册表 —— 只写 `ext_col` 表（2026-11-18 起不再写 json）。

    附属产物，失败静默：列的中文名丢了不影响主数据。
    """
    import repo_db
    pool = _pool_of_dir(ledger_dir)
    cid = _pool_company(pool)
    if not pool or not cid:
        # 多企业同名池时无法定位写哪一份 —— 宁可这一批列名不落，也不写串企业。
        return
    ext_rows = []
    for table in ("contracts", "receivables"):
        for item in (data.get(table) or []):
            column_key = str(item.get("key", "") or "").strip()
            if not column_key:
                continue
            ext_rows.append((cid, pool, table, column_key[:32],
                             str(item.get("label", "") or "")[:255] or None,
                             int(item.get("col_index", 0) or 0)))
    with repo_db.db.tx() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ext_col WHERE company_id=%s AND pool_key=%s", (cid, pool))
            if ext_rows:
                cur.executemany(
                    "INSERT INTO ext_col (company_id, pool_key, tbl, col_key, label, col_index) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", ext_rows)


def ext_col_keys(ledger_dir: Path | None = None) -> dict:
    """动态列 key → 中文标签 的映射（合并 contracts + receivables 两表，key 全局唯一）。"""
    out: dict[str, str] = {}
    for items in load_ext_cols(ledger_dir).values():
        for it in items:
            out[it["key"]] = it["label"] or it["key"]
    return out


def ext_cols_of(table: str, ledger_dir: Path | None = None) -> list[dict]:
    """某张表的动态列（按 col_index 排序）；`table` = contracts | receivables。"""
    items = load_ext_cols(ledger_dir).get(table, [])
    return sorted(items, key=lambda it: (it.get("col_index", 0), it.get("key", "")))


def merge_ledger_header(base: list[str], path: Path, ext_keys: list[str] | None = None) -> list[str]:
    """写盘表头 = 固定列 `base` + 现有 CSV 里已存在的动态列（并集上显式传入的 ext_keys）。

    只增不减：动态列一旦落盘就不能因为某次写盘没带它而丢列。rows 为 dict 时
    `write_csv_atomic` 按本表头取键、缺键写空 —— 新建行没填动态列即写空，正好符合
    「没填就空白」口径。
    """
    existing = _csv_header(path)
    ext = [c for c in existing if c and c not in base]
    if ext_keys:
        for k in ext_keys:
            if k and k not in ext:
                ext.append(k)
    return base + ext


# ============================================================ 池（2026-11-27 库概念下线）
# 历史沿革：2026-10-24 曾在一个池下再分「库」（＝一张工作表一个库），目录形如
# `池根/库/<库名>/`。实际使用中始终是一池一库（线上 lib 表只有 2 行），
# 这一层除了多一次 JOIN、多一处目录依赖，不产生任何信息，2026-11-27 彻底去掉。
# 现在一个池 = 一个数据容器，池 key（ledger / main / pN）直接存在 `contract.pool_key`。
LIB_DIR_NAME = "库"          # 仅用于识别**历史目录**（迁移脚本 / 兼容旧路径）


def pool_lib_root(ledger_dir: Path | str) -> Path:
    """历史库目录（`池根/库`）。2026-11-27 起只给历史脚本认路用，运行时不再依赖。"""
    return Path(ledger_dir) / LIB_DIR_NAME


def lib_dirs(ledger_dir: Path | str) -> list[Path]:
    """**只剩池目录本身**（不再展开库）。

    保留这个函数是为了让 server 里十几处「遍历库目录」的循环自动收敛成一个池 ——
    数据早就在 MySQL 里，磁盘上有没有 `库/` 目录跟读不读得到数据毫无关系
    （这正是 2026-11-27 之前必须先建空目录 `ensure_lib_dir` 的病根）。
    """
    return [Path(ledger_dir)]


def list_libs(ledger_dir: Path | str) -> list[str]:
    """库名列表 —— 恒为空（库概念已下线）。保留给「有没有库」的判断点。"""
    return []


def _iter_rows(ledger_dir: Path, fname: str, cols: list[str], unscoped: bool = False):
    """读一个池的数据行。

    2026-11-27：**只读一次池**。原来这里 `for dd in lib_dirs(...)` 遍历「池根 + 各库」，
    是因为 CSV 时代数据按库分目录落盘；现在作用域是 `contract.pool_key`，
    遍历目录只会把同一个池读两遍（池根+库目录都归到同一 pool）。
    这是整个读链的底座 —— 改这一处，load_ledger / 概览 / 队列等全部跟着走。

    🚨 2026-11-10 权限收口（用户口径「所有数据从一个出口出去」）：
    这里原来写死 `unscope=True`，等于**绕过了 repo 的唯一权限门** ——
    于是每个接口都得自己再筛一遍（40 多个接口 × 各写一遍），漏一个就漏数据。
    现在默认**按身份过滤**，只有写路径（写锁内）和权限判定内部才传 `unscoped=True`。
    """
    import repo
    table = fname[:-4] if fname.endswith(".csv") else fname
    yield from repo.read_table(Path(ledger_dir) / fname, table, unscope=unscoped)


def safe_name(s: str) -> str:
    """档案键 / 目录名安全化：去掉文件系统非法字符与路径分隔符。

    2026-11-16：这条规则以前有**三份实现**（server.py、generate_dashboard.py、前端 safeKey），
    靠注释互相约定"必须一致"。现在只有这一份，服务端全部 import 它；
    前端 `safeKey()` 因为跨语言无法共用，保留一份并在注释里指回这里。

    合同编号**留空**登记时，用「项目名称」当档案键：键必须非空，因为它同时是主键、
    文书落盘目录名与节点/动作外键。
    """
    return re.sub(r'[\\/:*?"<>|]+', "_", str(s or "").strip()) or "未命名项目"


def merge_ledgers(a: "Ledger", b: "Ledger") -> "Ledger":
    """两个池的台账合并成一份（合算口径）。合同/节点/动作三段直接拼接 ——
    两个池的键空间不同（`CY-####` vs `num{n}` / 源表自带编号），不会撞主键；
    动作 id 由 contract_id 派生，同样不撞。"""
    return Ledger(contracts=a.contracts + b.contracts,
                  receivables=a.receivables + b.receivables,
                  actions=a.actions + b.actions)


def load_ledger(ledger_dir: Path | None = None, unscoped: bool = False) -> Ledger:
    """读一个池/库的台账。

    `unscoped=False`（默认）按当前身份过滤，与 `repo.read_table` 同一套判据；
    写路径（写锁内会自动 unscope）与内部判定需要全量时显式传 True。
    """
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    led = Ledger()
    # 2026-11-27：`pool_key` 是读出来的**定位信息**，不是源表列 —— 必须挡在 extra 外面，
    # 否则会混进动态列清单（旧的 `_lib` / `lib_id` 之前就一直混在里面，前端按注册表渲染才没露出来）。
    fixed = set(CONTRACT_COLS) | {"pool_key", "lib_id", "_lib"}
    for r in _iter_rows(d, "contracts.csv", CONTRACT_COLS, unscoped=unscoped):
        led.contracts.append(Contract(
            id=int(r.get("id") or 0),   # 2026-11-12：内部主键，编号可重复
            contract_id=r["contract_id"].strip(), name=r.get("name", ""),
            counterparty=r.get("counterparty", ""), cp_type=r.get("cp_type", "SME"),
            amount=_dec(r.get("amount")), sign_date=_d(r.get("sign_date")),
            delivery_date=_d(r.get("delivery_date")), acceptance_date=_d(r.get("acceptance_date")),
            pay_term_days=_i(r.get("pay_term_days")),
            interest_clause=r.get("interest_clause") or None,
            dispute_clause=r.get("dispute_clause") or "LITIGATION",
            arbitrator=r.get("arbitrator") or None,
            status=r.get("status") or "ACTIVE",
            amount_type=(r.get("amount_type") or "").strip() or "固定",
            progress=(r.get("progress") or "").strip(),
            source=(r.get("source") or "").strip(),
            # 2026-10-17：导入表全量表头的 12 个扩展列（原样读，缺列 → 空串）
            seq=(r.get("seq") or "").strip(), proj_type=(r.get("proj_type") or "").strip(),
            amount_all=(r.get("amount_all") or "").strip(),
            amount_cy=(r.get("amount_cy") or "").strip(),
            paid_amount=(r.get("paid_amount") or "").strip(),
            invoice_unpaid=(r.get("invoice_unpaid") or "").strip(),
            unpaid_by_contract=(r.get("unpaid_by_contract") or "").strip(),
            unpaid_by_invest=(r.get("unpaid_by_invest") or "").strip(),
            collect_rate=(r.get("collect_rate") or "").strip(),
            collect_rate_actual=(r.get("collect_rate_actual") or "").strip(),
            invoice_count=(r.get("invoice_count") or "").strip(),
            zone=(r.get("zone") or "").strip(),
            company_id=(r.get("company_id") or "").strip(),
            # 2026-11-20：5 个新字段（原合同额 / 最后开票日 / 省市区）
            amount_orig=(r.get("amount_orig") or "").strip(),
            last_invoice_date=(r.get("last_invoice_date") or "").strip(),
            province=(r.get("province") or "").strip(),
            city=(r.get("city") or "").strip(),
            district=(r.get("district") or "").strip(),
            # 2026-11-21：原文列（显示回落用，计算层不读）。写路径要带着它们才知道
            # 这一格原本写的是「待定」还是数字，所以 repo_db 读出来会一并带上。
            amount_raw=(r.get("amount_raw") or "").strip(),
            sign_date_raw=(r.get("sign_date_raw") or "").strip(),
            delivery_date_raw=(r.get("delivery_date_raw") or "").strip(),
            acceptance_date_raw=(r.get("acceptance_date_raw") or "").strip(),
            last_invoice_date_raw=(r.get("last_invoice_date_raw") or "").strip(),
            pay_term_days_raw=(r.get("pay_term_days_raw") or "").strip(),
            # 2026-10-20：动态列（台账里 CONTRACT_COLS 之外出现的列）原样收进 extra
            # 2026-11-21：`*_raw` 是原文列，不是动态列 —— 混进 extra 会让它出现在
            # 动态列清单里（前端按注册表渲染，暂时看不出，但定义已经脏了）。
            extra={k: (v or "") for k, v in r.items()
                   if k and k not in fixed and not k.endswith("_raw")},
            # 2026-11-24：库 id（动态列作用域），取 `Contract.col()` 时用
            # 2026-11-27：池（动态列作用域），取 `Contract.col()` 时用
            pool_key=(r.get("pool_key") or "").strip()))
    for r in _iter_rows(d, "receivables.csv", RECEIVABLE_COLS, unscoped=unscoped):
        rfixed = set(RECEIVABLE_COLS)
        led.receivables.append(ReceivableNode(
            node_id=r["node_id"].strip(), contract_id=r["contract_id"].strip(),
            contract_ref=_to_ref(r.get("contract_ref")),
            desc=r.get("desc", ""), amount=_dec(r.get("amount")),
            due_date=_d(r.get("due_date")), invoice_no=r.get("invoice_no") or None,
            request_date=_d(r.get("request_date")),
            status=r.get("status") or "NOT_DUE", paid_amount=_dec(r.get("paid_amount")),
            source=(str(r.get("source") or "").strip() or "import"),
            extra={k: (v or "") for k, v in r.items() if k and k not in rfixed}))
    seen: set[str] = set()
    for r in _iter_rows(d, "actions.csv", ACTION_COLS, unscoped=unscoped):
        aid = r["action_id"].strip()
        if aid in seen:
            raise LedgerError("dup_action_id", aid)
        seen.add(aid)
        led.actions.append(ActionRecord(
            action_id=aid, contract_id=r["contract_id"].strip(), node_id=r.get("node_id", ""),
            action_type=r.get("action_type", ""), plan_date=_d(r.get("plan_date")),
            done_date=_d(r.get("done_date")), executor=r.get("executor", "HUMAN"),
            statute_interrupt=str(r.get("statute_interrupt", "")).strip().lower() in ("true", "1", "yes"),
            confirmed_by=r.get("confirmed_by") or None, note=r.get("note", ""),
            attachment=(r.get("attachment") or "").strip(),
            contract_ref=_to_ref(r.get("contract_ref"))))
    return led


def save_receivables(led: Ledger, ledger_dir: Path | None = None) -> None:
    """【已废弃 2026-11-27】节点状态改为请求时现算（`node_status`），不再落库。

    保留函数只为历史脚本 import 不炸。⚠️ 它是**整表覆写**，与网页端同时写会互相吞行
    （2026-10-15 全量自检复现过丢数据）；真要恢复调用，先确认没有并发写入方。
    原 docstring：仅巡检引擎状态推进可调用（Agent 无此权限）。

    ⚠️ 必须整段持锁 + 原子落盘：巡检是**子进程**，网页在同一时刻也可能在登记/导入，
    两边整表覆写会互相吞掉对方刚写的行（2026-10-15 全量自检复现的丢数据缺陷）。
    ⚠️ 2026-10-20：表头用 merge_ledger_header 保留动态列（只增不减）；行写 dict，
      动态列从 node.extra 原样带出（没填即写空），避免巡检把导入的动态列整列抹掉。"""
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    path = d / "receivables.csv"
    with ledger_write_lock(d):
        header = merge_ledger_header(RECEIVABLE_COLS, path)
        rows = []
        for r in led.receivables:
            row = {"node_id": r.node_id, "contract_id": r.contract_id, "desc": r.desc,
                   "amount": _fmt_dec(r.amount), "due_date": _fmt_date(r.due_date),
                   "invoice_no": r.invoice_no or "", "request_date": _fmt_date(r.request_date),
                   "status": r.status, "paid_amount": _fmt_dec(r.paid_amount)}
            row.update(getattr(r, "extra", {}) or {})
            rows.append(row)
        write_csv_atomic(path, header, rows)


def load_mirror_state(ledger_dir: Path | None = None) -> list[MirrorState]:
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    p = d / "mirror_state.csv"
    if not p.exists():
        return []
    import repo                                    # 延迟导入，避免循环
    out = []
    for r in repo.read_table(p):
        out.append(MirrorState(
            contract_id=r["contract_id"], rel_path=r["rel_path"],
            sha256_local=r.get("sha256_local", ""),
            synced_at=datetime.fromisoformat(r["synced_at"]) if r.get("synced_at") else None,
            ima_ref=r.get("ima_ref") or None, status=r.get("status", "LOCAL_ONLY")))
    return out


def save_mirror_state(states: list[MirrorState], ledger_dir: Path | None = None) -> None:
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    with ledger_write_lock(d):
        write_csv_atomic(d / "mirror_state.csv", MIRROR_COLS, [
            [m.contract_id, m.rel_path, m.sha256_local,
             m.synced_at.isoformat(sep=" ") if m.synced_at else "",
             m.ima_ref or "", m.status]
            for m in states
        ])


def sha1_key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:8]


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def write_pending_alerts(alerts: list[Alert], ledger_dir: Path | None = None) -> Path:
    """巡检产物：待 Agent 消费的 Alert 队列（每次巡检覆盖重建）。原子写，避免半截 JSON。"""
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    out = d / "alerts_pending.json"
    text = json.dumps(
        {"generated_at": datetime.now().isoformat(timespec="seconds"),
         "alerts": [a.to_dict() for a in alerts]},
        ensure_ascii=False, indent=2)
    with ledger_write_lock(d):
        write_text_atomic(out, text)
    return out
