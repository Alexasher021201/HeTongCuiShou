# -*- coding: utf-8 -*-
"""probe_providers.py —— 四 Provider 健康探测（并发、超时 3s，设计 v2 §8.4）。
探测结果写 备份/provider_health.json，两次巡检之间冻结（路由确定性，防缓存抖动）。
"""
from __future__ import annotations
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import ROOT

TIMEOUT_S = 3.0


def _probe_one(name: str, spec: dict) -> dict:
    if not spec.get("enabled", False):
        return {"status": "DISABLED", "latency_ms": None}
    endpoint = (spec.get("endpoint") or "").strip()
    if not endpoint:
        return {"status": "NO_ENDPOINT", "latency_ms": None}
    key = os.environ.get(spec.get("api_key_env", "") or "", "")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(endpoint, headers=headers, method="HEAD")
    try:
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=TIMEOUT_S):
            pass
        return {"status": "UP", "latency_ms": round((time.perf_counter() - t0) * 1000)}
    except urllib.error.HTTPError as e:
        # 405/404 等仍证明端点活着（HEAD 不被支持）
        if e.code in (403, 404, 405, 401):
            return {"status": "UP", "latency_ms": None}
        return {"status": "DOWN", "latency_ms": None, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"status": "DOWN", "latency_ms": None, "error": type(e).__name__}


def probe_all(cfg: dict) -> dict[str, dict]:
    providers = cfg.get("_providers", {})
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {name: ex.submit(_probe_one, name, spec)
                   for name, spec in providers.items() if spec.get("kind") != "MCP_KNOWLEDGE"}
    return {k: f.result() for k, f in futures.items()}


def load_health() -> dict:
    p = ROOT / "备份" / "provider_health.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("health", {})
    except Exception:
        return {}


if __name__ == "__main__":
    from config_loader import load_config
    cfg = load_config()
    health = probe_all(cfg)
    print(json.dumps(health, ensure_ascii=False, indent=2))
