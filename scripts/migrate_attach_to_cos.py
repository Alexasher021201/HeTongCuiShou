# -*- coding: utf-8 -*-
"""把本地 `附件/` 里的历史 PDF 迁到 COS（2026-10-30）

用法：
    python scripts/migrate_attach_to_cos.py            # 只看要传什么（不传）
    python scripts/migrate_attach_to_cos.py --apply    # 真的传

规则：
  · 本地 `附件/<合同>/<文件>.pdf` → COS `<PREFIX>/<合同>/<文件>.pdf`
  · 同名对象已存在 → 跳过（不覆盖，避免把线上新文件冲掉）
  · 传完**不删本地**：留一份本地副本更安全，确认无误后手工删目录即可

⚠️ 迁移只做上传，不做删除 —— 当前密钥无 DeleteObject 权限。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import attach_store as A  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / "附件"


def main() -> int:
    if not A.enabled():
        print("❌ COS 未配置（需要 HTCS_COS_BUCKET / REGION / SECRET_ID / SECRET_KEY）")
        return 1
    apply = "--apply" in sys.argv

    if not LOCAL.is_dir():
        print("本地没有 附件/ 目录，无需迁移")
        return 0

    files = [p for p in LOCAL.rglob("*") if p.is_file()]
    if not files:
        print("本地附件目录为空，无需迁移")
        return 0

    existing = {o["key"] for o in A.list_objects()}

    todo, skip = [], []
    for p in files:
        rel = p.relative_to(LOCAL)
        if len(rel.parts) < 2:
            print(f"  ⚠ 跳过（不在合同目录下）：{rel}")
            continue
        cid, fname = rel.parts[0], rel.parts[-1]
        key = A.key_of(cid, fname)
        (skip if key in existing else todo).append((p, cid, fname, key))

    print(f"本地附件 {len(files)} 个：待传 {len(todo)} 个，已存在跳过 {len(skip)} 个")
    for p, cid, fname, key in todo:
        print(f"  → {cid}/{fname}  ({p.stat().st_size} 字节)  ⇒ {key}")

    if not apply:
        print("\n（预演，没有上传。加 --apply 才真的传）")
        return 0

    ok = fail = 0
    for p, cid, fname, key in todo:
        try:
            A.put(cid, fname, p.read_bytes())
            ok += 1
            print(f"  ✅ {fname}")
        except Exception as e:
            fail += 1
            print(f"  ❌ {fname}: {e}")
    print(f"\n完成：成功 {ok}，失败 {fail}。本地文件未删除。")
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
