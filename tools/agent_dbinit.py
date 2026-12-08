#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""建表：把 sql/01_schema.sql 整个跑一遍（2026-12-07）

为什么整份跑而不是"只跑新增的那张表"
------------------------------------
`sql/01_schema.sql` 里全部是 `CREATE TABLE IF NOT EXISTS`，本身幂等 ——
所以整份执行对已有库是无害的空操作，对新库是一次到位。
如果另写一份"只建 agent_token"的小 SQL，就等于表结构有了两个源，
下次改字段必然漏一处（这个项目在版本号/编号/safe_name 上已经各踩过一次）。

用法：
    python tools/agent_dbinit.py            # 建表（幂等）
    python tools/agent_dbinit.py --check    # 只看 agent_token 在不在

⚠️ 只建表，不导数据、不迁移、不动任何既有行。导入/迁移是 tools/migrate_*.py 的事。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

import repo_db  # noqa: E402


SCHEMA = ROOT / "sql" / "01_schema.sql"


def _statements(sql: str) -> list[str]:
    """按分号切语句，跳过纯注释段。

    够用就行：本文件里没有存储过程/触发器，不存在分号在语句内部的情况。
    加个断言兜底 —— 万一将来有人往里写 DELIMITER，这里会直接报错而不是静默切错。
    """
    assert "DELIMITER" not in sql.upper(), "01_schema.sql 里出现了 DELIMITER，本切分器不支持"
    out: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines():
        if line.strip().startswith("--"):
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            buf = []
            if stmt and stmt != ";":
                out.append(stmt)
    return out


def main(argv: list[str]) -> int:
    if "--check" in argv:
        try:
            r = repo_db.db.rows("SHOW TABLES LIKE 'agent_token'")
            print("agent_token 存在" if r else "agent_token 不存在")
            return 0 if r else 1
        except Exception as e:
            print(f"连不上库：{type(e).__name__}: {e}")
            return 2

    sql = SCHEMA.read_text(encoding="utf-8")
    stmts = _statements(sql)
    ok = fail = 0
    for s in stmts:
        try:
            repo_db.db.run(s)
            ok += 1
        except Exception as e:
            fail += 1
            first = s.strip().splitlines()[0][:60]
            print(f"  ✗ {first} → {type(e).__name__}: {e}")
    print(f"执行完成：{ok} 条成功 / {fail} 条失败（共 {len(stmts)} 条）")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
