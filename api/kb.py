# -*- coding: utf-8 -*-
"""知识库（2026-12-03 从 server.py 第 1 步拆出）

向量索引的状态 / 检索 / 重建。语料范围按企业过滤（`_kb_scope_companies`）。

搬迁原则：原语句逐字搬，未改口径。调用点仍叫原来的函数名（server.py 里 import 回来），
所以行为和拆分前完全一致。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import attach_store
import auth
import company_requests as CQ
import notices as N
import ledger as L
import repo
import repo_db
import users as U
from compute import disp_contract_no, disp_node_no

_kb_name_cache: dict = {"at": 0.0, "map": {}}


def _company_name_map() -> dict:
    """企业 id → 企业名（60 秒缓存）。企业表是名字的唯一事实。"""
    now = time.time()
    if _kb_name_cache["map"] and now - _kb_name_cache["at"] < 60:
        return _kb_name_cache["map"]
    out: dict = {}
    try:
        import repo_db
        for r in repo_db.db.rows("SELECT id, name FROM company"):
            _id = str(r.get("id") or "").strip()
            if _id:
                out[_id] = str(r.get("name") or "").strip()
    except Exception:
        out = {}
    _kb_name_cache["map"] = out
    _kb_name_cache["at"] = now
    return out


def _kb_scope_companies():
    """知识库企业隔离口径（2026-11-23）。

    与台账同一套口径：企业闸看 `session.company_id`，超管/后台作业不过滤。

    两种「谁能看什么」：
      · 返回 None → 全部语料（超管）；
      · 返回 元组 → 公共语料（`templates` 根下、`文档/SOP`、config.yaml、操作手册）
        + 元组里这些企业的语料。具体清单只认 `vector_kb.corpus_sources()`，别在这里重列。

    名字怎么对上：语料目录名 vs 企业表 `name`，**宽松匹配**（互相包含即算同一家），
    因为目录叫「晨越」、企业注册名可能叫「深圳晨越建管有限公司」。
    **对不上就谁都搜不到**（fail closed）—— 宁可某块资料暂时搜不到，也不给别的企业看。
    设置了却对不上时，`/api/kb_status` 里的 `corpus_companies` 与 `my_tags` 能直接看出来。
    """
    s = repo.current_session()
    if s.sees_all():
        return None
    cid = str(getattr(s, "company_id", "") or "").strip()
    if not cid:
        return ()                      # 无企业归属的账号：只看公共语料
    name = _company_name_map().get(cid, "")
    if not name:
        return ()                      # 企业被删/名字读不到：只看公共语料
    import vector_kb as VK
    tags = {t for t in VK.companies_in_corpus() if t in name or name in t}
    return tuple(sorted(tags))


def api_kb_search(q: str, top: int = 4) -> dict:
    """向量通道检索接口：本地 TF-IDF + ima 云端双通道（按企业隔离，见 _kb_scope_companies）。"""
    from vector_kb import search as kb_search
    return kb_search(q, top_k=max(1, min(int(top or 4), 10)),
                     companies=_kb_scope_companies())


def api_kb_status() -> dict:
    """向量通道状态：本地索引统计 + ima 凭证配置情况 + 企业隔离是否符合预期。"""
    import vector_kb as VK
    idx = VK.VectorIndex().load_or_build()
    cid, key = VK._ima_credentials()
    tags = VK.companies_in_corpus()
    mine = _kb_scope_companies()
    # 语料目录名对不上任何企业名 → 这块资料谁（除超管）都搜不到。
    # 这是 fail closed 的代价，必须能一眼看见，否则就是「资料莫名搜不到」的悬案。
    names = list(_company_name_map().values())
    orphan = [t for t in tags if not any(t in n or n in t for n in names)]
    # 2026-11-28：知识库页要能看出「索引里到底装了什么」—— 按 doc_id 聚合块数，
    # 再给索引文件的落盘大小。原来只有总数，看不出哪份文档占了多数、哪份没被读到。
    _detail: dict = {}
    for _ch in getattr(idx, "chunks", []):
        _k = str(getattr(_ch, "doc_id", "") or "(未命名)")
        _it = _detail.setdefault(_k, {"doc_id": _k,
                                      "title": str(getattr(_ch, "title", "") or _k),
                                      "chunks": 0})
        _it["chunks"] += 1
    _corpus_detail = sorted(_detail.values(), key=lambda x: -x["chunks"])
    try:
        _st = VK.INDEX_FILE.stat()
        _bytes, _mtime = _st.st_size, time.strftime("%Y-%m-%d %H:%M", time.localtime(_st.st_mtime))
    except Exception:
        _bytes, _mtime = 0, ""
    # 上次手动重建的留痕（点「重建本地索引」时写，见 api_kb_rebuild）
    try:
        _reb = json.loads((VK.INDEX_FILE.parent / "kb_rebuild.json").read_text(encoding="utf-8"))
    except Exception:
        _reb = {}
    return {"local": idx.stats(), "ima_configured": bool(cid and key),
            "corpus": VK.corpus_sources(),
            "corpus_detail": _corpus_detail,
            "index_bytes": _bytes,
            "index_mtime": _mtime,
            "last_rebuild": _reb,
            "corpus_companies": tags,      # 语料里实际出现的目录标签（磁盘事实）
            "my_tags": None if mine is None else list(mine),   # None=全部（超管）
            "orphan_companies": orphan}    # 对不上企业名的标签（谁都不给看）


def api_kb_rebuild() -> dict:
    """强制重建本地向量索引（语料变更后调用）。

    2026-11-28：重建成功写一份 `runtime/kb_rebuild.json`（时间/块数/词数/操作人），
    原来只弹个 toast，刷新就没了 —— 排查「索引是不是旧的」时无从比对。
    """
    import vector_kb as VK
    idx = VK.VectorIndex().build()
    st = idx.stats()
    rec = {}
    try:
        me = auth.get_request_user() or {}
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "chunks": int(st.get("chunks") or 0),
               "vocab": int(st.get("vocab") or 0),
               "user": str(me.get("name") or "")}
        # INDEX_FILE 是 vector_kb 的模块常量，不是 VectorIndex 的属性
        (VK.INDEX_FILE.parent / "kb_rebuild.json").write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return {"ok": True, **st, "last_rebuild": rec}
