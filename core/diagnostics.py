# -*- coding: utf-8 -*-
"""启动自检（2026-12-03 第 2 步·第八批：从 server.py 按职责拆出）

这三个函数只回答一个问题：**「现在这份数据/配置有没有结构性毛病？」**
它们不服务任何接口，只在 `main()` 启动时跑一遍，健康就闭嘴，有问题打一行提示。

    _purge_orphans            清掉指向不存在合同的孤儿记录
    _header_map_selfcheck     表头字典自检（同一表头映射到多个标准列、缺必填等）
    _cross_lib_label_report   跨池同名列报告（动态列 key 按池编号，同名不同 xN 不是故障，
                              但「新增池/新增列」的影响面要看得见）

原则（沿用 2026-11-14 用户口径）：**附属产物坏了不能让整个系统起不来** ——
调用方（main）用 try/except 包着，自检抛异常只打提示，不中断启动。

为什么放 core 而不是 api：它不对应任何路由，是启动期工具，被 server 调用。
"""
from __future__ import annotations

import re
from pathlib import Path

import ledger as L
import repo_db

from api_base import ROOT

def _nk_label(s) -> str:
    """表头名归一（去所有空白/换行）—— 列名比对的唯一口径，与 `_ext_cols_from_header` 一致。"""
    return re.sub(r"\s+", "", str(s or ""))


def _header_map_selfcheck() -> list[str]:
    """表头档案 vs 动态列注册表的一致性检查。**只报告，不修、不拦启动**。

    查三类问题（都是这次故障的真实形态）：
      ① 同一池同一 idx 挂了两列（展示顺序错乱、排序不稳定）；
      ② 档案里的动态列（std 为空）在注册表找不到同名 label（这列的值取出来是空）；
      ③ 注册表里的标准列不在 `CONTRACT_COLS` 里（写库会直接报列不存在）。
    返回问题清单，空 = 健康。
    """
    from api.contracts import _header_map_in_db   # 延迟 import：core 不依赖 api 的模块级顺序
    problems: list[str] = []
    if not _header_map_in_db():
        return problems
    try:
        import repo_db
        for r in repo_db.db.rows(
                "SELECT company_id, pool_key, idx, COUNT(*) n, "
                "GROUP_CONCAT(raw ORDER BY id SEPARATOR ' | ') raws "
                "FROM header_map GROUP BY company_id, pool_key, idx HAVING COUNT(*) > 1"):
            problems.append(f"{r['company_id']}/{r['pool_key']} 池第 {r['idx']} 列挂了 "
                            f"{r['n']} 个表头：{r['raws']}")
        reg: dict[tuple[str, str], set[str]] = {}
        for r in repo_db.db.rows(
                "SELECT company_id, pool_key, label FROM ext_col WHERE tbl='contracts'"):
            reg.setdefault((str(r["company_id"]), str(r["pool_key"])), set()).add(
                _nk_label(r["label"]))
        for r in repo_db.db.rows(
                "SELECT company_id, pool_key, raw FROM header_map "
                "WHERE std IS NULL OR std=''"):
            _k = (str(r["company_id"]), str(r["pool_key"]))
            if _nk_label(r["raw"]) not in reg.get(_k, set()):
                problems.append(
                    f"{_k[0]}/{_k[1]} 池的动态列「{r['raw']}」在注册表里没有 key，"
                    f"这列的值会读成空")
        for r in repo_db.db.rows(
                "SELECT DISTINCT std FROM header_map WHERE std IS NOT NULL AND std<>''"):
            if str(r["std"]) not in L.CONTRACT_COLS:
                problems.append(f"表头档案里的标准列「{r['std']}」不是台账字段，写回会报错")
    except Exception as exc:
        problems.append(f"自检执行失败：{type(exc).__name__}: {exc}")
    return problems


def _cross_lib_label_report() -> str:
    """跨池同名列的影响面（**提示，不是故障**）。2026-11-24。

    动态列 key 按池编号，同一表头名在不同池可能落到不同 `xN`（本地 2 个池实测 17 个，
    例如「未收款」润达池=`x21`、晨越池=`x15`）。取列现在一律走 `Contract.col()` 带池作用域，
    所以它本身不出错；但**新增池/新增列时**要能立刻看到"哪些列名跨池不一致"，
    免得下次又有人写一个"首个命中"的取法。返回一行摘要，空 = 没有跨池同名列。
    """
    from api.contracts import _header_map_in_db   # 延迟 import，同 _header_map_selfcheck
    if not _header_map_in_db():
        return ""
    try:
        import repo_db
        # label → {池: {列号集合}}：只有「跨池且列号不一致」才算问题，
        # 同池内部的同名重复由 `_header_map_selfcheck` 的 ① ② 管。
        by: dict[str, dict[str, set[str]]] = {}
        for r in repo_db.db.rows(
                "SELECT label, col_key, pool_key FROM ext_col WHERE tbl='contracts'"):
            by.setdefault(_nk_label(r["label"]), {}).setdefault(
                str(r["pool_key"]), set()).add(str(r["col_key"] or ""))
        multi = {k: v for k, v in by.items()
                 if len({kk for s in v.values() for kk in s}) > 1}
        if not multi:
            return ""
        sample = "、".join(
            f"{k}({'/'.join(f'{p}:{sorted(s)[0]}' for p, s in sorted(v.items()))})"
            for k, v in list(multi.items())[:3])
        return (f"跨池同名但列号不同的表头 {len(multi)} 个（如 {sample}）；"
                f"取列一律用 Contract.col()，别用「首个命中」")
    except Exception:
        return ""


def _purge_orphans() -> None:
    """清掉"主人已经不在"的残留行（2026-11-10 回归发现）。

    删除账号/企业时不会级联删通知和池配置，跑多轮测试后攒出：
      · pool 里挂着已删除企业的两行（池1/池2）
      · notice 里发给已删除账号的权限通知
    这里在启动时做一次幂等清理；只删**确定失效**的行，不动任何业务数据。
    """
    try:
        import repo_db
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE p FROM pool p LEFT JOIN company c ON c.id=p.company_id "
                            "WHERE c.id IS NULL")
                cur.execute("DELETE n FROM notice n LEFT JOIN app_user u ON u.user_id=n.to_user "
                            "WHERE n.to_user<>'' AND u.user_id IS NULL")
                # 2026-11-27：lib 表下线后，池/企业不存在的表头字典与扩展列也成了孤儿，
                # 一并清掉（同样只删「确定失效」的行，不碰任何业务数据）。
                cur.execute("DELETE h FROM header_map h LEFT JOIN pool p "
                            "ON p.company_id=h.company_id AND p.pool_key=h.pool_key "
                            "WHERE p.pool_key IS NULL")
                cur.execute("DELETE e FROM ext_col e LEFT JOIN pool p "
                            "ON p.company_id=e.company_id AND p.pool_key=e.pool_key "
                            "WHERE p.pool_key IS NULL")
    except Exception:
        pass
