# -*- coding: utf-8 -*-
"""2026-11-20：把 extra 里的 5 列旧值回填进新建的标准字段。

为什么需要：这 5 列（合同额（元）/ 最后一次开票时间 / 省 / 市 / 区）原来只存在
`contract.extra` 的 xN 动态列里。新建字段后，如果不搬过去：
  · 字段是空的 —— 按数值/日期排序、范围筛选全部拿到空；
  · 界面还能看（仍走动态列），但那是"看着有、其实没进字段"，一排序就露馅。

本脚本做两件事：
  1. `contract` 的 5 个新字段 ← extra 里对应 xN 的值（脏值留空，原文仍留在 extra）；
  2. `header_map` 的 std ← 对应字段名（否则这 5 列一直被当成动态列）。
     ⚠️ 第 2 步只是把这 5 列提前改到"重新导入后本来就会有的状态"，重导会再写一次。

清洗口径（与导入一致）：
  · 金额：去千分位/货币符/空白后必须是纯数字，否则留 NULL（「中标下浮率：25 %」不猜）；
  · 日期：必须是合法 YYYY-MM-DD，否则留 NULL（「无开票」不猜）；
  · 省市区：原样。

用法：
    python scripts/backfill_20261120_cols.py                 # dry-run
    python scripts/backfill_20261120_cols.py --yes           # 执行
    python scripts/backfill_20261120_cols.py --db htcs_t --root
"""
import os
import re
import sys
from datetime import date

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 本地跑：连接参数从启动脚本取。容器内跑（上云用）：没有 .bat，读环境变量。
try:
    RAW = open(os.path.join(ROOT, "启动合同管理系统.bat"), "rb").read().decode("gbk", "ignore")
except OSError:
    RAW = ""
ENV = {}
for _m in re.finditer(r"^set (HTCS_[A-Z_]+)=(.*)$", RAW, re.M):
    ENV[_m.group(1)] = _m.group(2).strip()


def _cfg(key: str, default: str) -> str:
    v = os.environ.get(key)
    return v if v not in (None, "") else ENV.get(key, default)

YES = "--yes" in sys.argv
DB_NAME = _cfg("HTCS_DB_NAME", "htcs")
if "--db" in sys.argv:
    DB_NAME = sys.argv[sys.argv.index("--db") + 1]

# 源表表头原文 → 目标字段。label 用 ext_col 的原文做匹配键。
MAP = [
    ("合同额（元）", "amount_orig", "money"),
    ("最后一次开票时间", "last_invoice_date", "date"),
    ("省", "province", "text"),
    ("市", "city", "text"),
    ("区", "district", "text"),
]
DATE_RE = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")


def conn():
    user, pwd = _cfg("HTCS_DB_USER", "htcs"), _cfg("HTCS_DB_PASSWORD", "")
    if "--root" in sys.argv:
        user = os.environ.get("HTCS_DB_ROOT_USER", "root")
        pwd = os.environ.get("MYSQL_ROOT_PASSWORD") or "htcs_root_2026"
    return pymysql.connect(host=_cfg("HTCS_DB_HOST", "127.0.0.1"),
                           port=int(_cfg("HTCS_DB_PORT", "3317")),
                           user=user, password=pwd,
                           database=DB_NAME, charset="utf8mb4", autocommit=True)


def clean(kind: str, v):
    """返回 (落库值, 是否脏值)。脏值一律落 NULL，原文不动（还在 extra 里）。"""
    s = str(v if v is not None else "").strip()
    if not s:
        return None, False
    if kind == "text":
        return s, False
    if kind == "money":
        t = s
        for ch in (",", "，", "￥", "¥", " ", "\u00a0"):
            t = t.replace(ch, "")
        t = t.replace("元", "")
        try:
            return float(t), False
        except ValueError:
            return None, True
    if kind == "date":
        if not DATE_RE.match(s):
            return None, True
        y, m, d = (int(x) for x in s.split("-"))
        try:
            return date(y, m, d).isoformat(), False
        except ValueError:
            return None, True
    return s, False


def main() -> int:
    c = conn()
    cur = c.cursor()
    print(f"目标库：{DB_NAME}\n")

    # 1) 找到这 5 列在本库动态列里的键（按 ext_col 的原文 label）
    labels = tuple(l for l, _f, _k in MAP)
    cur.execute("SELECT lib_id, label, col_key FROM ext_col WHERE tbl='contracts' AND label IN ("
                + ",".join(["%s"] * len(labels)) + ")", labels)
    ext = {}
    for lib_id, label, key in cur.fetchall():
        ext[(int(lib_id), str(label))] = str(key)
    print("--- 动态列对应关系 ---")
    for label, field, _k in MAP:
        keys = {k: v for (li, k), v in ext.items() if k == label}
        print(f"  {label:<18} → {field:<20} {keys or '（本库没有这一列）'}")

    # 2) 逐库逐列回填
    cur.execute("SELECT id, lib_id, extra FROM contract")
    rows = cur.fetchall()
    print(f"\n--- 回填 {len(rows)} 条 ---")
    stat = {f: {"ok": 0, "dirty": 0, "empty": 0} for _l, f, _k in MAP}
    updates = []
    for cid, lib_id, extra_json in rows:
        import json
        try:
            ex = json.loads(extra_json) if extra_json else {}
        except Exception:
            ex = {}
        vals = {}
        for label, field, kind in MAP:
            key = ext.get((int(lib_id), label))
            if not key:
                continue
            raw = ex.get(key)
            val, dirty = clean(kind, raw)
            stat[field]["ok" if val is not None else ("dirty" if dirty else "empty")] += 1
            vals[field] = val
        if vals:
            updates.append((cid, vals))

    for _l, field, _k in MAP:
        s = stat[field]
        print(f"  {field:<20} 写入 {s['ok']:<4} 脏值留空 {s['dirty']:<4} 本来空 {s['empty']}")

    # 3) header_map 的 std
    cur.execute("SELECT lib_id, idx, raw, IFNULL(std,'') FROM header_map")
    hm = [(int(li), int(ix), str(r or "").strip(), str(s or "")) for li, ix, r, s in cur.fetchall()]
    hm_fix = []
    for label, field, _k in MAP:
        for li, ix, raw, std in hm:
            if raw == label and std != field:
                hm_fix.append((li, ix, raw, std, field))
    print(f"\n--- header_map 待改 {len(hm_fix)} 行 ---")
    for li, ix, raw, old, new in hm_fix:
        print(f"  lib={li} idx={ix:<3} {raw:<18} '{old or '-'}' → '{new}'")

    if not YES:
        print("\n（dry-run）加 --yes 执行。")
        c.close()
        return 0

    print("\n--- 执行 ---")
    for cid, vals in updates:
        sets = ", ".join(f"`{k}`=%s" for k in vals)
        cur.execute(f"UPDATE contract SET {sets} WHERE id=%s", list(vals.values()) + [cid])
    print(f"  ✔ contract 回填 {len(updates)} 条")
    for li, ix, raw, _old, new in hm_fix:
        cur.execute("UPDATE header_map SET std=%s WHERE lib_id=%s AND idx=%s", (new, li, ix))
    print(f"  ✔ header_map 更新 {len(hm_fix)} 行")

    # 4) 核对
    cur.execute("""SELECT
        SUM(amount_orig IS NOT NULL), SUM(last_invoice_date IS NOT NULL),
        SUM(province<>''), SUM(city<>''), SUM(district<>'')
        FROM contract""")
    a, b, p, ci, d = cur.fetchone()
    print(f"\n--- 核对 ---\n  amount_orig {a} / last_invoice_date {b} / 省 {p} / 市 {ci} / 区 {d}（共 {len(rows)} 条）")
    c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
