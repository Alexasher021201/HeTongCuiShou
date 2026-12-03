# -*- coding: utf-8 -*-
"""文书草稿（2026-12-03 从 server.py 第 1 步拆出）

草稿列表 / 读取 / 删除。合同编号与逾期附注是**锁字段**，真实值只存文件头 `HTCS_FIELDS`，正文只留占位符。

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

from api_base import (ROOT, _visible_cids)
def api_drafts(cid: str | None = None) -> list[dict]:
    """草稿库列表。**按修改时间倒序**（最新生成的排最上面）。

    在后端排（前端只按返回顺序渲染）。用 mtime 而不是文件名——文件名里的日期是
    「生成日期」、vN 是当天第几份，跨日混排时按名字排会乱（v10 会排到 v2 前面）。
    mtime 相同时按 合同号 → 文件名 兜底，保证顺序稳定可复现。
    """
    # 2026-11-10 用户口径：片区经理/项目负责人**看不到文书工作台**（整页隐藏），
    # 接口层也一并拒绝 —— 否则直连 /api/drafts 还能把草稿清单捞出来。
    _me = auth.get_request_user() or {}
    if _me.get("role") in (U.ROLE_ZONE, U.ROLE_CLERK):
        return []      # 片区经理 / 项目负责人：整页不显示，接口也不给数据
    base = ROOT / "文书草稿"
    rows = []
    # 2026-11-10 跨企业补漏：草稿是磁盘文件、没有企业字段 —— 原来企业B 能列出金泽全部草稿。
    # 用「可见合同集合」做交集：草稿目录名就是合同号，看不见的合同，草稿也当不存在。
    _vis_dr = _visible_cids()
    if base.exists():
        for f in base.rglob("*.md"):
            if f.name.startswith(".") or cid and f.parent.name != cid:
                continue
            if _vis_dr is not None and f.parent.name not in _vis_dr:
                continue
            st = f.stat()
            rows.append({"contract_id": f.parent.name, "name": f.name,
                         "path": str(f.relative_to(ROOT)),
                         "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                         "size": st.st_size,
                         "_t": st.st_mtime})
    rows.sort(key=lambda x: (-x["_t"], x["contract_id"], x["name"]))
    for r in rows:
        r.pop("_t", None)
    return rows


def api_read_draft(rel: str) -> dict:
    # 2026-11-10：列表已经对片区/项目负责人关了，正文却没关 —— 拿到 path 就能读。
    _me = auth.get_request_user() or {}
    if _me.get("role") in (U.ROLE_ZONE, U.ROLE_CLERK):
        return {"ok": False, "error": "当前身份未开通文书工作台"}
    p = (ROOT / rel).resolve()
    if ROOT.resolve() not in p.parents or "文书草稿" not in str(p):
        return {"ok": False, "error": "非法路径"}
    _vis_dr = _visible_cids()
    if _vis_dr is not None and p.parent.name not in _vis_dr:
        return {"ok": False, "error": "草稿不存在"}
    if not p.exists():
        return {"ok": False, "error": "文件不存在"}
    # 2026-11-27：正文只给 token 版（锁字段的真实值不进正文），真实值单独返回给前端渲染。
    # 旧草稿（明文编号 / 明文附注）在这里一次性转 token，不写盘，保存时才落盘。
    fields, body = _draft_normalize(p.read_text(encoding="utf-8"))
    return {"ok": True, "content": body, "fields": fields,
            "notes": [fields["逾期附注"]] if fields.get("逾期附注") else []}


def _draft_path_or_none(rel: str):
    """把前端回传的相对路径解析成「文书草稿」目录内的安全路径；越界一律拒绝。"""
    if not rel or not rel.strip():
        return None
    drafts_root = (ROOT / "文书草稿").resolve()
    p = (ROOT / rel.strip()).resolve()
    if p == drafts_root or drafts_root not in p.parents:
        return None
    if p.suffix.lower() != ".md":
        return None
    return p


# 文书里的**锁字段**：合同编号、逾期附注。
# 两个都是系统按台账算出来/填进来的，不是给人改的字；界面上标灰，正文里只留占位符。
#
# 2026-11-27 三次重做（用户原话：「凡是备注和标灰的都是不能编辑复制的…搞个不可编辑复制
# 字段然后把这些放进去不就好了」）。前两版的病根都是一样的：**按文本锚点去挑、保存时再
# 拒绝**，等于「可改不可存」。模板 A 里压根没有 `【逾期附注】` 那一行，锚点集合为空 →
# 整份草稿零保护，用户把 `（合同编号：CY-2023-LG-BL-002）` 删掉也能存（11-27 11:36 实例）。
#
# 这一版改成**字段化 + 结构化**：
#   · 正文里只留 `【合同编号】` / `【逾期附注】` 两个 token（`_fill` 跳过不填）；
#   · 真实值存文件头 `<!-- HTCS_FIELDS: {"合同编号":"…","逾期附注":"…"} -->`；
#   · 前端把 token 渲染成 `span.dl-lock`（灰、选不中、contenteditable=false），
#     编辑态是独立 DOM 节点，删不掉也选不中；保存时按 token 序列校验，值只从盘上取。
#   · 旧格式（`HTCS_NOTE` 或更早的明文附注/编号）读取时一次性转 token，不写盘。
#
# 七个附注形态与 `_fill_map` 的四档完全对应，改动那边记得同步这边。
_NOTE_PH = "【逾期附注】"
_CID_PH = "【合同编号】"


_NOTE_HEADER_RE = re.compile(r"^<!-- HTCS_NOTE: (.*) -->\r?\n")
_FIELDS_HEADER_RE = re.compile(r"^<!-- HTCS_FIELDS: (.*) -->\r?\n")
_DRAFT_NOTE_RE = re.compile(
    r"（(?:保修金延期两年，)?(?:逾期\s*[\d,]+\s*天|逾期天数不详)）"
    r"|（(?:未竣工验收|已结清|未逾期)）")
_CID_INLINE_RE = re.compile(r"（合同编号：([^）\n]*)）")


def _draft_tokenize_cid(fields: dict, body: str) -> tuple[dict, str]:
    """把旧稿正文里的明文 `（合同编号：XXX）` 换成 token，值补进 fields。

    匹配不到（比如编号已被删坏成半截）就原样留着 —— 不猜、不补，坏稿得人工修。
    """
    if _CID_PH in body:
        return fields, body
    m = _CID_INLINE_RE.search(body)
    if not m or not m.group(1).strip():
        return fields, body
    fields.setdefault("合同编号", m.group(1))
    return fields, body[:m.start()] + f"（合同编号：{_CID_PH}）" + body[m.end():]


def _draft_normalize(text: str) -> tuple[dict, str]:
    """草稿全文 → (锁字段字典, token 化正文)。

    读时兼容三种历史格式，一律转成 token 正文（不写盘，保存时才落盘）：
      ① 新格式 `HTCS_FIELDS`（JSON，合同编号 + 逾期附注）；
      ② 1.2.158/159 的 `HTCS_NOTE`（只有附注）；
      ③ 1.2.157 及之前：正文里直接是真实括号附注 / 明文编号。
    """
    text = str(text or "")
    m = _FIELDS_HEADER_RE.match(text)
    if m:
        try:
            raw = json.loads(m.group(1) or "{}")
        except Exception:
            raw = {}
        fields = {k: str(v) for k, v in (raw or {}).items() if str(v).strip()}
        return fields, text[m.end():]
    m = _NOTE_HEADER_RE.match(text)
    if m:
        fields = {"逾期附注": m.group(1)} if m.group(1) else {}
        return _draft_tokenize_cid(fields, text[m.end():])
    notes: list[str] = []

    def _sub(mm):
        notes.append(mm.group(0)[1:-1])       # 去掉全角括号，只留附注正文
        return "（" + _NOTE_PH + "）"

    body = _DRAFT_NOTE_RE.sub(_sub, text)
    fields = {"逾期附注": notes[0]} if notes else {}
    return _draft_tokenize_cid(fields, body)


def api_draft_delete(data: dict) -> dict:
    """删除草稿库里的单个草稿文件（草稿库「操作」栏的「删除」）。

    安全边界与 api_draft_save 完全一致：复用 _draft_path_or_none()，
    路径必须落在 ROOT/文书草稿/ 下、且必须是 .md，越界一律「非法草稿路径」。
    只删这一个文件，不动目录、不碰别的草稿（目录空了也留着，方便下次直接落盘）。
    """
    rel = str(data.get("path") or "").strip()
    p = _draft_path_or_none(rel)
    if p is None:
        return {"ok": False, "error": "非法草稿路径"}
    if not p.exists():
        return {"ok": False, "error": "文件不存在（可能已被删除，刷新一下草稿库）"}
    if not p.is_file():
        return {"ok": False, "error": "该路径不是文件，已拒绝"}
    name, cid = p.name, p.parent.name
    p.unlink()
    return {"ok": True, "name": name, "contract_id": cid, "path": rel}
