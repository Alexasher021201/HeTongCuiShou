# -*- coding: utf-8 -*-
"""合同管理与催收系统 1.0 —— Web 服务端（Python 标准库，零第三方依赖）。

页面布局参考《AI 人力资源管理助手》：侧边栏导航 + 多视图工作台。
- 确定性引擎全部复用 core/（巡检/利息/时效/驾驶舱）；
- 大模型走 DeepSeek 云端直连（OpenAI 兼容协议，密钥存 runtime/config.json）；
- ⚠️ 2026-10-16 用户口径：本系统将放到自建云服务器上运维，**脱敏 / 数据分级 / S3 拦截 /
  文书门禁全部删除**（见 文档/系统现状与接续.md（10-16 口径））。台账切片与手打内容**按原文**发往模型；
  每次调用仍写一条审计 jsonl（只记 provider / 延迟 / token 用量，供运维看调用量）。

启动：python server.py  →  http://127.0.0.1:8771
"""
from __future__ import annotations

import base64
import csv
import hashlib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "core"))

import ledger as L                                    # noqa: E402
import config_loader                                   # noqa: E402
import repo                                            # noqa: E402  台账唯一数据入口（2026-10-23）
import auth                                            # noqa: E402  登录会话（2026-10-23）
import users as U                                      # noqa: E402  用户与权限分配（2026-10-23）
import agent_tokens                                    # noqa: E402  智能体令牌（2026-12-07）
from agent import dispatch as _agent_dispatch          # noqa: E402  智能体唯一执行入口
from agent import registry as _agent_registry           # noqa: E402  工具注册表（启动自检）
from agent.tools.export import api_agent_file  # noqa: E402  导出件下载
from agent.adapters.http import (api_agent_chat, api_agent_confirm,  # noqa: E402
                                 api_agent_mcp, api_agent_status,
                                 api_agent_tool, api_agent_tools, api_a2a, api_a2a_card)
import notices as N
import company_requests as CQ                                 # noqa: E402  删企业申请（2026-11-10）
import audit_log as AL                                       # noqa: E402  操作日志（2026-11-10）
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)  # noqa: E402
from pathlib import Path

# 监听地址 / 端口（2026-10-22 上云改造）：
#   · 本机双击「启动合同管理系统.bat」→ 默认 127.0.0.1:8771（保持原行为，不对外暴露）
#   · 容器内由 docker-compose 注入 APP_HOST=0.0.0.0 / APP_PORT=8771
#   ⚠️ 容器里必须绑 0.0.0.0，否则宿主机转发进来的请求进不来。
def get_version():
    # parents[1] 表示上一级目录（项目根目录）
    path = Path(__file__).resolve().parent / "version.txt"
    return path.read_text(encoding="utf-8").splitlines()[0].strip()

version = get_version()

PORT = int(os.environ.get("APP_PORT") or os.environ.get("PORT") or 8771)
HOST = os.environ.get("APP_HOST") or "127.0.0.1"
APP_VERSION = version
# 进程启动时间（2026-11-16，healthz 返回）：用来判断「代码改了但服务没重启」。
# 实测事故：进程 10:47 启动、server.py 11:39 修改 → 导出仍然是 0 行，
# 而版本号两边都是 1.2.15，看不出差别。比对「启动时间 vs server.py 的 mtime」即可。
APP_STARTED_AT = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
# 接口契约版本（2026-10-23）：/api/me 的 caps 结构一改就要 +1。
# 前端启动时比对，**不一致就提示"后端未重启"** —— 避免"前端新、后端旧"静默降级。
CAPS_VERSION = 3
WEB_DIR = ROOT / "web"
# 这行被导入域的闭包误搬走过一次（`_decode_upload` 引用了它），
# 表现是服务启动就 NameError: RUNTIME。基础设施常量（ROOT/RUNTIME/WEB_DIR/CFG_FILE/
# ATTACH_DIR）不该跟着业务函数走 —— 搬迁脚本要加白名单。
RUNTIME = ROOT / "runtime"
RUNTIME.mkdir(exist_ok=True)
# 动作备注附件落盘根目录：附件/<合同编号>/<原文件名>（2026-10-19 新增，用户口径「存项目附件目录（按合同）」）
ATTACH_DIR = ROOT / "附件"
import attach_store          # noqa: E402  附件存储（COS / 本地，按环境变量自动选择）
import access_log as ACL     # noqa: E402  访问日志 / 吞掉的异常（2026-12-02，见 core/access_log.py）
from diagnostics import _cross_lib_label_report, _header_map_selfcheck, _purge_orphans
from api_base import (NODE_ATTACH_COL, POOL_DIR, _POOL_KEY_RE, _UNIT_SCALES, _alias_hit,
                      _attach_safe_name, _contract_ref_of, _contract_row_for_write,
                      _current_company_id, _db_pool_rows, _default_company_id,
                      _ensure_contract_visible, _ensure_pool_files, _ext_col_keys,
                      _guard_contract_write, _key_aliases, _ledger_denied, _norm_pool,
                      _num_norm, _pool_dir, _pool_label_clear, _pool_of_dir, _pools_for,
                      _ref_int, _strip_num_symbols, _vis_cache, _vis_pair, _visible_cids,
                      _visible_refs)
from api.audit import (_alerts, _audit_company, _audit_days, api_audit, api_audit_events,
                       api_leak_audit, api_patrol)
from api.actions import (_action_contract_name, _api_actions, api_action_delete,
                         api_append_action)
from api.contracts import (_add_years, _alloc_cid, _api_contracts, _cell_show, _cid_seq,
                           _contract_choices, _contract_field, _date_norm, _dec_or_zero,
                           _ensure_ledger_files, _ext_cols_live, _extra_with_computed,
                           _header_map_file, _header_map_in_db, _hkey, _hkey_raw, _interest_of,
                           _invoice_count_display, _is_retention, _ledger_columns,
                           _ledger_columns_all, _load_all, _load_raw_headers, _map_columns,
                           _next_cid, _overdue_status, _picker_row, _pool_cid_rows, _pool_rows,
                           _pool_sort_key, _read_csv_dicts, _retention_amount, _row_sort_key,
                           _scope_of_dir, _set_contract_progress, _std_of_header,
                           api_add_contract, api_add_pool_contract, api_contract_detail,
                           api_contract_detail_read,
                           api_contract_nos, api_contract_search, api_pool_contracts_any,
                           api_set_pool_progress, api_set_progress, api_contract_delete)
from api.users import _ensure_builtin_admin, api_users_save   # 账号管理（第 11 批）
from api.pools import (api_pool_contracts, api_pool_del, api_pool_save)
from api.nodes import (ATTACH_SEP, NODE_SINGLE_KINDS, _MONEY_SUMMARY_COLS,
                       _NODE_AUTO_NUM_KINDS, _load_pool, _money_summary, _next_node_id,
                       _node_auto_number, _node_kind_conflict, _node_kind_dup_error,
                       _node_rows_for, _node_single_kind, _payments_of, _recalc_contract_money,
                       _recompute_node_paid, _record_payment, _rows_of_contract,
                       _sync_contract_money, api_add_nodes_batch, api_add_pool_receivable,
                       api_add_receivable, api_delete_receivable, api_node_payment_add,
                       api_node_payment_del, api_node_payment_edit, api_node_payments,
                       api_update_receivable)
from api.dashboard import (ALERT_GROUP_LIMIT, QUEUE_OVD_COL, SCOPE_ALL, SCOPE_LEDGER,
                           SCOPE_MAIN, _ALERT_KIND_LABEL, _DASH_FILTER_FIRST, _NUM_RE,
                           _POOL_LABEL_CACHE, _QUEUE_AMOUNT_COLS, _QUEUE_DISPLAY_COLS,
                           _QUEUE_INT_COLS, _QUEUE_POOL_MAP, _QUEUE_RATE_COLS, _SOP_TIER_CN,
                           _UNSET, _alert_groups, _alerts_cache, _clip_ledger, _dash_cascade,
                           _dash_filter_meta, _dash_filters, _dash_keep, _dash_project_names,
                           _dash_rows_from_briefs, _dash_sort_meta, _df_fmt, _df_is_num,
                           _df_nname, _df_row_ok, _df_val_label, _ledger_for_scope,
                           _live_alerts, _merge_ledgers, _norm_scope, _pool_label, _pool_queue,
                           _q_amount, _q_int, _q_is_zero, _q_rate, _q_raw, _sop_tier,
                           _sub_visible, alerts_dicts, alerts_live, api_collection_queue,
                           api_collection_rebuild, api_dashboard, api_dashboard_export,
                           api_overview, contract_overdue)
from api.imports import (EDITABLE_COLS, EDIT_COL_CN, EDIT_PRESET_VALUES, RUNTIME,
                         _AMOUNT_MAX_ABS, _DATE_FIELD_CN, _DERIVED_MONEY_COLS,
                         _FILLER_IGNORE_COLS, _IMPORT_ADVISED, _IMPORT_CN, _IMPORT_FIELDS,
                         _IMPORT_FIELD_HINTS, _IMPORT_FIELD_RAW_HINT, _IMPORT_MAP_FILE,
                         _IMPORT_MAP_LOCK, _IMPORT_REQUIRED, _IMPORT_STD_ALL, _MAX_ERRORS,
                         _NULL_TOKENS, _RATE_COLS, _REPEAT_HEADER_MIN, _STRUCT_COLS,
                         _SUMMARY_STRIP_RE, _SUMMARY_TOKENS, _UNIT_HEADER_RE, _all_pool_keys,
                         _cell, _cols_from_override, _decode_upload, _dedup_node_id,
                         _detect_kind, _edit_all_fields_for_contract, _edit_code,
                         _edit_display, _ext_cols_from_header, _find_header, _has_payment,
                         _header_map_source, _header_unit, _imp_alloc_contract_cid,
                         _imp_make_contract_node, _imp_normalize_contract_row,
                         _imp_parse_amount, _import_cn, _import_field_spec, _import_map_all,
                         _import_map_get, _import_map_put, _import_map_put_locked,
                         _import_std_ok, _import_table, _import_table_locked, _is_filler_row,
                         _is_repeated_header, _load_header_map, _make_cid, _normalize_node_ids,
                         _nullblank, _rate_norm, _record_opening_payments, _register_ext_cols,
                         _remember_mapping, _save_header_map, _skip, _summary_reason,
                         _sync_contract_money_bulk, api_import, api_import_fields,
                         api_import_preview)
from api.edit import (SUMMARY_NODE_DESC, _EDIT_READONLY_COLS, _OPENING_COND, _OPENING_PAY_BY,
                      _OPENING_PAY_NOTE, _apply_edit_row, _apply_paid_edit, _edit_extras,
                      _edit_extras_main, _edit_extras_pool, _edit_field_set,
                      _edit_fields_for_contract, _edit_options, _edit_resolve,
                      _edit_resolve_soft, _ext_keys_set, _norm_edit_value, _opening_node_of,
                      _plan_paid_edit, _text_ok, api_edit_field_set, api_edit_row,
                      api_rm_edit_field_set, api_rm_edit_row)
from api.attachments import (ATTACH_MAX_BYTES, _CONTRACT_ATTACH_EXT, _attach_join,
                             _attach_magic_ok, _attach_names, _attach_path, _attach_set_column,
                             _attach_unlink, _contract_company_id, _load_pool_ledger,
                             _node_attach_set, _node_find, api_attachment,
                             api_attachment_delete, api_attachment_upload, api_contract_attach,
                             api_contract_attach_upload, api_node_attachment,
                             api_node_attachment_delete, api_node_attachment_upload)
from api.drafts import (BLANK, CFG_FILE, DEFAULT_CFG, KNOWN_COMPANIES, TEMPLATE_FILES,
                        _CID_INLINE_RE, _CID_PH, _DRAFT_NOTE_RE, _FIELDS_HEADER_RE,
                        _LOCK_TOKEN_RE, _NOTE_HEADER_RE, _NOTE_PH, _PH_ALIASES, _companies_of,
                        _draft_dir_for, _draft_join, _draft_normalize, _draft_path_or_none,
                        _draft_tokenize_cid, _draft_tokens, _fill, _fill_map, _own_companies,
                        _resolve_template, api_draft, api_draft_delete, api_draft_save,
                        api_drafts, api_read_draft, app_of, load_cfg)
from api.chat import (THINK_RE, _CHAT_ENV_RULES, _TOOL_LEAK_RE, _TOOL_LEAK_TIP, _ai_int,
                      _chat_ledger_stats, _detect_contract_ids, _ds_http_error_text,
                      _ds_max_tokens, _ds_post, _ds_read, _normalize_base, _strip_tool_leak,
                      api_chat, api_providers, audit_log, ds_chat, ds_ping, wb_chat, wb_ping,
                      wb_probe_status)
from api.kb import (_company_name_map, _kb_name_cache, _kb_scope_companies, api_kb_rebuild,
                    api_kb_search, api_kb_status)
from api.notices import (_attach_notice_targets, _current_user_id, api_notices,
                         api_notices_read)
from api.settings import (LAST_SUPER_ERR, _active_super_count, _companies_for, _company_counts,
                          _company_name_of, _company_snapshot, _ensure_default_pools,
                          _guard_last_super, _require_hq, _zone_values,
                          api_companies, api_company_requests, api_company_save, api_libraries,
                          api_pools, api_users, api_users_delete)


# ================================================================ 配置


def mask(s: str) -> str:
    return (s[:5] + "…" + s[-4:]) if s and len(s) > 12 else (s or "")


# ================================================================ DeepSeek


# ================================================================ WorkBuddy 自定义连接器（v1.1）


# ================================================================ 业务计算


# ================================================================ 双池统计口径（2026-10-20）


# `_EXT_KEY_CACHE` 已删 —— 取列 key 统一走 `L.ext_col_map(lib_id)`（按库缓存）。


# 「表头名 → 动态列 key」只有**一个**入口：`Contract.col(header)`（库 id 跟着对象走）。
# 原来这里有个 `_ext_key_of_header(header, lib_id=None)`，默认"全库首个命中"——跨库同名列
# 会解析到别的库的 xN（主表池 250 份合同的未收款实测被写进「其他附件」列）。函数已删，
# 实现落在 `ledger.ext_col_map(lib_id)`；确实没有库上下文的导入预演显式传 `0`。


# ---------------- 催收队列（两池口径，2026-10-22 加「选池」栏） ----------------


# ================================================================ 收款明细（2026-11-12）
# 设计文档：文档/节点改版设计_20261112.md
# 一个开票节点可挂**多条**收款记录；node.paid_amount 是这些明细的合计（冗余，供列表/统计读）。
#
# 硬规则：
#   · 禁止用 repo.write_csv 写 node 表 —— 它是整表删光重插，rows 为空时会清空全部节点；
#   · 明细与汇总必须在**同一个 db.tx()** 里改，否则出现"有收款记录但汇总没变"；
#   · 合同级派生值用现成的 _recalc_contract_money() 重算，不另写一套。


# -------------- 「台账修改」改「已回款金额」怎么落地（2026-11-25 用户口径） --------------


# ================================================================ 应收节点（2026-10-21）
# 用户口径（第四十九轮）：
#   ① 「新增应收节点」卡改成「选择池 / 合同编号 / 实际合同额 + 一圈节点按钮」：
#      预付款 · 进度款（可多笔，圆按钮右下角加号增删）· 结算 · 质保金；
#      保存时校验「除质保金外各节点金额之和 == 实际合同额」，不等则整单不创建。
#   ② 润达池 / 晨越池表格末尾加「节点」列：有节点＝蓝色按钮，点开二级菜单，
#      每个节点一栏「确认收款」→ 该节点置已收款，合同「未付款」随之减去该节点金额。
#   ③ **质保金不纳入金额**：不计入合计校验、不计入「未付」、缴纳与否都不动合同金额。
# 这两个常量与判据的定义搬到了 `ledger`（未收金额公共函数要用），
# 这里只做别名，**不要再写第二份字面量** —— 两处字符串一旦不同，质保金就悄悄算进金额。
RETENTION_MARK = L.RETENTION_MARK   # 节点描述里出现「质保」即判定为质保金节点
# 金额列的中文名（用于「已同步更新：已回款、未收款(实际)…」这类提示文案）
_MONEY_COL_CN = {
    "paid_amount": "已回款", "unpaid_by_contract": "未收款(合同)",
    "unpaid_by_invest": "未收款(实际)", "collect_rate": "回款率",
    "collect_rate_actual": "回款率(实际)",
}


# 节点审核**死链路**整体删除（`_notify_reviewers` / `api_node_requests` /
# `api_node_request_review` 与对应两条路由）。2026-11-19 审核流本已下线、前端铃铛早就不调
# 这两个接口，`node_request` 表恒空 —— 留着只会让人以为系统还有审批环节。
# 表结构与 `core/node_requests.py` 保留（历史数据/回滚用），运行时不再 import。


# ============================================================ 导入表头快照（2026-10-16）
# 用户口径（逐字）：「按已有的映射来，项目如果映射的是 16 个表头，手动项目也是十六个，
# 露也是十六个，就是**导入多少表头露多少表头**。」
#
# 「台账修改」卡露哪几栏 = 该次导入实际映射到的表头 —— 但映射结果（`_map_columns` 的产物）
# 此前只在导入那一瞬间存在、没有落盘，所以这里补一份快照：**标准列 → 命中的源表头原文**。
# 按**文件**存一份就够（表头本就是文件级属性）：台账行里没有「该行来自哪份表」的记录，
# 按行存会引入一个不存在的维度。
# 读失败一律返回 {}（沿用本项目「附属文件容错优先、绝不因它把人锁死」的风格）：
# 从没导入过 → 文件不存在 → {} → 露栏退化为全量，宁可多露不可少露。
HEADER_MAP_FILE = L.LEDGER_DIR / "_header_map.json"


# ============================================================ 表头字典入库（2026-11-14，C2）
# 用户口径（逐字）：「如果你推荐要修，并且能说出个所以然来就允许你修」。
# 为什么必须搬走：这份字典是「源表哪一列 = 系统哪个字段、排第几」的唯一依据。
# 它以前只在 `_header_map.json` 里 —— 文件丢了/坏了，系统**不会报错**，只是
# 驾驶舱的「项目现实进度」「项目类型」全空、登记卡栏位全空。合同数据在库里，
# 字典在文件里，两者不同生共死，这就是隐患。
# 现在：唯一真相源 = `header_map` 表（lib_id, idx, raw, std, field）；
# 文件只在 CSV 兼容模式下兜底（`HTCS_DB=csv`），MySQL 模式下一行都不读。


# ============================================================ 表头映射自检（2026-11-23）
# 这次故障在界面上只表现成「列名莫名其妙不对 / 状态全变待审核」，日志里一个字都没有，
# 是用户肉眼发现的。与其下次再靠肉眼，不如启动时自己说一句：健康就沉默，不健康就列出来。


# ============================================================ 动态列自动扩容（2026-10-20）
# 用户口径（逐字）：「导入的数据自动扩容表头/多个展示栏的列+筛选功能/填充表/合同节点表的栏也
# 自动扩容，不填写再提交就是空白」。导入时台账没有的新表头列**不再丢弃** —— 注册为动态列
# （key=`x{全局递增序号}`），成为真实台账列：可写、可筛、可展示、可写回。
# 注册表落 `台账/_ext_cols.json`（见 ledger.load_ext_cols / save_ext_cols）。
# 与 `_header_map.json`（源表头快照，随导入覆盖）不同：注册表是**持久 schema 扩展**，只增不减。


# ============================================ 卡片全量渲染（2026-10-17 用户口径）
# 用户原话：「这两个栏也是导入表的表头映射，现在缺失了很多栏」→「都改成可填的」。
# 「新增合同登记」与「台账修改」两张卡片都按**导入表全量表头**露栏；
# 台账已扩列到源表全量表头（`L.CONTRACT_COLS` 29 列）→ 18 栏**全部可编辑、全部可写回**，
# 不再有「只读展示」栏。值一律取台账 `contracts.csv` 对应标准列（经 `_edit_display`）。


# ============================================================ 用户 / 权限 / 通知
# 经营部在这张表里分配「姓名 / 身份 / 片区」，保存即生效；
# 降级（hq|zone → clerk）时片区授权一并收回，只能看自己录入的数据。
# ⚠️ 登录尚未接入（下一步）：`_current_user_id()` 目前返回空 → 通知按「未登录」口径返回全部。


# ================================================================ 动作备注附件（PDF）


# ---------------- 合同级附件（2026-12-01 用户口径） ----------------


# ============================================================ 应收节点的收款凭证（PDF）


PLACEHOLDERS = ["合同编号", "项目名称", "对方名称", "我方名称", "签订日期", "合同金额",
                "验收合格日", "约定付款期限", "应付款日", "逾期天数", "未付金额",
                "利息口径", "利息累计", "本息合计", "今日", "限期日", "联系人", "电话"]


_LOCK_PHS = (_CID_PH, _NOTE_PH)


# ================================================================ 驾驶舱数据筛选


# `_queue_table()` / `_queue_table_scope()` 删除 —— 驾驶舱筛选框后来改成
# 直接吃 `/api/collection_queue` 的实时投影，这两个函数从 2026-10-28 起就没有调用点
# （全仓 grep 0 命中，`CQ.load_queue` 也随之只剩模块自身在用）。


# ---------------------------------------------------------------- 今日待办（按合同合并）


# ================================================================ 一键导入本地数据（v1.1.1 多格式）

# ---------------------------------------------------------------- 表头原文精确匹配层


# 金额列遇到占位符**原样保留**（用户 2026-11-03：「表格啥样导入啥样」）。
# 下游所有金额读取都走 Decimal(_num_norm(x) or "0") 或 _dec_or_zero，非数字一律当 0，不会崩。
_AMOUNT_KEEP_RAW = {"amount", "amount_all", "amount_cy", "paid_amount", "invoice_unpaid",
                    "unpaid_by_contract", "unpaid_by_invest", "overdue_amount", "interest_amount"}


# ---------------------------------------------------------------- 单位与数值口径（唯一真源）
_UNIT_BY_NAME = {name: mult for name, mult in _UNIT_SCALES}


# ---------------------------------------------------------------- 导入预演 / 字段映射确认（2026-11-20）


# ---------------------------------------------------------------- 字段说明（2026-11-23）


def _dedup_any_cid(cid: str, exist_ids: set[str]) -> str:
    """任意合同编号冲突时顺延（2026-10-20 纯追加口径）：重复编号绝不跳过，重新导入再建一条。

    纯数字 → `_alloc_cid` 顺延；其它源表自带编号（`HT-A001`、`CY-JL-2019-001`）
    → 后缀 `-2` / `-3` … 顺延。都兜不住（极端）才原样返回。"""
    if cid not in exist_ids:
        return cid
    nxt = _alloc_cid(cid, exist_ids)
    if nxt != cid and nxt not in exist_ids:
        return nxt
    for k in range(2, 100000):
        cand = f"{cid}-{k}"
        if cand not in exist_ids:
            return cand
    return cid


# `_ensure_lib_dirs()` 删除。它唯一的职责是「lib 表有记录 → 磁盘补一个空目录」，
# 因为旧读链靠扫描 `台账/库/*` 判断有哪些库。库下线后读链直接按 pool_key 查，磁盘目录
# 与数据完整性彻底脱钩 —— 这个函数连同它要维护的那批空目录一起作废。


        # mirror_state（导出镜像状态）库里没有这张表，且它不属于业务数据 ——
        # CSV 存储下线后不再补空文件；load_mirror_state 对"文件不存在"已返回空列表，
        # 功能自然退化成"没有镜像记录"，不影响主台账（2026-10-30）。


# ================================================================ 晨越池（第二份对等台账）


# ---------------------------------------------------------------- 池显示名（唯一来源）


# ======================================================== 写操作越权校验（2026-10-23）
# 读接口已经按身份筛行，但**写接口必须自己再判一次**：
#   · 看不见的行，不许改、不许加节点、不许记动作、不许传凭证
#   · 判据与读完全一致（走 repo.visible），避免"能看不能改"和"能改看不见"两种割裂
# ⚠️ 校验时读表要 unscope=True：这里是在**判断权限**，不是展示数据，
#    用过滤后的结果判断会得出"不存在"这种误导性结论。


BAD_CHARS = "\\/:*?\"<>|"


# 库概念下线：`_safe_lib()` / `_dir_of_contract()` / `_lib_dir()` 三个函数删除。
# 它们存在的唯一目的是「把库名拼成磁盘目录」，数据搬进 MySQL 后这条路径只做一件事：
# 绕一圈回到池目录。现在调用点一律直接用 `_pool_dir(pool)`，少一次查库、少一个坑
# （旧的 `_dir_of_contract` 在 db 模式下要查一次 `JOIN lib` 才敢返回目录）。


# ---------------------------------------------------------------- 导入：行级拆分（2026-12-02）
# `_import_table_locked` 原来 529 行，一个函数里同时做「编号分配 / 金额解析 / 字段归一化 /
# 节点构造」四件事，改任何一条口径都要在 500 行里找。这里按**关注点**拆成 4 个纯函数，
# 主线只保留「读库 → 逐行 → 写盘」。
#
# 搬运原则（重要）：原语句**逐字搬**，只把闭包变量改成入参、`return` 带出结果；
# 不顺手改口径、不顺手合并分支。所以 `git diff` 里被删掉的每一行，都能在新增行里
# 找到同样的文本（缩进/变量名除外）。要核对等价性就比这两个集合，别靠"看着像"。


# ================================================================ HTTP
# ============================================================ 接口访问范围（2026-11-11）
# 每个接口**必须**声明它最低需要什么身份，`_gate()` 统一校验。
#
# 为什么要有这个：原来权限判断散在 86 处（_visible_cids 28 次、_ledger_denied 18 次…），
# 每加一个接口都要"记得"再写一遍，漏了就静默漏数据。改成在路由表上标一个词以后，
# 漏标 = 接口 403（当场暴露），而不是悄悄把别家数据返回出去。
#
# 原则：**标注＝当前实际行为**，不在这一步收紧任何接口（收紧另开任务），
# 所以影子模式下日志应当接近 0 条 —— 有记录就说明标错了。
SCOPE_PUBLIC = "public"   # 登录前也可访问
SCOPE_LOGIN = "login"     # 登录即可（含领导/片区经理/项目负责人这些只读身份）

# 用户口径（方案 B）：只读身份可以 POST 的接口白名单。
# **这是唯一真相源** —— 通过 /api/me 的 `caps.readonly_allow` 下发给前端，
# 前端不再自己硬编码一份。原来前后端各写一份，11-11 只给后端加了 /api/chat，
# 前端那份没同步 → 领导在浏览器里点 AI 被本地拦掉、报 "read-only"，接口根本没发出去。
# 以后要放开某个接口给只读身份，**只改这里**，前端自动跟随。
RO_READONLY_ALLOW = (
    "/api/notices_read",      # 标记通知已读
    "/api/dashboard_export",  # 导出报表
    "/api/feedback",          # 反馈（只写站内消息，不改业务数据）
    "/api/notice_send",       # 发通知（同上）
    "/api/chat",              # AI 问答（数据范围由 _visible_cids 裁剪，与列表页一致）
    # 2026-12-10 线上故障：片区经理/领导/项目负责人点智能体报 403。
    # 原因就是这份白名单只放行了 /api/chat —— 智能体走的是 /api/agent/chat，
    # 被"只读身份只能 POST 白名单接口"这条规则挡住了。
    # 智能体的数据范围本来就在工具层按身份裁剪（只读身份只拿得到 L0 工具），
    # 放行这个入口不会多给任何数据权限。
    "/api/agent/chat",
    # 2026-12-10 用户口径：项目负责人双击台账行要能看到合同详情。
    # 详情读的是 edit_field_set（POST 但**纯读**：只回栏位与当前值，不写任何东西），
    # 被「只读身份只能 POST 白名单接口」挡住会直接报 read-only（截图里那句）。
    # 行级可见性仍由 _visible_cids 保证：片区账号只能读自己片区的合同。
    "/api/edit_field_set",
    "/api/rm_edit_field_set",
    # 2026-12-11：外部系统（HR 的 agent）走 MCP 接入 —— 只读身份调 /api/agent/mcp
    # 原来直接 403（实测撞到）。MCP 的工具执行同样走 dispatch 的风险闸，
    # 只读身份拿不到任何 L1/L2 工具，放行入口不会多给权限。
    "/api/agent/mcp",
    # 2026-12-15：A2A 入口。B 级权限（片区经理）令牌走这里；工具执行同样受 dispatch 的风险闸，
    # 且 A2A 对写操作还有"白名单自动 + 敏感人工"一层（agent/adapters/a2a.py）。
    "/api/a2a",
)
# 限流覆盖的智能体入口（按账号令牌桶 + 日配额，见 core/agent_rate.py）。
AGENT_RATE_PATHS = {"/api/a2a", "/api/agent/mcp", "/api/agent/chat", "/api/agent/tool"}

SCOPE_WRITE = "write"     # 需要写权限（只读身份不行）
SCOPE_MANAGE = "manage"   # 超级管理员 / 企业管理员
SCOPE_SUPER = "super"     # 仅超级管理员

_SCOPE_RULES = {
    SCOPE_PUBLIC: lambda role: True,
    SCOPE_LOGIN: lambda role: True,
    SCOPE_WRITE: lambda role: role not in U.READ_ONLY_ROLES,
    SCOPE_MANAGE: lambda role: role in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT),
    SCOPE_SUPER: lambda role: role == U.ROLE_SUPER,
}

# 默认只记不拦（影子模式）。确认标注无误后设 HTCS_SCOPE_ENFORCE=1 才真拦。
SCOPE_ENFORCE = str(os.environ.get("HTCS_SCOPE_ENFORCE", "")).strip() == "1"

# 不在路由表里、但需要登录的接口
#   /api/me          —— do_GET 里特判
#   /api/attachment  —— do_GET 里特判（附件下载，内部按 _visible_cids 判权）
_SCOPE_EXTRA = {"/api/me": SCOPE_LOGIN,
                "/api/attachment": SCOPE_LOGIN,
                "/api/node_attachment": SCOPE_LOGIN,
                # 合同级附件下载（走字节流分支，权限在 api_contract_attach 里按合同可见性判）
                "/api/contract_attach": SCOPE_LOGIN}


def _scope_of(path: str, method: str = "GET"):
    """该接口声明的访问范围；None ＝ 未声明。

    ⚠️ **必须区分 GET / POST**：同一个路径在两张表里可以是不同范围。
    例：`/api/contracts` 读是 login（片区经理要看列表），写是 write（只有能改的人能新增）。
    2026-11-11 影子模式第一轮就抓到这个问题 —— 只按路径查会误把读请求判成 write。
    """
    if path in _SCOPE_EXTRA:
        return _SCOPE_EXTRA[path]
    primary, secondary = (ROUTES_POST, ROUTES_GET) if method == "POST" else (ROUTES_GET, ROUTES_POST)
    item = primary.get(path)
    if item is None:
        item = secondary.get(path)
    if item is None:
        return None
    return item[0]


def _reset_request_caches() -> None:
    """清「按身份缓存」的两份派生结果。**唯一出口**（请求开始与智能体每次调用都走它）。

    为什么必须清：`_vis_cache` 的键里带 role+zones+company，理论上不会串；
    但 `_alerts_cache` 的键**只是 scope** —— 两个不同的人用同一 scope 就会互相看到告警（真实越权）。
    智能体是同一线程里连续换身份执行工具，比浏览器多一个串身份的机会，所以调前调后都清。
    """
    try:
        _vis_cache.v = None
        _alerts_cache.v = None
    except Exception:
        pass


def _scope_shadow_log(path: str, role: str, scope: str) -> None:
    """只记「本该拒绝但放行了」的请求，正常请求不写 —— 日志量应当接近 0。"""
    try:
        p = ROOT / "备份" / "scope_shadow.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\t%s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), path, role or "(空)", scope))
    except Exception:
        pass


ROUTES_POST = {
    "/api/patrol": (SCOPE_SUPER, lambda b: api_patrol()),
    # 权限分配 / 通知（2026-10-23）
    "/api/users_save": (SCOPE_MANAGE, lambda b: api_users_save(b)),
    "/api/company_save": (SCOPE_SUPER, lambda b: api_company_save(b)),
    "/api/pool_save": (SCOPE_MANAGE, lambda b: api_pool_save(b)),
    "/api/pool_del": (SCOPE_MANAGE, lambda b: api_pool_del(b)),
    "/api/feedback": (SCOPE_LOGIN, lambda b: api_feedback(b)),
    "/api/notice_send": (SCOPE_LOGIN, lambda b: api_notice_send(b)),
    "/api/company_del_request": (SCOPE_SUPER, lambda b: api_company_del_request(b)),
    "/api/company_del_review": (SCOPE_SUPER, lambda b: api_company_del_review(b)),
    "/api/users_delete": (SCOPE_MANAGE, lambda b: api_users_delete(b)),
    "/api/notices_read": (SCOPE_LOGIN, lambda b: api_notices_read(b)),
    "/api/dashboard_export": (SCOPE_LOGIN, lambda b: api_dashboard_export(b, b)),
    "/api/contracts": (SCOPE_WRITE, lambda b: api_add_contract(b)),
    "/api/receivables": (SCOPE_WRITE, lambda b: api_add_receivable(b)),
    "/api/node_update": (SCOPE_WRITE, lambda b: api_update_receivable(b)),
    "/api/node_delete": (SCOPE_WRITE, lambda b: api_delete_receivable(b)),
    # 删除合同（2026-12-09）：连同节点与收款明细；有收款默认拒绝，需 force
    "/api/contract_delete": (SCOPE_WRITE, lambda b: api_contract_delete(b)),
    # 应收节点（2026-10-21）：一次登记多个节点 / 节点「确认收款」+ 合同联动
    "/api/nodes_batch": (SCOPE_WRITE, lambda b: api_add_nodes_batch(b)),
    "/api/actions": (SCOPE_WRITE, lambda b: api_append_action(b)),
    "/api/attachment_upload": (SCOPE_WRITE, lambda b: api_attachment_upload(b)),
    # 合同级附件（2026-12-01）：台账修改里「其他附件…」那一栏的上传入口（PDF/Word/Excel）
    "/api/contract_attach_upload": (SCOPE_WRITE, lambda b: api_contract_attach_upload(b)),
    "/api/attachment_delete": (SCOPE_WRITE, lambda b: api_attachment_delete(b)),
    # 应收节点收款凭证（2026-10-22）：每个已收款节点下面挂 PDF
    "/api/node_attachment_upload": (SCOPE_WRITE, lambda b: api_node_attachment_upload(b)),
    "/api/node_attachment_delete": (SCOPE_WRITE, lambda b: api_node_attachment_delete(b)),
    # 收款明细（2026-11-12）：一个开票节点可挂多条收款，node.paid_amount 由它们汇总
    "/api/node_payment_add": (SCOPE_WRITE, lambda b: api_node_payment_add(b)),
    "/api/node_payment_edit": (SCOPE_WRITE, lambda b: api_node_payment_edit(b)),
    "/api/node_payment_del": (SCOPE_WRITE, lambda b: api_node_payment_del(b)),
    "/api/action_delete": (SCOPE_WRITE, lambda b: api_action_delete(b)),
    "/api/draft": (SCOPE_WRITE, lambda b: api_draft(b)),
    "/api/draft_save": (SCOPE_WRITE, lambda b: api_draft_save(b)),
    "/api/draft_delete": (SCOPE_WRITE, lambda b: api_draft_delete(b)),
    "/api/chat": (SCOPE_LOGIN, lambda b: api_chat(b)),
    # 智能体唯一执行入口（2026-12-07）：身份 / 作用域 / 参数 / 风险 / 审计都在
    # agent/dispatch.py 里按固定顺序判，这里只做协议转换，不夹带任何权限判断。
    "/api/agent/tool": (SCOPE_LOGIN, lambda b: api_agent_tool(b)),
    # 编排器入口（2026-12-07 B2）：plan→execute→观测→replan。
    # 每步工具调用仍走 dispatch，权限/审计与 /api/agent/tool 完全同源。
    "/api/agent/chat": (SCOPE_LOGIN, lambda b: api_agent_chat(b)),
    # MCP over HTTP（stateless）：收一段 JSON-RPC 回一段，与 stdio 同一 handle()。
    "/api/agent/mcp": (SCOPE_LOGIN, lambda b: api_agent_mcp(b)),
    # A2A 门面（2026-12-15）：HR 助手平台的 agent 委托"整件事"（message/send、tasks/get、cancel）
    "/api/a2a": (SCOPE_LOGIN, lambda b: api_a2a(b)),
    # 页面确认按钮（2026-12-09）：凭票据执行，参数取自服务端存的，不回传、不经模型。
    "/api/agent/confirm": (SCOPE_LOGIN, lambda b: api_agent_confirm(b)),
    "/api/settings": (SCOPE_SUPER, lambda b: {"ok": True, "config": _masked(save_cfg(b))}),
    "/api/app": (SCOPE_WRITE, lambda b: {"ok": True, "app": save_app(b, repo.current_session().user_id)}),
    "/api/app_company_del": (SCOPE_WRITE, lambda b: {"ok": True, "app": del_company(
        str(b.get("name") or ""), repo.current_session().user_id)}),
    "/api/settings/test": (SCOPE_SUPER, lambda b: ds_ping()),
    "/api/settings/workbuddy_test": (SCOPE_SUPER, lambda b: wb_ping()),
    "/api/kb_rebuild": (SCOPE_SUPER, lambda b: api_kb_rebuild()),
    "/api/import": (SCOPE_WRITE, lambda b: api_import(b)),
    # 导入前预演（只读，不写库）。确认页靠它出「列名 → 字段」对照表。
    "/api/import_preview": (SCOPE_WRITE, lambda b: api_import_preview(b)),
    "/api/collection_rebuild": (SCOPE_SUPER, lambda b: api_collection_rebuild(b)),
    # 重名池（独立台账）：与主档接口并行、互不影响（2026-10-16 用户口径）
    "/api/rm_contracts": (SCOPE_WRITE, lambda b: api_add_pool_contract(b)),
    "/api/rm_receivables": (SCOPE_WRITE, lambda b: api_add_pool_receivable(b)),
    # 修改项目状态（2026-10-16）：只改 progress 一列
    "/api/contract_progress": (SCOPE_WRITE, lambda b: api_set_progress(b)),
    "/api/rm_contract_progress": (SCOPE_WRITE, lambda b: api_set_pool_progress(b)),
    # 台账修改模块（2026-10-16）：栏目按导入表头映射 → 只写回改动过的栏
    "/api/edit_field_set": (SCOPE_WRITE, lambda b: api_edit_field_set(b)),
    "/api/edit_row": (SCOPE_WRITE, lambda b: api_edit_row(b)),
    # 重名池编辑（2026-10-16 开放）：与主档同口径，只是数据源/键空间是池（候选只读池内自身）
    "/api/rm_edit_field_set": (SCOPE_WRITE, lambda b: api_rm_edit_field_set(b)),
    "/api/rm_edit_row": (SCOPE_WRITE, lambda b: api_rm_edit_row(b)),
}
ROUTES_GET = {
    # 容器存活探针（2026-10-22 上云）：**不读台账、不访问磁盘**，只回版本与运行信息，
    # 供 docker HEALTHCHECK / 负载均衡健康检查用；避免探针本身触发台账 IO。
    # healthz 带上**进程启动时间**。用户报「我导出的和你导出的不一样」，
    # 根因是改了 server.py 但 python 进程没重启（实测：进程 10:47 启动、代码 11:39 修改，
    # 跑的仍是改到一半的版本）。版本号看不出这个（同一个 1.2.15），启动时间能。
    # A2A 能力发现（2026-12-15）：公开可读（里面没有任何业务数据，只是"我能做什么"）。
    "/.well-known/agent-card.json": (
        SCOPE_PUBLIC,
        lambda q: api_a2a_card(("https://" + q["_host"]) if q.get("_host") else "")),
    "/healthz": (SCOPE_PUBLIC, lambda q: {"ok": True, "app": "合同催收管理系统",
                                          "version": APP_VERSION,
                                          "started_at": APP_STARTED_AT}),
    # 权限分配 / 站内通知（2026-10-23）
    "/api/users": (SCOPE_MANAGE, lambda q: api_users()),
    "/api/companies": (SCOPE_LOGIN, lambda q: api_companies()),
    "/api/company_requests": (SCOPE_LOGIN, lambda q: api_company_requests(q)),
    "/api/pools": (SCOPE_LOGIN, lambda q: api_pools()),
    "/api/pool_contracts": (SCOPE_LOGIN, lambda q: api_pool_contracts_any(q)),
    # 2026-12-10：单合同只读详情（台账双击 / agent 调用），权限复用池接口的可见性裁剪
    "/api/contract_detail": (SCOPE_LOGIN, lambda q: api_contract_detail_read(q)),
    "/api/contract_search": (SCOPE_LOGIN, lambda q: api_contract_search(q)),
    "/api/notices": (SCOPE_LOGIN, lambda q: api_notices(q)),
    "/api/libraries": (SCOPE_LOGIN, lambda q: api_libraries(q)),
    "/api/overview": (SCOPE_LOGIN, lambda q: api_overview(q)),
    # 告警唯一出口（实时现算，按身份裁剪），与 overview / AI / 驾驶舱同一函数。
    # 这个路由是 SCOPE_LOGIN（只验登录不真拦），**权限靠 alerts_live 内部的 _visible_cids 裁剪**。
    "/api/alerts": (SCOPE_LOGIN, lambda q: {"alerts": alerts_dicts(q.get("scope"))}),
    "/api/dashboard_export": (SCOPE_LOGIN, lambda q: api_dashboard_export(q)),
    "/api/contracts": (SCOPE_LOGIN, lambda q: _api_contracts(q)),
    # 内部键 → 源表原编号（界面显示用，2026-11-12）
    "/api/contract_nos": (SCOPE_LOGIN, lambda q: api_contract_nos()),
    "/api/dashboard": (SCOPE_LOGIN, lambda q: api_dashboard(q)),
    "/api/providers": (SCOPE_LOGIN, lambda q: api_providers()),
    "/api/audit": (SCOPE_SUPER, lambda q: api_audit()),
    "/api/leak_audit": (SCOPE_SUPER, lambda q: api_leak_audit()),
    "/api/audit_events": (SCOPE_MANAGE, lambda q: api_audit_events(q)),
    "/api/kb_search": (SCOPE_LOGIN, lambda q: api_kb_search(q.get("q", ""),
                                                            int(q.get("top", 4) or 4))),
    "/api/kb_status": (SCOPE_LOGIN, lambda q: api_kb_status()),
    # 智能体工具清单（按当前身份裁剪：只读身份看不到写工具）
    # 智能体生成的文件（导出 xlsx/csv/md/html）下载入口
    "/api/agent/file": (SCOPE_LOGIN, lambda q: api_agent_file(q)),
    "/api/agent/tools": (SCOPE_LOGIN, lambda q: api_agent_tools()),
    # 通道状态（走原生工具调用还是 JSON 信封、为什么降级）。排查"只会聊天不查数据"用。
    "/api/agent/status": (SCOPE_LOGIN, lambda q: api_agent_status()),
    "/api/settings": (SCOPE_SUPER, lambda q: {"config": _masked(load_cfg())}),
    "/api/app": (SCOPE_LOGIN, lambda q: {"ok": True, "app": app_of(repo.current_session().user_id)}),
    "/api/actions": (SCOPE_LOGIN, lambda q: _api_actions(q)),
    "/api/drafts": (SCOPE_LOGIN, lambda q: {"drafts": api_drafts(q.get("contract"))}),
    "/api/draft": (SCOPE_LOGIN, lambda q: api_read_draft(q.get("path", ""))),
    "/api/contract": (SCOPE_LOGIN, lambda q: api_contract_detail(q.get("id", ""))),
    "/api/collection_queue": (SCOPE_LOGIN, lambda q: api_collection_queue(q)),
    # 导入表全量表头（新增登记卡全量渲染用，2026-10-17）
    "/api/import_fields": (SCOPE_LOGIN, lambda q: api_import_fields(q)),
    # 收款明细（读）
    "/api/node_payments": (SCOPE_LOGIN, lambda q: api_node_payments(q)),
    # 重名池只读列表（GET）
    "/api/rm_contracts": (SCOPE_LOGIN, lambda q: api_pool_contracts(q)),
}


def _masked(cfg: dict) -> dict:
    out = json.loads(json.dumps(cfg))
    out["deepseek"]["api_key"] = mask(cfg["deepseek"]["api_key"])
    out["deepseek"]["_set"] = bool(cfg["deepseek"]["api_key"])
    out["workbuddy"]["api_key"] = mask(cfg.get("workbuddy", {}).get("api_key", ""))
    out["workbuddy"]["_set"] = bool(cfg.get("workbuddy", {}).get("api_key"))
    out["ima"]["api_key"] = mask(cfg["ima"]["api_key"])
    # 我方信息是**按账号**存的名单，设置页用不到，一律不往外带（别让一个超管在
    # 「系统与设置」里看见所有人填的公司/联系人/电话 —— 那是最没必要的外泄面）。
    out.get("app", {}).pop("companies", None)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _visible_for_guard(self):
        """本次请求的可见合同集合（每请求只算一次）。"""
        if not hasattr(self, "_vis_guard"):
            try:
                self._vis_guard = _visible_cids()
            except Exception:
                self._vis_guard = None
        return self._vis_guard

    def _refs_for_guard(self):
        """本次请求的可见合同**主键**集合（金额/手机号指纹比对用，与 _vis_guard 同源同缓存）。"""
        if not hasattr(self, "_refs_guard"):
            try:
                self._refs_guard = _visible_refs()
            except Exception:
                self._refs_guard = None
        return self._refs_guard

    def _leak_check(self, raw: bytes, ctype: str):
        """统一泄露检测（2026-11-10 用户口径：所有数据从一个出口出去，只查这一个口）。

        出网的**每一份响应**都过这里：把响应体里的合同编号抠出来，
        只要出现「库里存在、但当前身份看不见」的编号就拦下并记日志。
        不依赖任何接口记得写过滤 —— 接口漏了，这里也拦得住。
        返回 None=放行；返回 bytes=替换后的响应体（已拦截）。
        """
        try:
            if not str(getattr(self, "path", "")).startswith("/api/"):
                return None
            me = self._login_info or {}
            if not me:
                return None
            role = str(me.get("role") or "")
            if role == U.ROLE_SUPER:
                return None
            vis = self._visible_for_guard()
            if vis is None:                    # 全可见身份（企管/经营部/领导）：无需比对
                return None
            import leak_guard as LG
            text = LG.text_of(raw, ctype)
            if not text:
                return None
            # 错误响应（ok:false）只回显请求参数，不含数据行 —— 否则「合同不存在：XXX」
            # 会被当成泄露，把正常的未找到提示变成 500（实测）。
            try:
                _j = json.loads(text)
                if isinstance(_j, dict) and _j.get("ok") is False and len(text) < 2000:
                    return None
            except Exception:
                pass
            hit = LG.leaked_ids(text, vis)
            # 请求 URL 里本来就带着的编号不算法泄露（用户自己传的，回显给他没问题）
            _echo = LG.candidates(str(getattr(self, "path", "")))
            if hit:
                hit = [x for x in hit if x not in _echo]
            # 按行判（用户口径：金额/手机号也要拦住）：
            # 响应里只要出现「看不见的那条合同」的标识（编号或主键）就拦，
            # 行出不去则行上的金额、手机号也出不去。判据走 JSON 结构，不做数字指纹，
            # 所以聚合行（KPI 合计）不会被误判。
            _rows: list[str] = []
            try:
                _rows = LG.leaked_rows(text, vis, self._refs_for_guard())
            except Exception:
                _rows = []
            if _rows:
                # 同样是「请求参数回显」不算泄露（主键不比，请求里带的是业务 id，不是合同主键）
                _rows = [x for x in _rows
                         if not (x.startswith("编号 ") and x[3:] in _echo)]
                hit = sorted(set(hit) | set(_rows))
            LG.tick()
            # 任务二：金额 / 手机号指纹扫描。**只记账不拦人**（mode=warn）——
            # 金额是纯数字，规则再严也可能误报，先跑日志观察，再决定要不要升 block。
            try:
                _hv = LG.leaked_values(text, self._refs_for_guard())
                if _hv:
                    LG.record(path=str(getattr(self, "path", "")), role=role,
                              user=str(me.get("name") or me.get("owner_key") or ""),
                              ids=_hv, mode="warn", kind="value")
            except Exception:
                pass
            if not hit:
                return None
            mode = os.environ.get("HTCS_LEAK_GUARD", "block").strip().lower()
            LG.record(path=str(getattr(self, "path", "")), role=role,
                      user=str(me.get("name") or me.get("owner_key") or ""),
                      ids=hit, mode=("warn" if mode == "warn" else "block"),
                      kind=("row" if _rows else "id"))
            if mode == "warn":
                return None
            return json.dumps({"ok": False,
                               "error": "数据越权已拦截：本次响应含其他片区/企业的数据，已记录。"},
                              ensure_ascii=False).encode("utf-8")
        except Exception:
            return None                        # 检测本身出错 → 不阻断业务

    def _write_body(self, raw: bytes):
        """写响应正文（2026-11-23）。
        浏览器刷新/关页/切页时会提前断开连接，`wfile.write` 随即抛
        ConnectionAbortedError / ConnectionResetError（WinError 10053/10054）。
        这是客户端行为，不是服务端故障，不该在 stderr 刷一屏堆栈——
        早先压测时一次关页就刷几十条，真正的异常反而被淹没。此处静默忽略。
        """
        try:
            self.end_headers()
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass                                  # 客户端已断开，正常现象

    def _send_stream(self, chunks, ctype: str | None = None):
        """流式响应：一行一条 JSON（NDJSON），边产生边写并立即 flush。

    为什么不用 Content-Length：长度未知。用 `Connection: close` 让客户端读到 EOF 为止，
    并加 `X-Accel-Buffering: no`，否则 nginx 会把整段缓冲起来 —— 用户还是看不到进度。
    每一块都过 `_leak_check`：这条通道绕过了 `_send`，不能顺手绕过泄露检查。
    客户端断开（关页面/切页）按正常现象静默处理，与 `_write_body` 同口径。
        """
        _t0 = getattr(self, "_t_req", None) or time.perf_counter()
        _ctype = ctype or "application/x-ndjson; charset=utf-8"
        try:
            self.send_response(200)
            self.send_header("Content-Type", _ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            for ch in chunks:
                if isinstance(ch, (bytes, bytearray)):
                    raw = bytes(ch)
                else:
                    raw = json.dumps(ch, ensure_ascii=False).encode("utf-8")
                if not raw.endswith(b"\n"):
                    raw += b"\n"
                _blocked = self._leak_check(raw, _ctype)
                if _blocked is not None:
                    # 拦下就换成一条错误行并终止，不再继续往外写
                    self.wfile.write(_blocked.rstrip(b"\n") + b"\n")
                    self.wfile.flush()
                    break
                self.wfile.write(raw)
                self.wfile.flush()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            ACL.access(self, 200, _t0)

    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None):
        # 统一出口记访问日志 —— 与 leak_guard 同一个位置，接口不必各自埋点。
        # 记的是**入参 code**；`_leak_check` 把 200 拦成 500 的情况也如实落盘。
        _t0 = getattr(self, "_t_req", None) or time.perf_counter()
        try:
            return self._send_impl(code, body, ctype, headers)
        finally:
            ACL.access(self, code, _t0)

    def _send_impl(self, code: int, body, ctype: str = "application/json; charset=utf-8",
                   headers: dict | None = None):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        # GET 响应带 ETag，内容没变就回 304（不传正文）。
        # 前端刷新页面时能省掉重新下载几百 KB 的合同 JSON；数据一变哈希就变，自动失效。
        _etag = None
        try:
            if code == 200 and getattr(self, "command", "") == "GET":
                _etag = '"' + hashlib.md5(raw).hexdigest() + '"'
                if self.headers.get("If-None-Match") == _etag:
                    self.send_response(304)
                    self.send_header("ETag", _etag)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
        except Exception:
            _etag = None
        _blocked = self._leak_check(raw, ctype)
        if _blocked is not None:
            code = 500
            raw = _blocked
            ctype = "application/json; charset=utf-8"
            headers = {**(headers or {}), "X-Leak-Blocked": "1"}
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if _etag:
            self.send_header("ETag", _etag)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self._write_body(raw)

    # ------------------------------------------------ 登录闸门（2026-10-23）
    # 不需要登录就能访问的：登录页本身、登录/初始化接口、健康检查、静态资源。
    # 其余一律拦：API 返回 401（前端跳登录页），页面 302 到 /login。
    PUBLIC_PATHS = {"/login", "/login.html", "/api/login", "/api/setup",
                    "/api/setup_state", "/api/logout", "/healthz",
                    # 2026-12-11 企业微信登录：这两个必然发生在**登录之前**，必须公开；
                    # 真正的门在回调里的 state 校验（一次性、10 分钟过期）。
                    "/api/wx_login", "/api/wx_callback"}
    PUBLIC_PREFIX = ("/styles.css", "/app.js", "/lib/", "/vendor/", "/favicon",
                     # A2A 能力发现（2026-12-15）：Agent Card 必须免登录可读 ——
                     # 别的 agent 是"先发现、拿到鉴权方式、再带令牌调"；里面没有任何业务数据。
                     "/.well-known/",
                     # 智能体独立页（2026-12-09）：静态页可以公开，但页面自己会先问 /api/me，
                     # 没登录直接跳 /login；所有数据接口仍然要会话。
                     "/agent")
    # 「系统与设置」相关接口：**只有超级管理员**能调（2026-10-23 用户口径）
    SUPER_ONLY_PREFIX = ("/api/settings", "/api/kb_rebuild", "/api/users")
    # 企业管理员可以进「账号管理」这几个接口（只能管本企业，后端另有约束）
    ENT_ADMIN_PATHS = ("/api/users", "/api/users_save", "/api/users_delete")

    def _auth_boot(self) -> dict | None:
        """解析身份 → 写入请求上下文（repo 靠它判断"你是谁"）。

        两个入口，**同一份会话结构**（都由 `auth._session_of` 构造）：
          ① Cookie `htcs_sid` —— 人在浏览器里；
          ② `X-HTCS-Agent-Token` —— 智能体（2026-12-07）。
        两者只在这里分叉一次，往下 `_gate` / `_visible_cids` / 所有 api.* 完全不知道
        对方是谁来的 —— 这是「智能体改 = 界面改」能成立的前提。
        ⚠️ 先试 Cookie 再试令牌：浏览器用户在设置页拿着自己的令牌做自测时，
           应该以"当前登录的人"为准，而不是被令牌里的身份顶掉。
        """
        self._t_req = time.perf_counter()      # 请求计时起点（_send 里算耗时，2026-12-02）
        _reset_request_caches()                # 每个请求重算可见集合（防串身份/防陈旧）
        tok = auth.parse_cookie(self.headers.get("Cookie", "")).get(auth.COOKIE_NAME, "")
        info = auth.refresh_role(tok) if tok else None
        if not info:
            _at = str(self.headers.get("X-HTCS-Agent-Token") or "").strip()
            if _at:
                info = auth.resolve_agent(_at)
        auth.set_request_user(info)
        return info

    def _gate(self, path: str, method: str = "GET"):
        """未登录时返回要发出的响应，已登录返回 None。"""
        # 🚨 2026-10-23 安全修复：目录穿越。
        # 原来静态资源白名单用 `path.startswith("/styles.css")` 判前缀，于是
        #   `GET /styles.css/../../runtime/config.json`
        # 先命中白名单放行，再被 `WEB_DIR / path` 拼成 `web/styles.css/../../runtime/config.json`
        # —— 由操作系统的路径解析落到项目根的 `runtime/config.json`，**未登录即可读到明文
        # API Key**（实测 200 / 599 字节）。`/app.js/../../runtime/vector_index.json` 同理。
        # 任何含 `..`（含 URL 编码 `%2e`）的路径一律直接拒绝，不做任何放行判断。
        if ".." in path or "%2e" in path.lower():
            return self._send(400, {"ok": False, "error": "非法路径"})
        if getattr(self, "_login_info", None):
            role = (self._login_info or {}).get("role", "")
            # ① 接口访问范围（2026-11-11）：未声明 / 不满足 → 影子模式只记，开闸则 403。
            #    这是**第一道门**，与下面 ② 的原超管闸、各接口内部的行级过滤并存（双保险）。
            if path not in self.PUBLIC_PATHS:
                _scope = _scope_of(path, method)
                _deny = None
                if _scope is None:
                    if path.startswith("/api/"):
                        _deny = ("接口未声明访问范围", "<未声明>")
                elif not (_SCOPE_RULES.get(_scope) or (lambda r: False))(role):
                    _deny = ("当前身份无权访问该接口", _scope)
                if _deny:
                    if SCOPE_ENFORCE:
                        return self._send(403, {"ok": False, "error": _deny[0]})
                    _scope_shadow_log(path, role, _deny[1])
            # ② 原来那条「系统与设置」超管闸（保留作双保险）
            if path.startswith(self.SUPER_ONLY_PREFIX):
                _ok = (role in U.SYSTEM_ROLES) or (
                    role == U.ROLE_ADMIN_ENT and path in self.ENT_ADMIN_PATHS)
                if not _ok:
                    return self._send(403, {"ok": False, "error": "只有超级管理员可以进入系统与设置"})
            # ③ 路由表声明「仅超管」或「管理角色」的接口，一律当场拦（2026-11-24 补，
            #    14:15 补 SCOPE_MANAGE）。SCOPE_ENFORCE 是**影子开关**，用来核"标注是否写对"；
            #    但这两类声明不是待核项 —— 声明了就代表只有那些身份能进，不拦等于声明是假的。
            #    实测线上 leader / zone / clerk 都能读到 /api/audit 的 12 行 token 统计；
            #    /api/audit_events 也拿到 HTTP 200（函数内二次校验才返回 ok:false + 0 条）。
            #    判据只取路由表（_scope_of）+ 唯一的角色规则表（_SCOPE_RULES），
            #    不另立白名单、不用路径前缀：铁律 3，一个事实只准有一个源。
            #    SCOPE_MANAGE 覆盖 /api/users、/api/users_save、/api/users_delete、
            #    /api/pool_save、/api/pool_del、/api/audit_events —— 全是超管/企管的管理动作，
            #    经营部和只读身份一律 403（与界面按钮的显隐规则一致）。
            #    其余接口函数内本就有 role 自检，这里提前拦只把 {"ok":false} 换成 403，
            #    前端两条路都已处理。
            if path not in self.PUBLIC_PATHS:
                _hard = _scope_of(path, method)
                if _hard in (SCOPE_SUPER, SCOPE_MANAGE) and not (_SCOPE_RULES.get(_hard) or (lambda r: False))(role):
                    return self._send(403, {"ok": False, "error": "当前身份无权访问该接口"})
            return None
        if path in self.PUBLIC_PATHS or path.startswith(self.PUBLIC_PREFIX):
            return None
        if path.startswith("/api/"):
            return self._send(401, {"ok": False, "error": "未登录或登录已过期", "login": True})
        return self._send(302, b"", "text/plain", {"Location": "/login"})

    def finish(self):
        """每个请求结束都清掉请求上下文（线程会被复用，不清会串身份）。"""
        try:
            auth.clear_request_user()
        except Exception:
            pass
        try:
            super().finish()
        except Exception:
            pass

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        self._login_info = self._auth_boot()
        g = self._gate(u.path, "GET")
        if g is not None:
            return g
        if u.path in ("/login", "/login.html"):
            page = WEB_DIR / "login.html"
            return self._send(200, page.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/setup_state":
            return self._send(200, {"ok": True, "needs_setup": auth.needs_setup()})
        # ---- 企业微信登录（2026-12-11）：两次 302，必须自己写 Set-Cookie ----
        #   GET /api/wx_login     → 302 到企业微信授权页（企微内静默授权 / 普通浏览器扫码）
        #   GET /api/wx_callback  → code 换 userid → 对本地账号（没有就建，角色先给超管）→ 302 回首页
        if u.path in ("/api/wx_login", "/api/wx_callback"):
            import wx_login as WX
            _wsec = str(self.headers.get("X-Forwarded-Proto", "")).strip().lower() == "https"
            if not WX.enabled():
                return self._send(302, b"", "text/plain", {"Location": "/login?wx=off"})
            if u.path == "/api/wx_login":
                _host = (self.headers.get("Host") or "").strip() or "htcs.szjzsz.com.cn"
                _cb = "https://" + _host + "/api/wx_callback"
                _ua = str(self.headers.get("User-Agent", "") or "").lower()
                _inwx = "wxwork" in _ua                      # 企微客户端内 → 静默授权
                return self._send(302, b"", "text/plain",
                                  {"Location": WX.build_url(_cb, WX.new_state(), _inwx)})
            _q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if not WX.check_state(_q.get("state") or ""):
                return self._send(302, b"", "text/plain", {"Location": "/login?wx=state"})
            try:
                _who = WX.code_to_user(str(_q.get("code") or ""))
                _usr = WX.ensure_user(_who["userid"], _who.get("name") or "")
                _lg = auth.login_user(_usr)
                if not _lg.ok:
                    return self._send(302, b"", "text/plain", {"Location": "/login?wx=deny"})
                return self._send(302, b"", "text/plain",
                                  {"Location": "/",
                                   "Set-Cookie": auth.cookie_header(_lg.token, secure=_wsec)})
            except Exception as _e:
                print(f"[warn] 企业微信登录失败: {_e}")
                return self._send(302, b"", "text/plain", {"Location": "/login?wx=fail"})

        if u.path == "/api/me":
            info = self._login_info or {}
            role = info.get("role", "")
            return self._send(200, {
                "ok": True, "user": info,
                "role_cn": U.ROLE_CN.get(role, ""),
                # 能力一律放在 caps 里，并带**接口契约版本**。
                # 前端只看 caps 的**显式 false** 才隐藏东西；字段缺失＝后端是旧进程，界面保持完整。
                "api_version": APP_VERSION,
                "caps_version": CAPS_VERSION,
                "caps": {"system": role in U.SYSTEM_ROLES or role == U.ROLE_ADMIN_ENT,
                         # 润达池对**所有登录身份**开放，靠行级片区过滤挡数据；
                         # 字段保留（前端据此隐藏整块），但值恒真。
                         "ledger": True,
                         # 「一键导入 Excel」仍然只给经营部/企业管理员/领导/超管
                         "import": role in U.SEE_ALL_ROLES,
                         # 领导＝只读（能看、能导出、不能改）。
                         # write 为显式 false，前端据此隐藏编辑入口；export 保持 true。
                         "write": role not in U.READ_ONLY_ROLES,
                         "export": True,
                         # 方案 B：只读身份可调用的 POST 接口白名单，**由后端下发**。
                         # 前端不再自己硬编码一份（那两份曾经漂移，导致领导点 AI 被拦）。
                         # 以后放开新接口给只读身份，只改 RO_READONLY_ALLOW 即可。
                         "readonly_allow": list(RO_READONLY_ALLOW),
                         # 把前端剩下三处「自己看角色」的判断也收上来
                         # （用户口径：权限真相源只在后端，前端只能是副本）。
                         #   super_only  → 超管专属卡（云端模型/ima/WorkBuddy）、巡检、队列重建
                         #   drafts      → 「文书工作台」整个视图
                         #   notice_super→ 发通知时能否勾「超级管理员」这个接收方
                         "super_only": role == U.ROLE_SUPER,
                         "drafts": role not in U.NO_DRAFTS_ROLES,
                         "notice_super": role in U.NOTICE_SUPER_ROLES},
                # 兼容旧前端：保留扁平字段
                # 企业管理员也要进「系统与设置」—— 他只能看到「权限分配」
                # 那张卡（管本企业账号），云端模型/ima/WorkBuddy 由前端按 super-only 移除，
                # 后端 /api/settings 仍然只给超管（见 SUPER_ONLY_PREFIX 那段闸门）。
                "can_system": role in U.SYSTEM_ROLES or role == U.ROLE_ADMIN_ENT,
                "can_ledger": True})
        if u.path in ("/", "/index.html"):
            return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        # 智能体独立页（2026-12-09）：自己的 html/css/js，不掺台账那套样式。
        if u.path in ("/agent", "/agent/"):
            return self._send(200, (WEB_DIR / "agent.html").read_bytes(),
                              "text/html; charset=utf-8")
        if u.path in ("/agent.css", "/agent.js"):
            _af = WEB_DIR / u.path.lstrip("/")
            if _af.is_file():
                _ct = ("text/css; charset=utf-8" if u.path.endswith(".css")
                       else "application/javascript; charset=utf-8")
                return self._send(200, _af.read_bytes(), _ct)
        # 🚨 2026-10-23 安全修复：静态资源必须**解析后仍落在 web/ 内**。
        # 原来只判 `u.path.startswith("/styles.css")` 就发文件，而 `WEB_DIR / path` 拼接后
        # 会由操作系统解析 `..`（`web/styles.css/../../runtime/config.json` → `runtime/config.json`），
        # 未登录即可读走密钥与台账。`_gate` 已拦 `..`，这里再加一道 resolve 围栏（双保险，
        # 也挡住将来其它形式的越界写法）。
        _web_root = WEB_DIR.resolve()
        _f = (WEB_DIR / u.path.lstrip("/")).resolve()
        try:
            _f.relative_to(_web_root)
            _inside = _f.is_file()
        except ValueError:
            _inside = False
        if not _inside:
            _f = None
        if _f is not None and u.path.startswith("/styles.css"):
            return self._send(200, _f.read_bytes(), "text/css; charset=utf-8")
        if _f is not None and u.path.startswith("/app.js"):
            return self._send(200, _f.read_bytes(), "application/javascript; charset=utf-8")
        # 2026-12-14：前端分层后工具层放在 /lib/ 下（base / overdue / format）
        if _f is not None and u.path.startswith("/lib/"):
            return self._send(200, _f.read_bytes(), "application/javascript; charset=utf-8")
        if _f is not None and u.path.startswith("/vendor/"):
            ctype = "application/javascript; charset=utf-8" if _f.suffix == ".js" \
                else "application/octet-stream"
            return self._send(200, _f.read_bytes(), ctype)
        # 动作备注附件下载/预览：返回字节流（不套 JSON）
        if u.path == "/api/attachment":
            try:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                r = api_attachment(q)
                if not r.get("ok"):
                    return self._send(404, {"ok": False, "error": r.get("error", "附件不存在")})
                if r.get("redirect"):
                    self.send_response(302)
                    self.send_header("Location", r["redirect"])
                    self.end_headers()
                    return
                # 用户口径：凭证要在浏览器里**直接打开预览**，不是下载。
                # `Content-Disposition: inline` 就是"当页面内容显示"的声明；
                # 不设这个头时浏览器按默认行为下载（用户实测点附件变成下载）。
                # 导出报表仍走 attachment（那是文件，应当下载），这里只改凭证预览。
                from urllib.parse import quote as _q
                return self._send(200, Path(r["path"]).read_bytes(), r["ctype"],
                                  headers={"Content-Disposition":
                                           f"inline; filename*=UTF-8''{_q(r.get('name', 'attachment.pdf'))}"})
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        # 应收节点收款凭证下载/预览（2026-10-22）：同样返字节流
        if u.path == "/api/node_attachment":
            try:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                r = api_node_attachment(q)
                if not r.get("ok"):
                    return self._send(404, {"ok": False, "error": r.get("error", "凭证不存在")})
                # COS 模式下走 body（服务端代转），本地模式走 path
                from urllib.parse import quote as _q2
                _data = r.get("body") if r.get("body") is not None else Path(r["path"]).read_bytes()
                return self._send(200, _data, r["ctype"],
                                  headers={"Content-Disposition":
                                           f"inline; filename*=UTF-8''{_q2(r.get('name', 'attachment.pdf'))}"})
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        # 合同级附件预览/下载（2026-12-01）：字节流直出，字节来自 attach_store（COS / 本地）
        if u.path == "/api/contract_attach":
            try:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                r = api_contract_attach(q)
                if not r.get("ok"):
                    return self._send(404, {"ok": False, "error": r.get("error", "附件不存在")})
                from urllib.parse import quote as _q3
                return self._send(200, r["bytes"], r["ctype"],
                                  headers={"Content-Disposition":
                                           f"inline; filename*=UTF-8''{_q3(r.get('name', 'file'))}"})
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        if u.path in ROUTES_GET:
            try:
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                q["_host"] = self.headers.get("Host", "")   # agent card 要拼绝对 url
                _r = ROUTES_GET[u.path][1](q)
                # 文件下载（2026-10-30 导出报表）：payload 是 {"__file": bytes, "filename": ...}
                if isinstance(_r, dict) and "__file" in _r:
                    from urllib.parse import quote as _q
                    self.send_response(200)
                    self.send_header("Content-Type", _r.get("ctype", "application/octet-stream"))
                    self.send_header("Content-Length", str(len(_r["__file"])))
                    self.send_header("Content-Disposition",
                                     f"attachment; filename*=UTF-8''{_q(_r.get('filename', 'export.bin'))}")
                    self.send_header("Cache-Control", "no-store")
                    self._write_body(_r["__file"])
                    return
                return self._send(200, _r)
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        from urllib.parse import urlparse
        u = urlparse(self.path)
        self._login_info = self._auth_boot()
        g = self._gate(u.path, "POST")
        if g is not None:
            return g

        # ---- 登录 / 初始化 / 注销（要写 Set-Cookie，所以不走通用路由）----
        if u.path in ("/api/login", "/api/setup", "/api/logout"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception as e:
                return self._send(400, {"ok": False, "error": f"bad json: {e}"})
            # 会话 Cookie 是否打 Secure 标记，按「本次请求是不是 HTTPS」自动决定。
            # 本机 HTTP 访问时不能打（浏览器会拒绝保存 → 登录不上）；
            # 上云后前面挂 nginx/反代做 TLS，只要反代传了 `X-Forwarded-Proto: https`，
            # 这里就自动带上 Secure，浏览器从此只会在加密连接里回传会话 Cookie。
            _secure = str(self.headers.get("X-Forwarded-Proto", "")).strip().lower() == "https"
            if u.path == "/api/login":
                r = auth.login(body.get("account", ""), body.get("password", ""))
                if not r.ok:
                    return self._send(401, {"ok": False, "error": r.error})
                return self._send(200, {"ok": True, "user": r.user},
                                  headers={"Set-Cookie": auth.cookie_header(r.token, secure=_secure)})
            if u.path == "/api/setup":
                r = auth.create_first_admin(body.get("account", ""), body.get("password", ""),
                                            body.get("name", ""))
                if not r.get("ok"):
                    return self._send(400, r)
                lg = auth.login(body.get("account", ""), body.get("password", ""))
                hdr = {"Set-Cookie": auth.cookie_header(lg.token, secure=_secure)} if lg.ok else {}
                return self._send(200, {"ok": True, "user": r.get("user")}, headers=hdr)
            # logout
            tok = auth.parse_cookie(self.headers.get("Cookie", "")).get(auth.COOKIE_NAME, "")
            auth.logout(tok)
            return self._send(200, {"ok": True}, headers={"Set-Cookie": auth.clear_cookie_header()})


        # 只读身份（领导）—— 除「标记通知已读 / 导出报表」外，写接口一律拒绝。
        # 放在分发之前：界面上藏了按钮，直接调接口也一样拦得住。
        _ro_role = (self._login_info or {}).get("role", "")
        # 白名单见模块级 RO_READONLY_ALLOW —— 唯一真相源，同时通过 /api/me 下发给前端。
        # /api/patrol 已从白名单移除（巡检会写备份与告警文件，只给超管）。
        if _ro_role in U.READ_ONLY_ROLES and u.path in ROUTES_POST                 and u.path not in RO_READONLY_ALLOW:
            _cn = U.ROLE_CN.get(_ro_role, _ro_role)
            return self._send(403, {"ok": False,
                                    "error": f"当前身份「{_cn}」为只读：只能查看和导出，不能修改、创建或删除"})

        # 智能体入口限流（2026-12-15）：MCP / A2A / chat / tool 是外部系统在调，
        # 对方循环重试或模型转圈会把模型与库拖垮 —— 这里按账号做令牌桶 + 日配额。
        # 只限这几个入口：普通界面接口不受影响。
        if u.path in AGENT_RATE_PATHS:
            import agent_rate as _AR
            _uid = str((self._login_info or {}).get("user_id") or "") \
                or str(self.client_address[0] if self.client_address else "ip")
            _okr, _info = _AR.check(_uid)
            if not _okr:
                return self._send(429, {"ok": False,
                                        "error": ("请求太频繁，已限流"
                                                  + ("（今日额度用完）" if _info.get("scope") == "daily" else "")),
                                        "retry_after": _info.get("retry_after")},
                                  headers={"Retry-After": str(_info.get("retry_after") or 5)})

        if u.path not in ROUTES_POST:
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception as e:
            return self._send(400, {"error": f"bad json: {e}"})
        try:
            _r = ROUTES_POST[u.path][1](body)
            # 操作日志：在分发器统一记，新增接口自动覆盖，不靠各接口埋点。
            # 记日志失败绝不影响业务（audit_log.add 内部已吞异常）。
            try:
                _me = self._login_info or {}
                _co = _audit_company(_me, u.path, body, _r)
                AL.add(path=u.path, user=_me, body=body, result=_r,
                       company_id=_co, company_name=_company_name_of(_co),
                       ip=(self.client_address[0] if self.client_address else ""))
            except Exception as _ae:
                # 不阻塞业务，但留痕 —— 见 core/audit_log.py 同名说明。
                ACL.exc("do_POST.audit", _ae)
            # 文件下载（2026-10-30 导出报表走 POST，要带图片就不适合放 query）
            if isinstance(_r, dict) and "__file" in _r:
                from urllib.parse import quote as _q
                self.send_response(200)
                self.send_header("Content-Type", _r.get("ctype", "application/octet-stream"))
                self.send_header("Content-Length", str(len(_r["__file"])))
                self.send_header("Content-Disposition",
                                 f"attachment; filename*=UTF-8''{_q(_r.get('filename', 'export.bin'))}")
                self.send_header("Cache-Control", "no-store")
                self._write_body(_r["__file"])
                return
            # 流式响应（2026-12-09 智能体界面）：一行一条 JSON，边算边推。
            # 智能体一次问答 3–8 步、十几秒，阻塞式只有白屏。
            if isinstance(_r, dict) and "__stream__" in _r:
                return self._send_stream(_r["__stream__"], _r.get("ctype"))
            # 202 Accepted、无正文（MCP spec：通知类请求**不许**回 JSON-RPC 响应）。
            # 之前给通知回了个 {"id": null, "result": {}}，严格客户端会当成"未知响应"报错。
            if isinstance(_r, dict) and _r.get("__accepted__"):
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            return self._send(200, _r)
        except Exception as e:
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})


class AppServer(ThreadingHTTPServer):
    """HTTP 服务本体（2026-11-23）。

    只做一件事：把「客户端提前断开」从错误日志里摘出去。

    背景：ThreadingHTTPServer 在请求线程里出异常时会调 `handle_error()` 打印完整堆栈。
    而浏览器刷新、关页、切页、下载中途取消，都会让服务端在读下一段请求（keep-alive 的
    `rfile.readline`）或写响应体时撞上 ConnectionResetError(10054) /
    ConnectionAbortedError(10053) / BrokenPipeError。这不是故障，是客户端行为。

    不摘掉的后果（实测）：压测时一次关页就刷几十屏堆栈，真正的异常被淹没；
    运维看日志会误判"服务一直在报错"。

    ⚠️ 只吞这三个异常类型，其它异常一律照常打印——不能变成"什么都看不见"。
    """

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    # Windows 控制台是 GBK，启动日志里一旦出现 ⚠ 这类字符，
    # print 会抛 UnicodeEncodeError，把整个启动打断（实测：目录核对提示 → 服务起不来）。
    # 这里只把编码错误换成占位符，不改输出编码，不影响中文正常显示。
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass
    shown = "127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST
    print(f"合同催收管理系统 {APP_VERSION}  →  http://{shown}:{PORT}  （监听 {HOST}:{PORT}）")
    print(f"数据目录: {ROOT}")
    _ensure_ledger_files()                    # 全新安装 / 数据清空后：先补空台账再开服
    # 走库模式先验连接，连不上就带原因退出（不静默回落 CSV）
    try:
        import db as _db
        _db.require()
        print("  数据层：MySQL（已连接）")
    except RuntimeError as e:
        print("\n❌ " + str(e) + "\n")
        raise SystemExit(1)

    _ensure_ledger_files()
    # 2026-12-03：审计日志从 `备份/` 迁到 `runtime/`（详情见 api/audit.py 的注释）。
    # 老部署升级时把旧文件搬过来一次，否则设置页的「历史调用统计」会归零。
    try:
        _old_audit = ROOT / "备份" / "router_audit.jsonl"
        _new_audit = ROOT / "runtime" / "router_audit.jsonl"
        if _old_audit.exists() and not _new_audit.exists():
            import shutil as _sh
            _new_audit.parent.mkdir(parents=True, exist_ok=True)
            _sh.copy2(_old_audit, _new_audit)
            print("  审计日志已迁到 runtime/（旧的留在 备份/ 不再读取）")
    except Exception as _e:
        print(f"  ⚠ 审计日志迁移跳过：{type(_e).__name__}: {_e}")
    _ensure_builtin_admin()
    _purge_orphans()
    # 表头映射自检。健康就沉默；有问题只提醒不拦启动
    # （2026-11-14 口径：附属产物坏了不能让整个系统起不来）。
    try:
        for _p in _header_map_selfcheck():
            print("  ⚠ 表头映射自检：" + _p)
    except Exception as _e:
        print(f"  ⚠ 表头映射自检未执行：{type(_e).__name__}: {_e}")
    # 跨库同名列自检。动态列 key 按库编号，同一表头名在不同库可能落在
    # 不同 xN —— 这不是故障（取列已按库作用域），但**新增库/新增列时的影响面**要看得见。
    try:
        _xl = _cross_lib_label_report()
        if _xl:
            print("  ℹ " + _xl)
    except Exception as _e:
        print(f"  ⚠ 跨库列名自检未执行：{type(_e).__name__}: {_e}")
    # 多池：每个企业至少要有 池1/池2（幂等，老部署升级后自动补）
    try:
        import repo_db as _rdb
        for _co in _rdb.db.rows("SELECT id FROM company"):
            _ensure_default_pools(str(_co.get("id") or ""))
    except Exception:
        pass
    # ── 智能体工具自检（2026-12-07）────────────────────────────────────────
    # 工具是路由表的**翻译**，不是副本。接口改名 / scope 从 login 调成 write /
    # 路径拼错一个字母，界面照常用，智能体却会安静地调错口子。
    # 所以这里对着真实路由表逐条核：核不过就**拒绝启动**（fail closed），
    # 而不是打个警告让它带着错误的口子跑起来。
    try:
        _agent_registry.load()
        # 老库升级：agent_token 表可能是后加的（2026-12-08 云上真实事故：
        # 发版只换镜像不动表 → `issue` 报 Table doesn't exist）。这里幂等补一次。
        try:
            import agent_tokens as _at
            _tok_ok, _tok_why = _at.ensure_table()
            print("  ✓ 智能体令牌表就绪" if _tok_ok else f"  ⚠ 智能体令牌表不可用：{_tok_why}")
        except Exception as _e:
            print(f"  ⚠ 智能体令牌表检查跳过：{type(_e).__name__}: {_e}")
        _agent_errs = _agent_registry.validate(
            ROUTES_POST, ROUTES_GET,
            readonly_allow=RO_READONLY_ALLOW,
            login_scope=SCOPE_LOGIN,
            write_scopes=(SCOPE_WRITE, SCOPE_MANAGE, SCOPE_SUPER))
        if _agent_errs:
            for _e in _agent_errs:
                print("  ✗ " + _e)
            print("智能体工具与接口声明不一致，已停止启动（改工具或改路由表后再启）")
            return 3
        _agent_dispatch.install(scope_rules=_SCOPE_RULES, reset_caches=_reset_request_caches)
        print(f"  ✓ 智能体工具 {len(_agent_registry.names())} 个，与路由表一致")
    except Exception as _e:
        print(f"  ⚠ 智能体自检未执行：{type(_e).__name__}: {_e}")
    srv = AppServer((HOST, PORT), Handler)
    srv.daemon_threads = True

    # 优雅停止（2026-10-22 上云）：`docker stop` 发的是 SIGTERM，默认会让进程直接退出，
    # 正在写的 CSV 可能被打断。这里接住信号，先 stop() 让 serve_forever 正常返回。
    def _graceful(signum, _frame):
        print(f"\n收到信号 {signum}，正在停止…", flush=True)
        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in ("SIGTERM", "SIGINT"):
        if hasattr(signal, sig):
            try:
                signal.signal(getattr(signal, sig), _graceful)
            except Exception:
                pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        except Exception:
            pass
    print("已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
