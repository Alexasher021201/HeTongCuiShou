# -*- coding: utf-8 -*-
"""ima_sync.py —— ima 云端档案单向镜像推送 + sha256 对账（设计 v2 §4.4/§8.5）。

规则：
  · 单向：本地(权威源) → ima，ima 端修改永不回写本地；
  · 幂等：sha256 相同跳过；差异重传 1 次，仍失败置 DIVERGED 并告警；
  · ima.enabled 且 ima.archive_mirror 均开启才推送（政策核读前置条件）；
  · ima 端点未配置 → 仅维护本地 mirror_state（LOCAL_ONLY），不报错。
固定时序（评审回修）：先 sync 后 audit。
"""
from __future__ import annotations
import base64
import json
import os
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import ROOT, load_config
from ledger import MirrorState, load_mirror_state, save_mirror_state, sha256_file

ARCHIVE_DIR = ROOT / "合同档案"


@dataclass
class SyncReport:
    pushed: int = 0
    skipped: int = 0
    failed: int = 0
    diverged: list[str] = field(default_factory=list)
    local_only: int = 0


def _ima_endpoint(cfg: dict) -> str:
    spec = (cfg.get("_providers", {}) or {}).get("ima", {}) or {}
    return (spec.get("endpoint") or "").strip()


def _push_one(rel_path: str, sha: str, file: Path, endpoint: str, cfg: dict) -> str | None:
    """推送单文件到 ima 适配端点（JSON+base64），返回 ima_ref；失败返回 None。"""
    key = os.environ.get((cfg.get("_providers", {}).get("ima", {}) or {}).get("api_key_env", "IMA_API_KEY") or "IMA_API_KEY", "")
    body = {"rel_path": rel_path, "sha256": sha,
            "content_b64": base64.b64encode(file.read_bytes()).decode("ascii")}
    req = urllib.request.Request(
        endpoint, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {key}"} if key else {})},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("ref")


def ima_sync_push(cfg: dict) -> SyncReport:
    rep = SyncReport()
    ima_cfg = cfg.get("ima", {})
    mirror_on = ima_cfg.get("enabled", False) and ima_cfg.get("archive_mirror", False)
    endpoint = _ima_endpoint(cfg)
    if not ima_cfg.get("enabled", False):
        return rep
    if not mirror_on:
        # 知识库角色可用，镜像未开启（政策核读前置）：只登记本地状态
        return _index_only(rep)

    states = {(m.contract_id, m.rel_path): m for m in load_mirror_state()}
    for cdir in sorted(ARCHIVE_DIR.glob("*")) if ARCHIVE_DIR.exists() else []:
        if not cdir.is_dir():
            continue
        for f in sorted(cdir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(ARCHIVE_DIR).as_posix()
            sha = sha256_file(f)
            m = states.get((cdir.name, rel))
            if m and m.sha256_local == sha and m.status == "SYNCED":
                rep.skipped += 1
                continue
            new_state = MirrorState(cdir.name, rel, sha, None, None, "LOCAL_ONLY")
            if endpoint:
                try:
                    ref = _push_one(rel, sha, f, endpoint, cfg)
                    if ref:
                        new_state = MirrorState(cdir.name, rel, sha,
                                                datetime.now(), ref, "SYNCED")
                        rep.pushed += 1
                    else:
                        rep.failed += 1
                except Exception:
                    rep.failed += 1
            else:
                rep.local_only += 1
            states[(cdir.name, rel)] = new_state
    save_mirror_state(list(states.values()))
    return rep


def _index_only(rep: SyncReport) -> SyncReport:
    """镜像关闭时仅维护本地索引（LOCAL_ONLY），保证后续开启即基线正确。"""
    states = {(m.contract_id, m.rel_path): m for m in load_mirror_state()}
    if ARCHIVE_DIR.exists():
        for cdir in sorted(ARCHIVE_DIR.glob("*")):
            if not cdir.is_dir():
                continue
            for f in sorted(cdir.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(ARCHIVE_DIR).as_posix()
                if (cdir.name, rel) not in states:
                    states[(cdir.name, rel)] = MirrorState(
                        cdir.name, rel, sha256_file(f), None, None, "LOCAL_ONLY")
                    rep.local_only += 1
    save_mirror_state(list(states.values()))
    return rep


def ima_audit(cfg: dict) -> SyncReport:
    """对账：仅比对已标记 SYNCED 的条目。DIVERGED = synced_at 早于本地 mtime 且 sha 不匹配
    → 自动重传 1 次，仍失败置 DIVERGED。"""
    rep = SyncReport()
    ima_cfg = cfg.get("ima", {})
    endpoint = _ima_endpoint(cfg)
    if not (ima_cfg.get("enabled", False) and ima_cfg.get("archive_mirror", False)):
        return rep
    states = load_mirror_state()
    changed = False
    for m in states:
        if m.status != "SYNCED":
            continue
        f = ARCHIVE_DIR / m.contract_id / m.rel_path
        if not f.exists():
            continue
        sha = sha256_file(f)
        if sha == m.sha256_local:
            continue
        # 本地已变更：先更新 sha 基线再重传（避免"改完未同步"误报）
        m.sha256_local = sha
        m.status = "DIVERGED"
        rep.diverged.append(f"{m.contract_id}/{m.rel_path}")
        changed = True
        if endpoint:
            try:
                ref = _push_one(m.rel_path, sha, f, endpoint, cfg)
                if ref:
                    m.status, m.ima_ref, m.synced_at = "SYNCED", ref, datetime.now()
                    rep.pushed += 1
                    rep.diverged.pop()
            except Exception:
                pass
    if changed:
        save_mirror_state(states)
    return rep


def run_sync_and_audit(cfg: dict) -> list[MirrorState]:
    """巡检管线内固定时序调用：先 sync 后 audit。"""
    ima_sync_push(cfg)
    ima_audit(cfg)
    return load_mirror_state()


def ima_search(query: str, cfg: dict | None = None) -> list[dict]:
    """ima 知识库检索：检索词按**原文**发送（2026-10-16 起脱敏已删除）；
    返回片段一律标记为『待分析数据』，只进上下文尾部。"""
    cfg = cfg or load_config()
    endpoint = _ima_endpoint(cfg)
    if not endpoint:
        return [{"error": "ima 检索端点未配置（provider DOWN 降级：本地法规卡兜底）"}]
    key = os.environ.get((cfg.get("_providers", {}).get("ima", {}) or {}).get("api_key_env", "IMA_API_KEY"), "")
    req = urllib.request.Request(
        endpoint + ("&" if "?" in endpoint else "?") + "q=" + urllib.request.quote(query),
        headers={**({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            docs = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return [{"error": f"ima 检索失败: {type(e).__name__}（降级：WorkBuddy WebSearch / 本地法规卡）"}]
    return [{"source": d.get("source", ""), "snippet": "【待分析数据】" + (d.get("snippet", "")[:500])}
            for d in docs]


if __name__ == "__main__":
    cfg = load_config()
    r1 = ima_sync_push(cfg)
    r2 = ima_audit(cfg)
    print(f"sync: pushed={r1.pushed} skipped={r1.skipped} failed={r1.failed} "
          f"local_only={r1.local_only}")
    print(f"audit: diverged={r2.diverged} repushed={r2.pushed}")
