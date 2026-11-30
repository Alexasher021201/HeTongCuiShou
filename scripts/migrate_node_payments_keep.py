# -*- coding: utf-8 -*-
"""node_payment 明细迁移（保留既有收款明细）—— 节点重建的唯一入口，**没有第二套脚本**。

为什么需要这个脚本
------------------
老脚本 `migrate_node_v2.py` **已于 2026-11-24 删除**（它第 127 行 `TRUNCATE node_payment`
会清掉真实回款，留着迟早有人跑；功能本脚本全覆盖）。为什么不能那样清：
· 明细里有**逐笔**金额 / 到账日期 / 备注 / 操作人，重导源表**拿不回来**
  （源表只有「已回款金额」一个汇总数，导入只能生成一条"期初"汇总行）；
· 不清合同直接重导＝纯追加，合同会翻倍；
· 所以走老流程每次都复发"回款丢失"。

本脚本的口径（2026-11-24 14:30 用户拍板）
----------------------------------------
① 先快照：把 node_payment 全部明细 + node 全量行 + 合同 id 映射落成 JSON（只写 `临时/`，不碰业务表）；
② 清节点（`clear-node`，需 --yes）：**只 TRUNCATE node**，绝不清 node_payment、不清合同；
③ 界面正常导入新表（`_normalize_node_ids()` 会把 node_id 补成 `{编号}#{contract.id}-{序号}`）；
④ 对账 `plan`：把每笔快照明细映射到**新的** (contract_ref, node_id)，逐笔列出映射结果；
⑤ 挂回 `apply`：只 UPDATE 需要改的合同/节点引用，不删不重插，避免翻倍；
⑥ 校验 `verify`：条数 / 金额合计 / 孤儿 0 / node.paid_amount = 明细合计 / 合同 4 个金额列；
⑦ `rollback`：用快照把 node + node_payment 整表还原（清节点后就后悔时用）。

映射优先级（`plan` / `apply` 共用）
----------------------------------
T1 同一个 (contract_ref, node_id) 直接命中；
T2 同合同编号 + 同序号后缀（合同 id 变了但节点顺序没变）；
T3 同合同编号 + 旧节点 (描述, 金额, 应付日) 在新节点里唯一命中；
T4 都不中 → 孤儿，`apply` 默认拒绝执行（--force 才跳过并记账）。

用法
----
    python scripts/migrate_node_payments_keep.py status
    python scripts/migrate_node_payments_keep.py snapshot
    python scripts/migrate_node_payments_keep.py clear-node --dir <快照目录> --yes
    python scripts/migrate_node_payments_keep.py plan  --dir <快照目录>
    python scripts/migrate_node_payments_keep.py apply --dir <快照目录> --yes
    python scripts/migrate_node_payments_keep.py verify --dir <快照目录>
    python scripts/migrate_node_payments_keep.py rollback --dir <快照目录> --yes

    --db <库名>   指定目标库（演练用，默认取 `启动合同管理系统.bat` 里的 HTCS_DB_NAME）
    --yes         真正写入；不带一律 dry-run
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parent.parent
STAGE_ROOT = ROOT / "临时" / "node_payment_migration"
NODE_COLS = ("id", "contract_ref", "node_id", "desc_text", "amount", "due_date",
             "due_date_raw", "invoice_no", "request_date", "status", "paid_amount",
             "paid_attachment", "source", "is_retention", "extra")
PAY_COLS = ("id", "contract_ref", "node_id", "amount", "paid_date", "note",
            "created_by", "created_at")


# ---------------------------------------------------------------- 连接 / 参数
def _bat_env() -> dict:
    raw = (ROOT / "启动合同管理系统.bat").read_bytes().decode("gbk", "ignore")
    return {m.group(1): m.group(2).strip()
            for m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", raw, re.M)}


def _arg(name: str, default: str = "") -> str:
    argv = sys.argv
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            return argv[i + 1]
    return default


YES = "--yes" in sys.argv
FORCE = "--force" in sys.argv
DB_NAME = _arg("--db") or os.environ.get("HTCS_DB_NAME") or _bat_env().get("HTCS_DB_NAME", "htcs")

# 目标库只认一个源：脚本自己的连接、以及下面复用 server 的重算口径，都读同一组环境变量。
# 不写这一句的话，`--db 演练库` 时 server 侧的 `_sync_contract_money_bulk` 还会连回默认库，
# 等于一边演练一边改真库（实测踩过：ModuleNotFoundError 挡住之前先改到了这里）。
for _k, _v in _bat_env().items():
    os.environ.setdefault(_k, _v)
os.environ["HTCS_DB_NAME"] = DB_NAME
os.environ.setdefault("HTCS_DB", "mysql")


def connect(autocommit: bool = True):
    env = _bat_env()
    return pymysql.connect(
        host=os.environ.get("HTCS_DB_HOST") or env.get("HTCS_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("HTCS_DB_PORT") or env.get("HTCS_DB_PORT", "3317")),
        user=os.environ.get("HTCS_DB_USER") or env.get("HTCS_DB_USER", "htcs"),
        password=os.environ.get("HTCS_DB_PASSWORD") or env.get("HTCS_DB_PASSWORD", ""),
        database=DB_NAME, charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor, autocommit=autocommit)


def _q(cur, sql: str, args=()) -> list[dict]:
    cur.execute(sql, args)
    return list(cur.fetchall())


def _one(cur, sql: str, args=()):
    rows = _q(cur, sql, args)
    return list(rows[0].values())[0] if rows else None


def _dec(v) -> Decimal:
    if v is None or v == "":
        return Decimal("0")
    return Decimal(str(v))


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def _fingerprint(rows: list[dict], cols) -> str:
    h = hashlib.sha256()
    for r in sorted(rows, key=lambda x: int(x["id"])):
        h.update("|".join(_s(r.get(c)) for c in cols).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _read_snapshot(d: Path) -> tuple[dict, list[dict], list[dict], list[dict]]:
    man = json.loads((d / "manifest.json").read_text("utf-8"))
    pays = json.loads((d / "payments.json").read_text("utf-8"))
    nodes = json.loads((d / "nodes.json").read_text("utf-8"))
    cons = json.loads((d / "contracts.json").read_text("utf-8"))
    return man, pays, nodes, cons


def _latest_dir() -> Path | None:
    if not STAGE_ROOT.exists():
        return None
    dirs = sorted([p for p in STAGE_ROOT.iterdir() if (p / "manifest.json").exists()])
    return dirs[-1] if dirs else None


def _stage_dir() -> Path:
    d = _arg("--dir")
    p = Path(d) if d else _latest_dir()
    if not p or not (p / "manifest.json").exists():
        raise SystemExit("找不到快照目录，先跑 snapshot，或用 --dir 指定")
    return p


# ---------------------------------------------------------------- 只读体检
def cmd_status() -> int:
    c = connect()
    cur = c.cursor()
    print(f"目标库：{DB_NAME}")
    print("\n--- 表基数 ---")
    for t in ("contract", "node", "node_payment", "action"):
        print(f"  {t:<14}{_one(cur, f'SELECT COUNT(*) FROM {t}')}")
    print("\n--- 按库（池/工作表）---")
    rows = _q(cur, """SELECT l.id, l.pool, l.name,
                             (SELECT COUNT(*) FROM contract c WHERE c.lib_id=l.id) contracts,
                             (SELECT COUNT(*) FROM node n JOIN contract c2 ON c2.id=n.contract_ref
                               WHERE c2.lib_id=l.id) nodes,
                             (SELECT COUNT(*) FROM node_payment p JOIN contract c3 ON c3.id=p.contract_ref
                               WHERE c3.lib_id=l.id) payments,
                             (SELECT COALESCE(SUM(p.amount),0) FROM node_payment p
                               JOIN contract c3 ON c3.id=p.contract_ref WHERE c3.lib_id=l.id) pay_sum
                        FROM lib l ORDER BY l.pool, l.sort_no, l.id""")
    for r in rows:
        print(f"  lib{r['id']:<3}{r['pool']:<8}{r['name'][:16]:<18}"
              f"合同 {r['contracts']:>5}  节点 {r['nodes']:>5}  "
              f"明细 {r['payments']:>4}  合计 {_dec(r['pay_sum']):>16,.2f}")
    n, s = _q(cur, "SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM node_payment")[0].values()
    print(f"\n  明细合计：{n} 笔 / {_dec(s):,.2f}")

    print("\n--- 一致性 ---")
    orph = _one(cur, """SELECT COUNT(*) FROM node_payment p
                        LEFT JOIN node n ON n.contract_ref=p.contract_ref AND n.node_id=p.node_id
                        WHERE n.id IS NULL""")
    print(f"  孤儿明细（无对应节点）：{orph}")
    bad = _q(cur, """SELECT n.contract_ref, n.node_id, n.paid_amount,
                            COALESCE(SUM(p.amount),0) s
                     FROM node n LEFT JOIN node_payment p
                       ON p.contract_ref=n.contract_ref AND p.node_id=n.node_id
                     GROUP BY n.id, n.contract_ref, n.node_id, n.paid_amount
                     HAVING ABS(COALESCE(n.paid_amount,0) - s) > 0.005""")
    print(f"  node.paid_amount ≠ 明细合计：{len(bad)} 个节点")
    for r in bad[:10]:
        print(f"    ref={r['contract_ref']} {r['node_id']} 节点写着 {_dec(r['paid_amount']):,.2f}"
              f" / 明细 {_dec(r['s']):,.2f}")
    dup = _q(cur, """SELECT contract_ref, node_id, COUNT(*) n FROM node_payment
                     GROUP BY contract_ref, node_id HAVING COUNT(*)>1""")
    print(f"  同一节点多笔明细：{len(dup)} 组（正常，允许）")
    c.close()
    return 0


# ---------------------------------------------------------------- ① 快照
def cmd_snapshot() -> int:
    c = connect()
    cur = c.cursor()
    pays = _q(cur, f"SELECT {', '.join(PAY_COLS)} FROM node_payment ORDER BY id")
    nodes = _q(cur, f"SELECT {', '.join(NODE_COLS)} FROM node WHERE id>0 ORDER BY id")
    cmap = _q(cur, "SELECT id, lib_id, contract_id, contract_no FROM contract ORDER BY id")
    c.close()

    cid_of = {int(r["id"]): str(r["contract_id"]) for r in cmap}
    for p in pays:
        p["contract_id"] = cid_of.get(int(p["contract_ref"]), "")
    for n in nodes:
        # 快照里带上合同编号：合同 id 变了以后，只能靠它认亲（T2/T3 映射要用）
        n["contract_id"] = cid_of.get(int(n["contract_ref"]), "")

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = STAGE_ROOT / ts
    d.mkdir(parents=True, exist_ok=True)
    pay_sum = sum((_dec(p["amount"]) for p in pays), Decimal("0"))
    man = {
        "db": DB_NAME,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "payments": {"count": len(pays), "sum": f"{pay_sum:.2f}",
                     "sha256": _fingerprint(pays, PAY_COLS)},
        "nodes": {"count": len(nodes)},
        "contracts": {"count": len(cmap)},
    }
    (d / "payments.json").write_text(
        json.dumps([{k: _s(v) for k, v in p.items()} for p in pays], ensure_ascii=False, indent=1),
        "utf-8")
    (d / "nodes.json").write_text(
        json.dumps([{k: _s(v) for k, v in n.items()} for n in nodes], ensure_ascii=False, indent=1),
        "utf-8")
    (d / "contracts.json").write_text(
        json.dumps([{k: _s(v) for k, v in r.items()} for r in cmap], ensure_ascii=False, indent=1),
        "utf-8")
    (d / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), "utf-8")

    print(f"目标库：{DB_NAME}")
    print(f"快照目录：{d}")
    print(f"  收款明细 {man['payments']['count']} 笔 / 合计 {pay_sum:,.2f} / "
          f"sha256 {man['payments']['sha256'][:16]}…")
    print(f"  节点 {man['nodes']['count']} 行；合同 {man['contracts']['count']} 行")
    print("\n下一步：clear-node 清节点 → 界面导入 → plan 对账 → apply 挂回 → verify")
    return 0


# ---------------------------------------------------------------- ② 清节点
def cmd_clear_node() -> int:
    d = _stage_dir()
    man, pays, _nodes, _cons = _read_snapshot(d)
    c = connect(autocommit=False)
    cur = c.cursor()
    n_node = _one(cur, "SELECT COUNT(*) FROM node")
    n_pay = _one(cur, "SELECT COUNT(*) FROM node_payment")
    n_con = _one(cur, "SELECT COUNT(*) FROM contract")
    print(f"目标库：{DB_NAME}")
    print(f"快照：{d.name}（{man['payments']['count']} 笔明细 / {man['nodes']['count']} 个节点）")
    print("\n--- 将要执行 ---")
    print(f"  1. TRUNCATE node          ← 删除 {n_node} 个节点（快照里已有 {man['nodes']['count']} 行可还原）")
    print("  2. 重新计算 node.paid_amount（明细还在，节点没了 → 先不动）")
    print("\n--- 不会动 ---")
    print(f"  node_payment（{n_pay} 笔）、contract（{n_con} 条）、action / lib / header_map / ext_col / 用户")
    if n_pay != man["payments"]["count"]:
        print(f"\n⚠ 明细条数已从 {man['payments']['count']} 变成 {n_pay}，快照过期。"
              f"先重跑 snapshot。")
        c.close()
        return 2
    if not YES:
        print("\n（dry-run）确认无误后加 --yes 执行。")
        c.close()
        return 0
    cur.execute("TRUNCATE TABLE node")
    c.commit()
    print(f"\n✅ node 已清空（0 行）。node_payment 仍有 {_one(cur, 'SELECT COUNT(*) FROM node_payment')} 笔。")
    print("下一步：在界面用「一键导入」正常导入节点/合同表，然后 plan --dir " + str(d))
    c.close()
    return 0


# ---------------------------------------------------------------- ③ 映射
def _seq_of(node_id: str) -> str:
    s = str(node_id or "")
    return s.rsplit("-", 1)[-1] if "-" in s else ""


def build_mapping(pays: list[dict], nodes: list[dict], cmap: list[dict],
                  snap_cons: list[dict] | None = None,
                  snap_nodes: list[dict] | None = None) -> list[dict]:
    """每笔明细 → 新节点。返回 [{pay, ref, nid, tier, why}]。

    ⚠️ **必须按 lib（池/工作表）分组匹配**：合同编号在两池各存一份（重复是设计），
    只按编号找会跨池把台账池的回款挂到主表池的同编号合同上 —— 本地实测：
    台账池 CY-JL-2020-010 的回款被指到主表池 #513 的节点。
    """
    by_ref_nid = {(int(n["contract_ref"]), str(n["node_id"])): n for n in nodes}
    lib_of = {int(r["id"]): int(r["lib_id"]) for r in cmap}
    old_lib = {int(r["id"]): int(r["lib_id"]) for r in (snap_cons or [])}
    cid_ids: dict[tuple[str, int], list[int]] = {}
    for r in cmap:
        cid_ids.setdefault((str(r["contract_id"]), int(r["lib_id"])), []).append(int(r["id"]))
    # 旧节点属性取自**快照**，不能取当前库 —— 当前库的节点编号已经被重导改过了
    old_nodes = {(int(n["contract_ref"]), str(n["node_id"])): n
                 for n in (snap_nodes or [])}

    out = []
    for p in pays:
        ref = int(p["contract_ref"])
        nid = str(p["node_id"])
        cid = str(p.get("contract_id") or "")
        lib = old_lib.get(ref, lib_of.get(ref, -1))
        hit = by_ref_nid.get((ref, nid))
        if hit:
            out.append({"pay": p, "ref": ref, "nid": nid, "tier": 1, "why": "同合同+同节点编号"})
            continue
        # 同库 + 合同编号 + 序号后缀
        seq = _seq_of(nid)
        cands = []
        for cid2 in cid_ids.get((cid, lib), []):
            n2 = by_ref_nid.get((cid2, f"{cid}#{cid2}-{seq}")) if seq else None
            if n2:
                cands.append(n2)
        if len(cands) == 1:
            out.append({"pay": p, "ref": int(cands[0]["contract_ref"]),
                        "nid": str(cands[0]["node_id"]), "tier": 2,
                        "why": f"同库+合同编号+序号 {seq} 命中（合同 id 变了）"})
            continue
        # 同库 + 合同编号 + 旧节点（描述/金额/应付日）唯一命中
        oldn = old_nodes.get((ref, nid))
        if oldn:
            key = (_s(oldn.get("desc_text")), _s(oldn.get("amount")), _s(oldn.get("due_date")))
            same = [n for n in nodes
                    if str(n.get("contract_id") or "") == cid
                    and lib_of.get(int(n["contract_ref"]), -1) == lib
                    and (_s(n.get("desc_text")), _s(n.get("amount")), _s(n.get("due_date"))) == key]
            if len(same) == 1:
                out.append({"pay": p, "ref": int(same[0]["contract_ref"]),
                            "nid": str(same[0]["node_id"]), "tier": 3,
                            "why": "同库+合同编号+描述/金额/应付日 唯一命中"})
                continue
        out.append({"pay": p, "ref": ref, "nid": nid, "tier": 4,
                    "why": "孤儿：同库新节点里找不到对应项"})
    return out


def _load_current(cur, cmap_rows: list[dict]) -> list[dict]:
    """当前库的节点行，补上合同编号（映射要靠它对亲）。"""
    nodes = _q(cur, f"SELECT {', '.join(NODE_COLS)} FROM node WHERE id>0 ORDER BY id")
    cid_of = {int(r["id"]): str(r["contract_id"]) for r in cmap_rows}
    for n in nodes:
        n["contract_id"] = cid_of.get(int(n["contract_ref"]), "")
    return nodes


def cmd_plan() -> int:
    d = _stage_dir()
    man, pays, _nodes, snap_cons = _read_snapshot(d)
    c = connect()
    cur = c.cursor()
    cmap = _q(cur, "SELECT id, lib_id, contract_id FROM contract ORDER BY id")
    nodes = _load_current(cur, cmap)
    c.close()

    mp = build_mapping(pays, nodes, cmap, snap_cons, _nodes)
    tiers = {1: 0, 2: 0, 3: 0, 4: 0}
    for m in mp:
        tiers[m["tier"]] += 1
    print(f"目标库：{DB_NAME}｜快照 {d.name}（{man['created_at']}）")
    print(f"\n--- 映射结果（{len(mp)} 笔）---")
    print(f"  T1 同合同+同节点编号          {tiers[1]:>4}")
    print(f"  T2 合同编号+序号（id 变了）   {tiers[2]:>4}")
    print(f"  T3 描述/金额/应付日 唯一命中  {tiers[3]:>4}")
    print(f"  T4 孤儿（需人工定）           {tiers[4]:>4}")

    moved = [m for m in mp if (int(m["pay"]["contract_ref"]), str(m["pay"]["node_id"]))
             != (m["ref"], m["nid"]) and m["tier"] != 4]
    if moved:
        print(f"\n--- 需要改引用的明细（{len(moved)} 笔，前 20）---")
        for m in moved[:20]:
            p = m["pay"]
            print(f"  id={p['id']:>4} {p['contract_id']} {p['node_id']}")
            print(f"        → ref {m['ref']} / {m['nid']}   [{m['why']}]")
    if tiers[4]:
        print(f"\n--- 孤儿（{tiers[4]} 笔）---")
        for m in [x for x in mp if x["tier"] == 4][:20]:
            p = m["pay"]
            print(f"  id={p['id']:>4} {p['contract_id']} {p['node_id']} "
                  f"{_dec(p['amount']):,.2f} {_s(p['paid_date'])}")
    s = sum((_dec(m["pay"]["amount"]) for m in mp), Decimal("0"))
    print(f"\n合计 {s:,.2f}（快照 {man['payments']['sum']}）；需改引用 {len(moved)} 笔，孤儿 {tiers[4]} 笔")
    print("\n下一步：apply --dir " + str(d) + (" --yes" if not tiers[4] else "（先处理孤儿）"))
    return 0 if not tiers[4] else 3


# ---------------------------------------------------------------- ④ 挂回
def cmd_apply() -> int:
    d = _stage_dir()
    man, pays, _nodes, snap_cons = _read_snapshot(d)
    c = connect(autocommit=False)
    cur = c.cursor()
    cmap = _q(cur, "SELECT id, lib_id, contract_id FROM contract ORDER BY id")
    nodes = _load_current(cur, cmap)
    mp = build_mapping(pays, nodes, cmap, snap_cons, _nodes)
    orphans = [m for m in mp if m["tier"] == 4]
    moved = [m for m in mp if (int(m["pay"]["contract_ref"]), str(m["pay"]["node_id"]))
             != (m["ref"], m["nid"]) and m["tier"] != 4]
    print(f"目标库：{DB_NAME}｜快照 {d.name}")
    print(f"  T1 {sum(1 for m in mp if m['tier']==1)}｜T2 {sum(1 for m in mp if m['tier']==2)}"
          f"｜T3 {sum(1 for m in mp if m['tier']==3)}｜孤儿 {len(orphans)}")
    if orphans and not FORCE:
        print("\n⚠ 有孤儿明细，拒绝执行。先人工核对（或 --force 跳过并记账）：")
        for m in orphans[:20]:
            print(f"  id={m['pay']['id']} {m['pay']['contract_id']} {m['pay']['node_id']}")
        c.close()
        return 3
    # 现有明细 id 集合必须与快照一致（防止窗口期有人手工记账被覆盖）
    now_ids = {int(r["id"]) for r in _q(cur, "SELECT id FROM node_payment")}
    snap_ids = {int(p["id"]) for p in pays}
    extra = sorted(now_ids - snap_ids)
    missing = sorted(snap_ids - now_ids)
    if extra and not FORCE:
        print(f"\n⚠ 快照之后新增了 {len(extra)} 笔明细（id={extra[:10]}）。"
              f"它们不会被改动；确认后再执行或用 --force。")
        c.close()
        return 3
    if missing:
        print(f"\n⚠ 有 {len(missing)} 笔快照明细已不在库里（id={missing[:10]}）→ 将按快照补回")
    print("\n--- 将要执行 ---")
    print(f"  1. UPDATE node_payment 改引用 {len(moved)} 笔（合同/节点编号）")
    print(f"  2. 补回缺失明细 {len(missing)} 笔、跳过孤儿 {len(orphans)} 笔")
    print("  3. node.paid_amount = 明细合计（逐节点）")
    print("  4. 合同 4 个金额列按节点重算（server._sync_contract_money_bulk，同一口径）")
    if not YES:
        print("\n（dry-run）确认无误后加 --yes 执行。")
        c.close()
        return 0

    try:
        for m in moved:
            p = m["pay"]
            cur.execute("UPDATE node_payment SET contract_ref=%s, node_id=%s WHERE id=%s",
                        (m["ref"], m["nid"], p["id"]))
        # 补回缺失（含孤儿：--force 时按原引用硬写，保留线索不丢金额）
        for m in mp:
            if m["tier"] != 4 and int(m["pay"]["id"]) not in missing:
                continue
            p = m["pay"]
            cur.execute(
                "INSERT INTO node_payment (id, contract_ref, node_id, amount, paid_date, note, "
                "created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (p["id"], m["ref"], m["nid"], p["amount"], p["paid_date"] or None,
                 p["note"], p["created_by"], p["created_at"]))
        # node.paid_amount 结构同步（唯一规则：该节点明细合计）
        cur.execute("""UPDATE node n
                       LEFT JOIN (SELECT contract_ref, node_id, SUM(amount) s
                                  FROM node_payment GROUP BY contract_ref, node_id) t
                         ON t.contract_ref=n.contract_ref AND t.node_id=n.node_id
                       SET n.paid_amount = COALESCE(t.s, 0)""")
        c.commit()
    except Exception as e:
        c.rollback()
        print(f"\n❌ 写入失败，已回滚：{e}")
        c.close()
        return 4
    n, s = _q(cur, "SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM node_payment")[0].values()
    print(f"\n✅ 挂回完成：明细 {n} 笔 / 合计 {_dec(s):,.2f}")
    c.close()

    changed = _resync_contract_money()
    if changed >= 0:
        print(f"✅ 合同金额列重算：{changed} 条合同有改动")
    return cmd_verify()


def _resync_contract_money() -> int:
    """复用 server 的唯一重算口径，不另写一套（铁律：一个事实一个源）。"""
    sys.path.insert(0, str(ROOT))          # server.py 在根，不在 scripts/
    sys.path.insert(0, str(ROOT / "scripts"))
    import db as _db  # noqa: E402
    if str(_db.cfg().get("database") or "") != DB_NAME:
        print(f"  ⚠ 跳过合同金额重算：server 侧连的是 {_db.cfg().get('database')}，不是 {DB_NAME}")
        return -1
    import server  # noqa: E402  只在 apply/rollback 里导入，避免平时拖慢
    c = connect()
    cur = c.cursor()
    libs = _q(cur, "SELECT DISTINCT pool, name FROM lib ORDER BY pool, name")
    c.close()
    total = 0
    for r in libs:
        d = server._lib_dir(str(r["pool"]), str(r["name"]), create=False)
        if not d.exists():
            continue
        total += int(server._sync_contract_money_bulk(d) or 0)
    return total


# ---------------------------------------------------------------- ⑤ 校验
def cmd_verify() -> int:
    d = _arg("--dir")
    man, pays, _nodes, _cons = (_read_snapshot(Path(d)) if d
                                else _read_snapshot(_latest_dir()))
    c = connect()
    cur = c.cursor()
    n, s = _q(cur, "SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM node_payment")[0].values()
    ok = True
    print(f"目标库：{DB_NAME}")
    print(f"\n--- 校验（快照 {man['payments']['count']} 笔 / {man['payments']['sum']}）---")
    if int(n) != int(man["payments"]["count"]):
        print(f"  ✗ 条数 {n} ≠ {man['payments']['count']}"); ok = False
    else:
        print(f"  ✓ 条数 {n}")
    if abs(_dec(s) - _dec(man["payments"]["sum"])) > Decimal("0.005"):
        print(f"  ✗ 金额合计 {_dec(s):,.2f} ≠ {man['payments']['sum']}"); ok = False
    else:
        print(f"  ✓ 金额合计 {_dec(s):,.2f}")
    orph = _one(cur, """SELECT COUNT(*) FROM node_payment p
                        LEFT JOIN node n ON n.contract_ref=p.contract_ref AND n.node_id=p.node_id
                        WHERE n.id IS NULL""")
    if int(orph) != 0:
        print(f"  ✗ 孤儿明细 {orph} 笔"); ok = False
    else:
        print("  ✓ 孤儿 0")
    bad = _q(cur, """SELECT n.contract_ref, n.node_id, n.paid_amount, COALESCE(SUM(p.amount),0) s
                     FROM node n LEFT JOIN node_payment p
                       ON p.contract_ref=n.contract_ref AND p.node_id=n.node_id
                     GROUP BY n.id, n.contract_ref, n.node_id, n.paid_amount
                     HAVING ABS(COALESCE(n.paid_amount,0) - s) > 0.005""")
    if bad:
        print(f"  ✗ node.paid_amount 与明细不符 {len(bad)} 个"); ok = False
    else:
        print("  ✓ node.paid_amount = 明细合计（全部节点）")
    # 合同金额列
    crows = _q(cur, """SELECT c.id, c.contract_id, c.paid_amount,
                              (SELECT COALESCE(SUM(n.paid_amount),0) FROM node n
                                WHERE n.contract_ref=c.id AND n.is_retention=0) nsum
                       FROM contract c""")
    diff = [r for r in crows if abs(_dec(r["paid_amount"]) - _dec(r["nsum"])) > Decimal("0.005")]
    if diff:
        print(f"  ✗ 合同已收 ≠ 非质保节点合计 {len(diff)} 条（重算未生效？）"); ok = False
    else:
        print(f"  ✓ 合同已收 = 非质保节点合计（{len(crows)} 条）")
    print(f"\n结论：{'全部通过' if ok else '有不通过项，见上'}")
    c.close()
    return 0 if ok else 5


# ---------------------------------------------------------------- ⑥ 整表回滚
def cmd_rollback() -> int:
    d = _stage_dir()
    man, pays, nodes, _cons = _read_snapshot(d)
    c = connect(autocommit=False)
    cur = c.cursor()
    print(f"目标库：{DB_NAME}｜快照 {d.name}")
    print("\n--- 将要执行（整表还原到快照时刻）---")
    print(f"  1. TRUNCATE node_payment  → 重插 {man['payments']['count']} 笔 / {man['payments']['sum']}")
    print(f"  2. 清空 node          → 重插 {man['nodes']['count']} 个")
    print("  3. node.paid_amount 按明细重算 + 合同金额列重算")
    print("  ⚠ 快照之后新产生的明细与节点会被丢弃")
    if not YES:
        print("\n（dry-run）确认无误后加 --yes 执行。")
        c.close()
        return 0
    try:
        # ⚠ 用 DELETE 不用 TRUNCATE：TRUNCATE 是 DDL，MySQL 会**隐式提交**、回滚不掉；
        # 一旦后面插入了坏引用（例如合同 id 已变、外键不通），表就永久空了。
        # DELETE 在事务里，失败能整体回滚，库还是原样。
        cur.execute("DELETE FROM node_payment")
        cur.execute("DELETE FROM node")
        for n in nodes:
            cols = [k for k in NODE_COLS if k in n]
            cur.execute("INSERT INTO node (" + ",".join(cols) + ") VALUES ("
                        + ",".join(["%s"] * len(cols)) + ")",
                        tuple(n[k] if n[k] != "" else None for k in cols))
        for p in pays:
            cur.execute("INSERT INTO node_payment (id, contract_ref, node_id, amount, paid_date, "
                        "note, created_by, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (p["id"], p["contract_ref"], p["node_id"], p["amount"],
                         p["paid_date"] or None, p["note"], p["created_by"], p["created_at"]))
        # 快照里可能有"节点写着已收、却没有任何明细"的历史脏数据（11-23 删除验收留下的）。
        # 模型铁律是「节点已收 = 明细合计」，还原时按明细重算，顺手把这处修对（铁律 11）。
        cur.execute("""UPDATE node n
                       LEFT JOIN (SELECT contract_ref, node_id, SUM(amount) s
                                  FROM node_payment GROUP BY contract_ref, node_id) t
                         ON t.contract_ref=n.contract_ref AND t.node_id=n.node_id
                       SET n.paid_amount = COALESCE(t.s, 0)""")
        print(f"  node.paid_amount 按明细重算：{cur.rowcount} 个节点")
        c.commit()
    except Exception as e:
        c.rollback()
        print(f"\n❌ 回滚失败，库未改动：{e}")
        c.close()
        return 4
    print("\n✅ 已还原。")
    c.close()
    _resync_contract_money()
    return cmd_verify()


CMDS = {
    "status": cmd_status,
    "snapshot": cmd_snapshot,
    "clear-node": cmd_clear_node,
    "plan": cmd_plan,
    "apply": cmd_apply,
    "verify": cmd_verify,
    "rollback": cmd_rollback,
}


def main() -> int:
    cmd = next((a for a in sys.argv[1:] if not a.startswith("--")
                and a not in (_arg("--dir"), _arg("--db"))), "status")
    fn = CMDS.get(cmd)
    if not fn:
        print(__doc__)
        return 1
    return fn()


if __name__ == "__main__":
    sys.exit(main())
