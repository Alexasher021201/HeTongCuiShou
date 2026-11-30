# -*- coding: utf-8 -*-
"""企业删除申请（2026-11-10）：超管二次输入企业名 → 通知里点确认 → 才真删。

为什么走"申请 + 通知确认"而不是直接删：
  · 删企业是**不可逆**操作，点错一次要重新建企业、重新分账号；
  · 用户口径要"二次输入 + 通知确认留痕"，两者都要落到库里，事后能查是谁发起、谁批的；
  · 复用现成的铃铛（站内通知）当审批入口，不新增页面，轻量。

状态机：PENDING → APPROVED（真删）/ REJECTED（不删）。
铁律：只有**空企业**能删，且系统至少保留一个企业 —— 这两条在 server 侧再校验一次，
      审批那一刻重新查，防止"申请时是空的、批准前被塞了数据"。

存放：`台账/company_requests.csv`（走库时是 company_request 表）。
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

FILE_NAME = "company_requests.csv"
COLS = ["request_id", "company_id", "company_name", "confirm_text", "snapshot",
        "status", "requester_id", "requester_name", "created_at",
        "reviewer_id", "reviewer_name", "reviewed_at", "note"]

ST_PENDING = "PENDING"
ST_APPROVED = "APPROVED"
ST_REJECTED = "REJECTED"


def path_of(ledger_dir: Path | str | None = None) -> Path:
    from ledger import LEDGER_DIR
    d = Path(ledger_dir) if ledger_dir else LEDGER_DIR
    return d / FILE_NAME


def load(ledger_dir: Path | str | None = None) -> list[dict]:
    """读全部删企业申请（库模式下没有 CSV，不能靠文件存在性判断，见 notices.load 的说明）。"""
    import repo
    return repo.read_table(path_of(ledger_dir), unscope=True)


def _save(rows: list[dict], ledger_dir: Path | str | None = None) -> None:
    import repo
    repo.write_csv(path_of(ledger_dir), COLS, rows)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def add(*, company_id: str, company_name: str, confirm_text: str, snapshot: str,
        requester_id: str, requester_name: str,
        ledger_dir: Path | str | None = None) -> dict:
    ts = _now()
    rid = hashlib.sha1(f"{company_id}|{ts}|{requester_id}".encode("utf-8")).hexdigest()[:12]
    row = {"request_id": rid, "company_id": company_id, "company_name": company_name,
           "confirm_text": confirm_text, "snapshot": snapshot,
           "status": ST_PENDING, "requester_id": requester_id,
           "requester_name": requester_name, "created_at": ts,
           "reviewer_id": "", "reviewer_name": "", "reviewed_at": "", "note": ""}
    rows = load(ledger_dir)
    rows.append(row)
    _save(rows, ledger_dir)
    return row


def get(request_id: str, ledger_dir: Path | str | None = None) -> dict | None:
    return next((r for r in load(ledger_dir) if r.get("request_id") == request_id), None)


def update(request_id: str, **fields) -> dict | None:
    rows = load()
    hit = next((r for r in rows if r.get("request_id") == request_id), None)
    if hit is None:
        return None
    hit.update({k: v for k, v in fields.items() if k in COLS})
    _save(rows)
    return hit


def pending_for(company_id: str, ledger_dir: Path | str | None = None) -> dict | None:
    """该企业是否已有一条待确认的删除申请（防止重复发起、铃铛刷屏）。"""
    for r in load(ledger_dir):
        if str(r.get("company_id")) == str(company_id) and r.get("status") == ST_PENDING:
            return r
    return None
