# -*- coding: utf-8 -*-
"""池配置（2026-12-03 第 2 步·第十批）

    api_pools / api_pool_save / api_pool_del   池的列表、改名、删除
    api_pool_contracts                        池的合同列表（按池 key 取）
    _pool_label_clear                         池名缓存失效（改名后立刻生效）

这一层只管「池这个东西本身」——叫什么名字、有哪些、能不能删。
池里放哪些合同、合同怎么编号，那是合同域的事（api/contracts.py）。

⚠️ 删除保护：池下还有合同时不许删（api_pool_del 里那道判断，别绕过）。
⚠️ 池名是数据不是常量：唯一来源 pool.name，改名要调 _pool_label_clear()。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import auth
import ledger as L
import repo
import repo_db
import users as U

from api_base import (POOL_DIR, _default_company_id, _norm_pool, _pool_label_clear, _pools_for,
                      _visible_cids)

from api.drafts import load_cfg   # 读 config.json（唯一实现在 drafts）

from api.contracts import (_row_sort_key, _ledger_columns_all, _ext_cols_live, contract_brief)

from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

def api_pool_save(data: dict) -> dict:
    """POST /api/pool_save —— 改名 / 新建池（超管 + 企业管理员，只动本企业）。

    铁律：**key 是数据分区键，永不改**；改名只改 pool.name，不影响任何数据落在哪。
    新建池 = 新 key（p3、p4…）+ 新目录 `台账/池N/`，之后的导入/节点/登记都能选到它。
    """
    me = auth.get_request_user() or {}
    if me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理池"}
    cid = str(me.get("company_id") or "") or _default_company_id()
    key = str(data.get("key", "") or "").strip()
    name = str(data.get("name", "") or "").strip()
    if not name:
        return {"ok": False, "error": "池名称不能为空"}
    if len(name) > 20:
        return {"ok": False, "error": "池名称最多 20 个字"}
    import repo_db
    try:
        if key:
            k = _norm_pool(key)
            # 2026-11-27：`_norm_pool` 会把任何认不出的值归一到 `ledger`。改名场景下
            # 传错 key 就会把**别的池**改名（实测把「金泽池」改成「验收导入池」）。
            # 改名必须严格按原值命中，与 api_pool_del 的口径保持一致。
            if k != key:
                return {"ok": False, "error": "池标识不合法（它不存在，也不允许被归一到别的池）"}
            rows = repo_db.db.rows(
                "SELECT pool_key FROM pool WHERE company_id=%s AND pool_key=%s", (cid, k))
            if not rows:
                return {"ok": False, "error": "池不存在"}
            with repo_db.db.tx() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE pool SET name=%s WHERE company_id=%s AND pool_key=%s",
                                (name, cid, k))
            _pool_label_clear()      # 改名后文案必须立刻用新名字
            return {"ok": True, "key": k, "pools": _pools_for(cid)}
        # 新建：序号接着现有 pN 往后
        rows = repo_db.db.rows(
            "SELECT pool_key FROM pool WHERE company_id=%s AND pool_key LIKE 'p%%'", (cid,))
        nums = [int(str(r["pool_key"])[1:]) for r in rows
                if str(r["pool_key"])[1:].isdigit()]
        nxt = max(nums + [2]) + 1
        k = "p" + str(nxt)
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO pool (pool_key, company_id, name, sort_no, status, created_at) "
                    "VALUES (%s, %s, %s, %s, 'active', %s)",
                    (k, cid, name, nxt, CQ._now()))
    except Exception as e:
        msg = str(e)
        if "uk_pool_name" in msg or "Duplicate entry" in msg:
            return {"ok": False, "error": f"本企业已有叫「{name}」的池，换个名字"}
        return {"ok": False, "error": f"保存池失败：{msg}"}
    # 2026-11-27：新池不再建 `lib` 记录、也不建磁盘目录。
    # 原来这两步是「让登记/节点/编辑找得到容器」的必要动作；库下线后容器就是 pool 表那一行，
    # 数据直接写 `contract.pool_key = k`，磁盘目录与读写无关。
    _pool_label_clear()          # 新池也要让 _pool_label 能查到
    return {"ok": True, "key": k, "name": name, "pools": _pools_for(cid)}


def api_pool_del(data: dict) -> dict:
    """POST /api/pool_del —— 删除一个池（超管 + 企业管理员，只动本企业）。

    四道闸，任一不过都拒绝：
      ① 权限：只有 super / ent_admin
      ② 池必须存在（且属于本企业）
      ③ **池内不能有合同** —— 有数据就先去迁走，绝不级联删业务数据
      ④ 本企业至少保留一个池（否则界面没有可选的池，导入/登记全断）

    物理目录**不删**：只清 pool 记录。理由同「删企业不级联」—— 宁可留一个空目录，
    也不要冒删错文件夹的风险。2026-11-27 起库已下线，池记录就是唯一容器。
    """
    me = auth.get_request_user() or {}
    role = me.get("role")
    if role not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理池"}
    import repo_db
    # —— 企业归属（2026-11-11 加固，防删到别家）——
    # 企业管理员：**强制**本企业，入参里的 company_id 一律无视。
    # 超级管理员：可用 company_id 显式指定（必须存在），缺省才取默认企业。
    # 池 key（ledger/main/p3…）是**企业内局部编号**，两家企业可能都有 p3，
    # 所以 key 必须和企业一起定位，绝不能只按 key 删。
    if role == U.ROLE_SUPER:
        cid = str(data.get("company_id") or "").strip()
        if cid:
            if not repo_db.db.rows("SELECT id FROM company WHERE id=%s", (cid,)):
                return {"ok": False, "error": "企业不存在"}
        else:
            cid = _default_company_id()
    else:
        cid = str(me.get("company_id") or "").strip()
        if not cid:
            return {"ok": False, "error": "当前账号没有企业归属，无法管理池"}

    key = str(data.get("key", "") or "").strip()
    if not key:
        return {"ok": False, "error": "缺少池标识"}
    # ⚠️ 这里**不做 `_norm_pool` 兜底**：那个函数把任何无法识别的值（含 `../../x`）
    # 归一到 `ledger`，在删除场景下等于「乱传一个 key 就删池1」。删除必须严格按原值查。
    rows = repo_db.db.rows(
        "SELECT pool_key, name FROM pool WHERE company_id=%s AND pool_key=%s", (cid, key))
    if not rows:
        return {"ok": False, "error": "池不存在"}
    k = str(rows[0].get("pool_key") or key)
    pool_name = str(rows[0].get("name") or k)

    # ③ 有合同就拒（直接数 pool_key，不看文件在不在）
    try:
        cnt = repo_db.db.rows(
            "SELECT COUNT(*) AS n FROM contract "
            "WHERE pool_key=%s AND company_id=%s", (k, cid))
        n_contract = int((cnt[0] or {}).get("n") or 0)
    except Exception as e:
        return {"ok": False, "error": f"统计池内合同失败：{e}"}
    if n_contract > 0:
        return {"ok": False,
                "error": f"「{pool_name}」里还有 {n_contract} 份合同，不能删除。"
                         f"要删请先迁走或清空这些合同。"}

    # ④ 至少留一个池
    total = repo_db.db.rows(
        "SELECT COUNT(*) AS n FROM pool WHERE company_id=%s AND status<>'disabled'", (cid,))
    if int((total[0] or {}).get("n") or 0) <= 1:
        return {"ok": False, "error": "至少要保留一个池，最后一个池不能删"}

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM pool WHERE pool_key=%s AND company_id=%s", (k, cid))
                # 2026-11-27：lib 表已下线，原来靠 `fk_hm_lib` / `fk_ext_lib` 的 CASCADE
                # 顺手清掉表头字典与扩展列，现在必须在这里显式清 —— 否则池删了、
                # 字典留着，将来再建同名池会「继承」上一个池的列名。
                cur.execute("DELETE FROM header_map WHERE pool_key=%s AND company_id=%s", (k, cid))
                cur.execute("DELETE FROM ext_col WHERE pool_key=%s AND company_id=%s", (k, cid))
    except Exception as e:
        return {"ok": False, "error": f"删除池失败：{e}"}

    left = _pools_for(cid)
    _pool_label_clear()          # 删掉的池不许再出现在文案里
    return {"ok": True, "key": k, "name": pool_name, "pools": left}




def api_pool_contracts(q: dict | None = None) -> dict:
    """重名池合同列表（与主档 `/api/contracts` 同结构、同列，只是数据源是池目录）。

    ⚠️ 纯只读池：**不并入** `/api/overview` / `/api/dashboard` /
    `/api/collection_queue` 等主档统计 —— 池内数据独立存档（用户口径 2026-10-16）。"""
    cfg = load_cfg()
    d = POOL_DIR
    led = L.load_ledger(d)
    today = date.today()
    # 2026-11-10 隔离补漏：原来返回池内全部合同 —— 龙岗经理能看到光明、大鹏…
    _vis = _visible_cids()
    return {"contracts": [contract_brief(led, cfg, c, today)
                          for c in sorted(led.contracts, key=_row_sort_key)
                          if _vis is None or c.contract_id in _vis],
            "extra_cols": _ext_cols_live("contracts", d),
            # 2026-10-23：表格展示列 = 本池源表表头
            "columns": _ledger_columns_all(d)}
