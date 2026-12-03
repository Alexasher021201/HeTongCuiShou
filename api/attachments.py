# -*- coding: utf-8 -*-
"""附件 / 收款凭证（2026-12-03 第 2 步·第五批）

    api_attachment(_upload/_delete)             动作备注附件
    api_node_attachment(_upload/_delete)        节点收款凭证 PDF
    api_contract_attach(_upload)                合同级附件（2026-12-01 新增）

⚠️ 2026-12-02 修过的那个 bug 要记住：`_attach_path` 必须带 `company_id`
（附件目录 = `附件/<企业id>/<合同编号>/`），判断存在与取路径必须是**同一个口径**，
否则「判断说存在、取路径说没有」→ 点开直接 FileNotFoundError。

依赖方向：本模块 → api.edit（合同级附件上传复用 `_apply_edit_row`），单向。
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import attach_store
import auth
import company_requests as CQ
import config_loader
import ledger as L
import notices as N
import repo
import repo_db
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.dashboard import (_sub_visible)
from api.edit import (_apply_edit_row)
from api_base import (NODE_ATTACH_COL, _alias_hit, _attach_safe_name, _current_company_id,
                      _ensure_contract_visible, _ensure_ledger_files, _ext_col_keys,
                      _guard_contract_write, _ledger_denied, _norm_pool, _pool_dir, _pools_for,
                      _visible_cids, _visible_refs)


from api.nodes import ATTACH_SEP, _load_pool



ATTACH_MAX_BYTES = 64 * 1024 * 1024      # 单个附件上限 64MB（2026-10-19 用户口径：由 32MB 提到 64MB）


def _contract_company_id(cid: str, pool: str = "") -> str:
    """合同自己归属的企业 id（附件目录键用）。

    2026-11-21：附件目录从「纯编号」改「企业 id + 编号」，企业 id 必须取**合同自己的
    company_id**，不能取当前账号的 —— 否则超管跨企业操作别家合同时，附件会落到自己
    （默认）企业目录下，重演 P1 跨企业互串。查不到就回落当前账号企业（旧数据兜底）。
    """
    cid = str(cid or "").strip()
    try:
        import db as _db
        _p = _norm_pool(pool) if pool else ""
        sql = "SELECT company_id FROM contract WHERE contract_id=%s"
        args = [cid]
        if _p:
            # 按池圈定，避免跨池同编号串到别家
            sql += " AND pool_key=%s"
            args.append(_p)
        v = _db.scalar(sql + " LIMIT 1", tuple(args))
        if v:
            return str(v)
    except Exception:
        pass
    return _current_company_id()


def _attach_names(raw) -> list:
    """把 `attachment` 列解析成文件名列表（`;` 分隔）。空值 → 空列表。
    ⚠️ 顺序即展示顺序，去重但不排序（保持用户上传先后）。"""
    s = str(raw or "").strip()
    if not s:
        return []
    out = []
    for part in s.split(ATTACH_SEP):
        n = part.strip()
        if n and n not in out:
            out.append(n)
    return out


def _attach_join(names) -> str:
    """文件名列表 → `attachment` 列字符串。空列表写成空串（＝没有附件）。"""
    return ATTACH_SEP.join([n for n in (names or []) if str(n).strip()])


def _attach_path(cid: str, fname: str, company_id: str = "") -> Path:
    """附件完整路径。**唯一口径 = `attach_store.local_path`**，这里不再自己拼。

    2026-12-02 实测事故：原来这里写 `ATTACH_DIR / _safe_name(cid) / fname`（不带企业），
    而上传、`exists()`、`delete()` 走的都是 `attach_store`（带企业前缀）。于是
    「判断存在」用 `附件/jinze/CY-JL-2020-002/…`（有），「取路径」用
    `附件/CY-JL-2020-002/…`（没有）→ 点开凭证直接 FileNotFoundError。
    同一个事实只留一个拼接点，别再复制第二份。
    """
    return attach_store.local_path(cid, fname, company_id)


def _attach_set_column(aid: str, fname: str, ledger_dir=None) -> bool:
    """把某条动作的 attachment 列写成 fname（空串＝清空）。持写锁 + 原子落盘，回是否命中。

    ⚠️ 2026-10-22：`ledger_dir` 指定该动作所在的池目录（缺省＝润达池）。
    附件列写回必须落在**同一池**的 `actions.csv`，否则晨越池的动作改的是润达池的行（改不到）。"""
    d = Path(ledger_dir) if ledger_dir else L.LEDGER_DIR
    path = d / "actions.csv"
    # 2026-11-27：库下线后「池根读不到数据、要先反查所在库」整段作废 ——
    # 一个池就是一个容器，path 落在池目录上，读写自然命中本池全部动作。
    hit = False
    with L.ledger_write_lock(d):
        rows = repo.read_table(path)
        for r in rows:
            if r.get("action_id") == aid:
                r["attachment"] = fname
                hit = True
        if hit:
            repo.write_csv(path, L.ACTION_COLS, rows)
    return hit


def _attach_unlink(cid: str, fname: str, pool: str = "") -> bool:
    """删除附件实体（2026-10-30：走 attach_store；COS 无删除权限时返回 False，
    但调用方仍会删记录 —— 对象留在桶里，由孤儿检测清单人工清理）。"""
    if not fname:
        return False
    try:
        ok, _why = attach_store.delete(cid, _attach_safe_name(fname),
                                       _contract_company_id(cid, pool))
        return ok
    except Exception:
        return False


# 「其他附件（立项批复／成果文件／定案表／履约评价表）」这类列原来只能看文字，
# 现在给它一个上传入口：PDF / Word / Excel。文件走 attach_store（COS / 本地自动选），
# **列的值存文件名列表**（`;` 分隔）—— 台账、导出、文书读到的仍是同一列文本，
# 不新增字段、不改任何口径。
_CONTRACT_ATTACH_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx")


def _attach_magic_ok(fname: str, raw: bytes) -> bool:
    """扩展名与文件头必须一致（防改后缀绕过类型检查）。"""
    low = fname.lower()
    if low.endswith(".pdf"):
        return raw[:5] == b"%PDF-"
    if low.endswith((".docx", ".xlsx")):
        return raw[:4] == b"PK\x03\x04"                              # OOXML 就是 zip
    if low.endswith((".doc", ".xls")):
        return raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"        # 老 OLE2
    return False


def api_contract_attach_upload(data: dict) -> dict:
    """上传一个合同级附件（base64 直传），并把文件名追加到指定栏目。

    写库复用 `_apply_edit_row`（同一套权限校验 / 审计 / 派生列重算），
    所以「附件列」与其它栏的写入口只有一个。
    """
    _deny = _ledger_denied()
    if _deny:
        return _deny
    cid = str(data.get("contract_id") or "").strip()
    field = str(data.get("field") or "").strip()
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not cid or not field:
        return {"ok": False, "error": "缺少 合同编号 或 栏目"}
    low = fname.lower()
    if not low.endswith(_CONTRACT_ATTACH_EXT):
        return {"ok": False, "error": "只支持 PDF / Word(.doc/.docx) / Excel(.xls/.xlsx)"}
    if not b64:
        return {"ok": False, "error": "文件内容为空"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False,
                "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB"}
    if not _attach_magic_ok(fname, raw):
        return {"ok": False, "error": "文件内容与扩展名不符（不是有效的 PDF/Word/Excel）"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}

    path = _pool_dir(pool) / "contracts.csv"
    rows = repo.read_table(path)
    hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
    if hit is None:
        return {"ok": False, "error": f"合同不存在：{cid}"}
    row = next(r for r in rows if str(r.get("contract_id", "")) == hit)
    cur = str(row.get(field) or "").strip()
    # 源表这一列常填占位符（`/`、`-`、`无`、`0`）—— 那不是文件名，别拼进去
    _junk = ("/", "／", "-", "—", "－", "无", "0")
    names = [x.strip() for x in cur.split(";")
             if x.strip() and x.strip() not in _junk]
    if fname not in names:
        names.append(fname)
    try:
        attach_store.put(cid, fname, raw, _current_company_id())
    except Exception as e:
        return {"ok": False, "error": f"保存文件失败：{type(e).__name__}: {e}"}
    val = ";".join(names)
    r = _apply_edit_row({"contract_id": cid, "changes": {field: val}}, _pool_dir(pool))
    if not r.get("ok"):
        return r
    return {"ok": True, "value": val, "file": fname}


def api_contract_attach(q: dict) -> dict:
    """读一个合同级附件（预览/下载）。只做可见性校验，不写任何东西。"""
    cid = str((q or {}).get("contract_id") or "").strip()
    name = _attach_safe_name((q or {}).get("name", ""))
    if not cid or not name:
        return {"ok": False, "error": "缺少 合同编号 或 文件名"}
    deny = _ensure_contract_visible(cid)
    if deny:
        return {"ok": False, "error": "合同不存在或无权查看"}
    try:
        raw = attach_store.fetch(cid, name, _current_company_id())
    except Exception as e:
        return {"ok": False, "error": f"读取失败：{type(e).__name__}: {e}"}
    if not raw:
        return {"ok": False, "error": "文件不存在"}
    low = name.lower()
    ctype = ("application/pdf" if low.endswith(".pdf")
             else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
             if low.endswith(".docx")
             else "application/msword" if low.endswith(".doc")
             else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
             if low.endswith(".xlsx")
             else "application/vnd.ms-excel")
    return {"ok": True, "bytes": raw, "ctype": ctype, "name": name}


def api_attachment_upload(data: dict) -> dict:
    """上传一个 PDF 作为某条动作的备注附件（base64 直传，仅本机落盘）。

    输入：{action_id, file_name, file_b64}
    规则（2026-10-19 第三十五轮）：一个动作可挂**多个** PDF ——
      · 不同文件名 → **追加**到该动作的附件列表；
      · 同名文件再次上传 → **覆盖**文件内容、列表不重复占位（＝「已上传的也能再上传」）；
      · 不再出现「新文件把旧文件挤掉」的行为（旧版是单选替换，已废弃）。
    附件列表写回 `actions.csv` 的 `attachment` 列（`;` 分隔，整段持写锁 + 原子落盘）。"""
    aid = str(data.get("action_id", "") or "").strip()
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    if not fname.lower().endswith(".pdf"):
        return {"ok": False, "error": "只支持上传 PDF 文件。"}
    if not b64:
        return {"ok": False, "error": "文件内容为空（未读取到 PDF 数据）。"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件内容解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空。"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False, "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB。"}
    # 头部魔数校验：PDF 以 %PDF- 开头，防止改名绕过扩展名检查
    if not raw[:5].startswith(b"%PDF-"):
        return {"ok": False, "error": "文件不是有效的 PDF（缺少 %PDF- 文件头）。"}

    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    cid = hit.contract_id
    # 2026-10-23：附件读写都要判权
    deny = _guard_contract_write(cid, _pool_dir(pool), "上传附件")
    if deny:
        return deny
    names = _attach_names(getattr(hit, "attachment", ""))

    # 2026-10-30：存储走 attach_store（配了 COS 就传桶里，没配就落本地磁盘）
    saved = attach_store.put(cid, fname, raw, _contract_company_id(cid, pool))
    existed = fname in names                 # 同名 = 覆盖内容（不重复追加）
    if not existed:
        names.append(fname)

    # 附件列表写回（读-改-写整段持锁）—— 按池定位。写不进去必须报错，
    # 否则会出现「文件传上去了、页面永远看不到附件」的假成功（11-23 实测）。
    if not _attach_set_column(aid, _attach_join(names), _pool_dir(pool)):
        return {"ok": False, "error": "附件已上传，但写回动作记录失败；请联系管理员。"}
    return {"ok": True, "action_id": aid, "file_name": fname, "added": not existed,
            "files": names, "total": len(names), "storage": saved["mode"],
            "rel_path": saved.get("key") or "", "bytes": len(raw)}


def api_attachment_delete(data: dict) -> dict:
    """删除某条动作的备注附件。输入：{action_id, file_name?}

    2026-10-19 第三十五轮：支持**只删其中一个**——
      · 传 `file_name` → 只删这一份（文件 + 列表里的该条）；
      · 不传 → 删掉该动作的**全部**附件（兼容旧调用）。"""
    aid = str(data.get("action_id", "") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    want = str(data.get("file_name", "") or "").strip()
    want = _attach_safe_name(want) if want else ""
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    # 2026-10-23：附件读写都要判权
    deny = _guard_contract_write(hit.contract_id, _pool_dir(pool), "修改附件")
    if deny:
        return deny
    names = _attach_names(getattr(hit, "attachment", ""))
    if not names:
        return {"ok": False, "error": "该动作没有附件。"}

    if want:
        if want not in names:
            return {"ok": False, "error": f"该动作没有这个附件：{want}"}
        removed = _attach_unlink(hit.contract_id, want)
        names = [n for n in names if n != want]
        _attach_set_column(aid, _attach_join(names), _pool_dir(pool))
        return {"ok": True, "action_id": aid, "file_name": want, "removed": removed,
                "files": names, "total": len(names)}

    removed_n = 0
    for n in names:
        if _attach_unlink(hit.contract_id, n):
            removed_n += 1
    _attach_set_column(aid, "", _pool_dir(pool))
    return {"ok": True, "action_id": aid, "file_name": ATTACH_SEP.join(names),
            "removed": removed_n > 0, "removed_count": removed_n, "files": [], "total": 0}


def api_attachment(q: dict) -> dict:
    """下载 / 预览某条动作的备注附件。?action=<action_id>&name=<文件名>&pool=<池>"""
    aid = str(q.get("action", "") or "").strip()
    led = _load_pool_ledger(q.get("pool"))
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    # 2026-10-23：附件下载按身份校验 —— 原来只要知道 action_id + 文件名就能下别人的 PDF 凭证。
    # 无权时统一回「不存在」，不暴露「这条动作存在但你没权限」，避免被用来探测。
    # 2026-11-20：改按动作的 `contract_ref`（合同主键）判，不再按编号 ——
    # 跨企业同编号时，编号比对会把别人合同的动作当成自己的（与 /api/actions 同一个漏洞）。
    _vis = _visible_cids()
    if _vis is not None and not _sub_visible(hit, _vis, _visible_refs()):
        return {"ok": False, "error": f"动作不存在：{aid}"}
    want = str(q.get("name", "") or "").strip()
    fname = _attach_safe_name(want or getattr(hit, "attachment", ""))
    _co = _contract_company_id(hit.contract_id, q.get("pool"))
    if not attach_store.exists(hit.contract_id, fname, _co):
        return {"ok": False, "error": f"附件不存在：{fname}"}
    if attach_store.enabled():
        # COS 私有桶：给一个短期签名链接，由浏览器直接去取（不经过应用转发）
        return {"ok": True, "redirect": attach_store.presign(hit.contract_id, fname, _co),
                "name": fname, "ctype": "application/pdf"}
    p = _attach_path(hit.contract_id, fname, _co)
    return {"ok": True, "path": p, "name": fname,
            "ctype": "application/pdf"}


def _node_attach_set(cid: str, nid: str, names, ledger_dir) -> bool:
    """把某应收节点的 `paid_attachment` 列写成 `;` 拼接的文件名（空列表 = 清空）。

    整段持该池写锁 + 原子落盘。回是否命中该节点行。"""
    d = Path(ledger_dir)
    path = d / "receivables.csv"
    val = ATTACH_SEP.join([n for n in (names or []) if str(n).strip()])
    hit = False
    with L.ledger_write_lock(d):
        # 库模式下文件不存在（path 只是虚拟路径），不能靠 exists() 拦
        rows = repo.read_table(path, unscope=True)
        for r in rows:
            if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid:
                r[NODE_ATTACH_COL] = val
                hit = True
        if hit:
            keys = _ext_col_keys("receivables", d)
            repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, keys), rows)
    return hit


def _node_find(pool: str, cid: str, nid: str):
    """按池取 (节点行 dict, 该池目录)。找不到回 (None, 目录)。

    2026-10-30：改为**按合同反查所在库**再读。原来固定读池根，
    而库模式下池根是空表 → 节点永远找不到（上传凭证/改/删全报「节点不存在」）。
    """
    base = _pool_dir(pool)
    d = _pool_dir(pool)
    path = d / "receivables.csv"
    if repo.db_mode():
        rows = repo.read_table(path, unscope=True)
        hit = next((r for r in rows
                    if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid), None)
        return hit, d
    if not path.exists():
        return None, d
    rows = repo.read_table(path)
    hit = next((r for r in rows
                if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid), None)
    return hit, d


def api_node_attachment_upload(data: dict) -> dict:
    """给某个**已收款**节点上传收款凭证 PDF（可多份）。

    输入：{contract_id, node_id, file_name, file_b64, pool}
    限制：只收 PDF（扩展名 + `%PDF-` 魔数双检）、单文件 ≤ ATTACH_MAX_BYTES；
         同名重复上传＝覆盖内容、列表不重复占位（与动作附件同口径）。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少合同编号或节点编号。"}
    if not fname.lower().endswith(".pdf"):
        return {"ok": False, "error": "只支持上传 PDF 文件。"}
    if not b64:
        return {"ok": False, "error": "文件内容为空（未读取到 PDF 数据）。"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件内容解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空。"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False,
                "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB。"}
    if not raw[:5].startswith(b"%PDF-"):
        return {"ok": False, "error": "文件不是有效的 PDF（缺少 %PDF- 文件头）。"}

    hit, d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：节点凭证读写也要判权
    deny = _guard_contract_write(cid, d, "上传收款凭证")
    if deny:
        return deny
    # 2026-10-27 用户口径：「上传 PDF 应该是常驻的，不要等确认收款」
    # → 未收款节点也允许上传凭证（原门禁已移除）。

    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    saved = attach_store.put(cid, fname, raw, _contract_company_id(cid, pool))
    existed = fname in names
    if not existed:
        names.append(fname)
    if not _node_attach_set(cid, nid, names, d):
        return {"ok": False, "error": "写回应收表失败（节点行未命中）。"}
    return {"ok": True, "pool": pool, "contract_id": cid, "node_id": nid,
            "file_name": fname, "added": not existed, "files": names, "total": len(names),
            "storage": saved["mode"], "rel_path": saved.get("key") or "", "bytes": len(raw)}


def api_node_attachment_delete(data: dict) -> dict:
    """删除节点收款凭证。输入：{contract_id, node_id, file_name?, pool}
    · 传 `file_name` → 只删这一份；不传 → 删该节点全部凭证。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    want_raw = str(data.get("file_name", "") or "").strip()
    want = _attach_safe_name(want_raw) if want_raw else ""
    if not cid or not nid:
        return {"ok": False, "error": "缺少合同编号或节点编号。"}
    hit, d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：凭证删除判权
    deny = _guard_contract_write(cid, d, "删除收款凭证")
    if deny:
        return deny
    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    if not names:
        return {"ok": False, "error": "该节点没有收款凭证。"}
    if want:
        if want not in names:
            return {"ok": False, "error": f"该节点没有这个凭证：{want}"}
        removed = _attach_unlink(cid, want)
        names = [n for n in names if n != want]
        _node_attach_set(cid, nid, names, d)
        # 2026-11-18：云端文件删不掉（密钥无 DeleteObject 权限 → COS 回 403）时，
        # 记录照样摘掉（否则用户永远清不掉传错的文件），但**必须把真相告诉用户**，
        # 不能像以前那样只回 ok 让人以为删干净、桶里却越积越多。
        _w = "" if removed else "台账记录已移除，但云端文件未能删除（存储密钥无删除权限，需管理员处理）"
        return {"ok": True, "file_name": want, "removed": removed, "files": names, "warn": _w}
    removed_n = sum(1 for n in names if _attach_unlink(cid, n))
    _node_attach_set(cid, nid, [], d)
    _w = "" if removed_n == len(names) else \
        f"台账记录已移除，但云端文件未能删除（{len(names) - removed_n} 个，存储密钥无删除权限）"
    return {"ok": True, "removed_count": removed_n, "files": [], "warn": _w}


def api_node_attachment(q: dict) -> dict:
    """下载 / 预览节点收款凭证。?contract=<cid>&node=<nid>&name=<文件名>&pool=<池>"""
    cid = str(q.get("contract", "") or "").strip()
    nid = str(q.get("node", "") or "").strip()
    pool = _norm_pool(q.get("pool"))
    hit, _d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：凭证下载判权（无权时统一回「不存在」，不暴露存在性）
    _vis = _visible_cids()
    if _vis is not None and str(cid) not in _vis:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    want = str(q.get("name", "") or "").strip()
    fname = _attach_safe_name(want or (names[0] if names else ""))
    if not fname:
        return {"ok": False, "error": "该节点没有收款凭证。"}
    _co = _contract_company_id(cid, pool)
    if not attach_store.exists(cid, fname, _co):
        return {"ok": False, "error": f"凭证不存在：{fname}"}
    if attach_store.enabled():
        # 2026-11-18：不再 302 跳 COS（COS 回的 Content-Disposition 是 attachment，
        # 浏览器照样下载）。改成服务端取回字节，由本服务发 inline 头。
        try:
            return {"ok": True, "body": attach_store.fetch(cid, fname, _co),
                    "name": fname, "ctype": "application/pdf"}
        except Exception as e:
            return {"ok": False, "error": f"取回凭证失败：{type(e).__name__}: {e}"}
    p = _attach_path(cid, fname, _co)
    return {"ok": True, "path": p, "name": fname, "ctype": "application/pdf"}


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
