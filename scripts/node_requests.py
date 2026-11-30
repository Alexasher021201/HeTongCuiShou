# -*- coding: utf-8 -*-
"""节点变更申请（2026-10-24）：项目负责人/片区经理改节点 → 经营部/超管审核 → 通过才落库。"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import repo

FILE_NAME = "node_requests.csv"
COLS = ["request_id", "pool", "lib", "contract_id", "contract_name", "nodes_json",
        "company_id",   # 2026-11-10：申请归属企业，通知与审核都按它隔离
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
    """读全部节点申请。

    ⚠️ 2026-11-10 修复：同上 —— 库模式下台账目录没有 CSV，`p.exists()` 恒 False，
    导致**待审核列表永远空、审批一律报"申请不存在"**。read_table 自己会走库。
    """
    return repo.read_table(path_of(ledger_dir), unscope=True)


def _save(rows: list[dict], ledger_dir: Path | str | None = None) -> None:
    repo.write_csv(path_of(ledger_dir), COLS, rows)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def add(*, pool: str, lib: str, contract_id: str, contract_name: str,
        nodes: list[dict], requester_id: str, requester_name: str,
        company_id: str = "", ledger_dir: Path | str | None = None) -> dict:
    ts = _now()
    rid = hashlib.sha1(f"{contract_id}|{ts}|{requester_id}".encode("utf-8")).hexdigest()[:12]
    row = {"request_id": rid, "pool": pool, "lib": lib, "contract_id": contract_id,
           "contract_name": contract_name,
           "nodes_json": json.dumps(nodes, ensure_ascii=False),
           "company_id": str(company_id or ""),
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


def latest_for(contract_id: str, pool: str = "", lib: str = "") -> dict | None:
    """某合同最近一条申请（前端显示 待审核/已通过/已拒绝 用）。"""
    rows = [r for r in load() if str(r.get("contract_id")) == str(contract_id)]
    if pool:
        rows = [r for r in rows if str(r.get("pool")) == pool]
    if lib:
        rows = [r for r in rows if str(r.get("lib")) == lib]
    return rows[-1] if rows else None
