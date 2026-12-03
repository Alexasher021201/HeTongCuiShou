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
import notices as N
import company_requests as CQ                                 # noqa: E402  删企业申请（2026-11-10）
import audit_log as AL                                       # noqa: E402  操作日志（2026-11-10）
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)  # noqa: E402

# 监听地址 / 端口（2026-10-22 上云改造）：
#   · 本机双击「启动合同管理系统.bat」→ 默认 127.0.0.1:8771（保持原行为，不对外暴露）
#   · 容器内由 docker-compose 注入 APP_HOST=0.0.0.0 / APP_PORT=8771
#   ⚠️ 容器里必须绑 0.0.0.0，否则宿主机转发进来的请求进不来。
PORT = int(os.environ.get("APP_PORT") or os.environ.get("PORT") or 8771)
HOST = os.environ.get("APP_HOST") or "127.0.0.1"
APP_VERSION = "1.2.208"
# 进程启动时间（2026-11-16，healthz 返回）：用来判断「代码改了但服务没重启」。
# 实测事故：进程 10:47 启动、server.py 11:39 修改 → 导出仍然是 0 行，
# 而版本号两边都是 1.2.15，看不出差别。比对「启动时间 vs server.py 的 mtime」即可。
APP_STARTED_AT = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
# 接口契约版本（2026-10-23）：/api/me 的 caps 结构一改就要 +1。
# 前端启动时比对，**不一致就提示"后端未重启"** —— 避免"前端新、后端旧"静默降级。
CAPS_VERSION = 3
WEB_DIR = ROOT / "web"
# 2026-12-03：这行被导入域的闭包误搬走过一次（`_decode_upload` 引用了它），
# 表现是服务启动就 NameError: RUNTIME。基础设施常量（ROOT/RUNTIME/WEB_DIR/CFG_FILE/
# ATTACH_DIR）不该跟着业务函数走 —— 搬迁脚本要加白名单。
RUNTIME = ROOT / "runtime"
RUNTIME.mkdir(exist_ok=True)
# 动作备注附件落盘根目录：附件/<合同编号>/<原文件名>（2026-10-19 新增，用户口径「存项目附件目录（按合同）」）
ATTACH_DIR = ROOT / "附件"
import attach_store          # noqa: E402  附件存储（COS / 本地，按环境变量自动选择）
import access_log as ACL     # noqa: E402  访问日志 / 吞掉的异常（2026-12-02，见 core/access_log.py）
from api_base import (POOL_DIR, NODE_ATTACH_COL, _POOL_KEY_RE, _UNIT_SCALES, _vis_cache,
                      _alias_hit, _attach_safe_name, _contract_ref_of, _contract_row_for_write,
                      _current_company_id, _db_pool_rows, _default_company_id,
                      _ensure_contract_visible, _ensure_pool_files, _ext_col_keys,
                      _guard_contract_write, _key_aliases, _ledger_denied, _norm_pool,
                      _num_norm, _pool_dir, _pool_of_dir, _pools_for, _ref_int,
                      _strip_num_symbols, _vis_pair, _visible_cids, _visible_refs)
from api.audit import (_alerts, api_audit, api_leak_audit, api_patrol)
from api.contracts import (_AMOUNT_NEW_COLS, _COL_PREFERENCE, _DATE_FIELDS, _HDR_NO_PREFIX,
                           _HEADER_ALIASES, _INT_NEW_COLS, _RAW_HEADER_ALIASES,
                           _STD_OF_HDR_CACHE, _add_years, _alloc_cid, _api_contracts,
                           _cell_show, _cid_seq, _contract_choices, _contract_field,
                           _date_norm, _dec_or_zero, _ensure_ledger_files, _ext_cols_live,
                           _extra_with_computed, _header_map_file, _header_map_in_db, _hkey,
                           _hkey_raw, _interest_of, _invoice_count_display, _is_retention,
                           _ledger_columns, _ledger_columns_all, _load_all, _load_raw_headers,
                           _map_columns, _next_cid, _overdue_status, _picker_row,
                           _pool_cid_rows, _pool_rows, _pool_sort_key, _read_csv_dicts,
                           _retention_amount, _row_sort_key, _scope_of_dir, _std_of_header,
                           api_add_contract, api_contract_detail, api_contract_nos,
                           api_contract_search, api_pool_contracts_any, contract_brief)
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
                           _q_amount, _q_int, _q_is_zero, _q_rate, _q_raw, _safe_name,
                           _sop_tier, _sub_visible, alerts_dicts, alerts_live,
                           api_collection_queue, api_collection_rebuild, api_dashboard,
                           api_dashboard_export, api_overview, contract_overdue)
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
                          _ensure_default_pools, _guard_last_super, _require_hq, _zone_values,
                          api_companies, api_company_requests, api_company_save, api_libraries,
                          api_pools, api_users, api_users_delete)


# ================================================================ 配置


def save_cfg(user: dict) -> dict:
    """通用设置保存。空串会被跳过（刻意如此：保护密钥，避免前端空提交把 API Key 抹掉）。
    我方信息不走这里 —— 见 save_app()。"""
    cur = load_cfg()
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            for kk, vv in v.items():
                if vv not in (None, ""):
                    cur[k][kk] = vv
        else:
            cur[k] = v
    L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return cur


def save_app(patch: dict, uid: str) -> dict:
    """保存我方信息（文书工作台那一行），只动 `uid` 这个账号自己的名单。

    语义 = 「把这一组（公司全称 / 联系人 / 电话）存进我的下拉栏，并设为当前」：
      · 同名（去首尾空白后完全相同）→ 覆盖联系人电话，提到最前；
      · 没见过 → 新增一条放最前；
      · 公司全称留空 → 不写（没名字的条目在下拉栏里是一行空白，删都点不准）。

    不复用 save_cfg 的原因：save_cfg 跳过空串（「联系人清不掉」），而这里联系人/电话
    必须能显式写空 —— 换一家公司、对方对接人不同，就是要把旧的清掉。
    """
    name = str(patch.get("company_name") or "").strip()
    contact = str(patch.get("contact") or "").strip()
    phone = str(patch.get("phone") or "").strip()
    cur = load_cfg()
    box = cur.setdefault("app", {}).setdefault("companies", {})
    lst = _companies_of(cur, uid)
    if name:
        lst = [x for x in lst if str(x.get("name") or "").strip() != name]
        lst.insert(0, {"name": name, "contact": contact, "phone": phone,
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M")})
        box[uid or ""] = lst
        L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return app_of(uid)


def del_company(name: str, uid: str) -> dict:
    """从该账号的下拉栏里删掉一条（右边那个叉）。只删记录，不动已生成的草稿。

    允许删到空 —— 那是用户的明确选择，别自作聪明把预置名单又塞回来。
    为了区分「删空了」和「从没用过」，这里写 `[]` 而不是 del 键。
    """
    nm = str(name or "").strip()
    cur = load_cfg()
    box = cur.setdefault("app", {}).setdefault("companies", {})
    lst = [x for x in _companies_of(cur, uid) if str(x.get("name") or "").strip() != nm]
    box[uid or ""] = lst
    L.write_text_atomic(CFG_FILE, json.dumps(cur, ensure_ascii=False, indent=2))
    return app_of(uid)


def mask(s: str) -> str:
    return (s[:5] + "…" + s[-4:]) if s and len(s) > 12 else (s or "")


# ================================================================ DeepSeek


# ================================================================ WorkBuddy 自定义连接器（v1.1）


# ================================================================ 业务计算


# ================================================================ 双池统计口径（2026-10-20）


# 2026-11-24：`_EXT_KEY_CACHE` 已删 —— 取列 key 统一走 `L.ext_col_map(lib_id)`（按库缓存）。


# 2026-11-24：「表头名 → 动态列 key」只有**一个**入口：`Contract.col(header)`（库 id 跟着对象走）。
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
# 2026-11-25：这两个常量与判据的定义搬到了 `ledger`（未收金额公共函数要用），
# 这里只做别名，**不要再写第二份字面量** —— 两处字符串一旦不同，质保金就悄悄算进金额。
RETENTION_MARK = L.RETENTION_MARK   # 节点描述里出现「质保」即判定为质保金节点
# 金额列的中文名（用于「已同步更新：已回款、未收款(实际)…」这类提示文案）
_MONEY_COL_CN = {
    "paid_amount": "已回款", "unpaid_by_contract": "未收款(合同)",
    "unpaid_by_invest": "未收款(实际)", "collect_rate": "回款率",
    "collect_rate_actual": "回款率(实际)",
}


def _reviewers(company_id: str = "") -> list[dict]:
    """当前能审核的人：**本企业**的经营部/领导/企业管理员 + 所有超管。

    2026-11-10：原来不收企业参数，A 企业的节点改动会通知到 B 企业的经营部
    （通知正文里带合同名，等于跨企业泄露）。现在按申请归属企业过滤，
    超管跨企业所以始终全收；申请没带企业（历史数据）→ 只发超管，宁可少发不串企。
    """
    cid = str(company_id or "")
    out = []
    for u in U.load_users():
        if u.get("status") == U.ST_DISABLED:
            continue
        role = u.get("role")
        if role == U.ROLE_SUPER:
            out.append(u)
        elif role in U.SEE_ALL_ROLES and cid and str(u.get("company_id") or "") == cid:
            out.append(u)
    return out


# 2026-11-30：节点审核**死链路**整体删除（`_notify_reviewers` / `api_node_requests` /
# `api_node_request_review` 与对应两条路由）。2026-11-19 审核流本已下线、前端铃铛早就不调
# 这两个接口，`node_request` 表恒空 —— 留着只会让人以为系统还有审批环节。
# 表结构与 `core/node_requests.py` 保留（历史数据/回滚用），运行时不再 import。


def _set_contract_progress(data: dict, ledger_dir: Path) -> dict:
    """按合同编号只改 `progress` 一列（「修改项目状态」模块，2026-10-16 用户要求）。

    ⚠️ 只动 progress，其余列一律原样保留 —— 与「新增合同登记」是两个独立入口。
    ⚠️ 整段持锁 + 原子落盘：巡检子进程 / 导入可能同时写 contracts.csv。
    留空即把该合同进度清空（用户口径：不猜、留空）。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    # 🚨 2026-11-10：这里原来**没有写权限校验** —— 片区账号能直接改别的片区合同的进度
    # （实测：只授龙岗的账号成功改了光明那份）。池放开之后这行是必须的。
    deny = _guard_contract_write(cid, Path(ledger_dir), "修改")
    if deny:
        return deny
    progress = str(data.get("progress", "") or "").strip()
    path = Path(ledger_dir) / "contracts.csv"
    # 2026-11-10：删掉「文件不存在就报错」的判断 —— 库模式下台账目录没有 CSV，
    # 这个判断让「改项目进度」在转库之后 100% 不可用（实测报"台账合同表不存在"）。
    # repo.read_table 自己会按表名读库，文件在不在都不影响。
    with L.ledger_write_lock(Path(ledger_dir)):
        rows = repo.read_table(path)
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在: {cid}"}
        for r in rows:
            if str(r.get("contract_id", "")) == hit:
                r["progress"] = progress       # 只改这一列
                break
        repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path), rows)
    return {"ok": True, "contract_id": hit, "progress": progress}


def api_set_progress(data: dict) -> dict:
    """主档「修改项目状态」入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 2026-11-10：原来硬编码 `L.LEDGER_DIR`（池根）。数据进库后池根永远读不到行
    # （CSV 时代池根就是空表），所以「改进度」在库模式下一直报「合同不存在」。
    # 按合同实际所在的库定位，与改字段/加节点同一套。
    _cid = str(data.get("contract_id", "") or "").strip()
    _d = _pool_dir(_norm_pool(data.get("pool")))
    return _set_contract_progress(data, _d)


def api_set_pool_progress(data: dict) -> dict:
    """重名池「修改项目状态」入口（独立存档，不进主档统计）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    progress = str(data.get("progress", "") or "").strip()
    path = POOL_DIR / "contracts.csv"
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在（重名池）: {cid}"}
        for r in rows:
            if str(r.get("contract_id", "")) == hit:
                r["progress"] = progress
                break
        repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path), rows)
    return {"ok": True, "contract_id": hit, "progress": progress}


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
# 2026-10-23：经营部在这张表里分配「姓名 / 身份 / 片区」，保存即生效；
# 降级（hq|zone → clerk）时片区授权一并收回，只能看自己录入的数据。
# ⚠️ 登录尚未接入（下一步）：`_current_user_id()` 目前返回空 → 通知按「未登录」口径返回全部。


def _company_delete_guard(cid: str) -> tuple[str, str]:
    """能不能删这个企业 → (企业名, 拒绝原因)。原因空串 = 可以删。

    三闸：存在 / 至少留一个企业 / 名下无合同无账号无库。**绝不级联删数据**。
    """
    import repo_db
    row = repo_db.db.rows("SELECT id, name FROM company WHERE id=%s", (cid,))
    if not row:
        return "", "企业不存在（可能已被删除）"
    name = str(row[0].get("name") or cid)
    if len(repo_db.db.rows("SELECT id FROM company")) <= 1:
        return name, "系统至少要保留一个企业，不能删最后一个"
    c = (_company_counts().get(cid) or {"contracts": 0, "users": 0, "pools": 0})
    parts = []
    if c["contracts"]:
        parts.append(f"{c['contracts']} 条合同")
    if c["users"]:
        parts.append(f"{c['users']} 个账号")
    if c["pools"]:
        parts.append(f"{c['pools']} 个池")
    if parts:
        return name, (f"「{name}」下还有 {'、'.join(parts)}，不能删除。"
                      f"请先迁走/清空这些数据，或改为「停用」。")
    return name, ""


def _company_snapshot(cid: str) -> str:
    """发起申请那一刻的数据量快照，写进留痕（"0 合同 / 0 账号 / 0 库"）。"""
    c = (_company_counts().get(cid) or {"contracts": 0, "users": 0, "pools": 0})
    return f"{c['contracts']} 合同 / {c['users']} 账号 / {c['pools']} 个池"


def _company_delete_now(cid: str) -> dict:
    """真正执行删除（只被审批通过那条路调用）。"""
    import repo_db
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 池配置跟着企业走：企业删了要一并清掉，否则 pool 表留孤儿行
                cur.execute("DELETE FROM pool WHERE company_id=%s", (cid,))
                # 2026-11-27：lib 表下线后，表头字典/扩展列的级联清理由这里接管。
                # 删企业有「必须空企业」闸门（无合同），所以这三张表只会有字典类残留。
                cur.execute("DELETE FROM header_map WHERE company_id=%s", (cid,))
                cur.execute("DELETE FROM ext_col WHERE company_id=%s", (cid,))
                cur.execute("DELETE FROM company WHERE id=%s", (cid,))
    except Exception as e:
        return {"ok": False, "error": f"删除企业失败：{e}"}
    return {"ok": True, "deleted": cid}


def _supers() -> list[dict]:
    """当前所有启用中的超管（按角色实时查，新建账号自动包含）。"""
    return [u for u in U.load_users()
            if u.get("role") == U.ROLE_SUPER and u.get("status") != U.ST_DISABLED]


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


def api_pool_save(data: dict) -> dict:
    """POST /api/pool_save —— 改名 / 新建池（超管 + 企业管理员，只动本企业）。

    铁律：**key 是数据分区键，永不改**；改名只改 pool.name，不影响任何数据落在哪。
    新建池 = 新 key（p3、p4…）+ 新目录 `台账/池N/`，之后的导入/节点/登记都能选到它。
    """
    me = auth.get_request_user() or {}
    if me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理池"}
    cid = str(me.get("company_id") or "") or _default_company_id()
    key = str(data.get("key", "") or "").strip()
    name = str(data.get("name", "") or "").strip()
    if not name:
        return {"ok": False, "error": "池名称不能为空"}
    if len(name) > 20:
        return {"ok": False, "error": "池名称最多 20 个字"}
    import repo_db
    try:
        if key:
            k = _norm_pool(key)
            # 2026-11-27：`_norm_pool` 会把任何认不出的值归一到 `ledger`。改名场景下
            # 传错 key 就会把**别的池**改名（实测把「金泽池」改成「验收导入池」）。
            # 改名必须严格按原值命中，与 api_pool_del 的口径保持一致。
            if k != key:
                return {"ok": False, "error": "池标识不合法（它不存在，也不允许被归一到别的池）"}
            rows = repo_db.db.rows(
                "SELECT pool_key FROM pool WHERE company_id=%s AND pool_key=%s", (cid, k))
            if not rows:
                return {"ok": False, "error": "池不存在"}
            with repo_db.db.tx() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE pool SET name=%s WHERE company_id=%s AND pool_key=%s",
                                (name, cid, k))
            _pool_label_clear()      # 改名后文案必须立刻用新名字
            return {"ok": True, "key": k, "pools": _pools_for(cid)}
        # 新建：序号接着现有 pN 往后
        rows = repo_db.db.rows(
            "SELECT pool_key FROM pool WHERE company_id=%s AND pool_key LIKE 'p%%'", (cid,))
        nums = [int(str(r["pool_key"])[1:]) for r in rows
                if str(r["pool_key"])[1:].isdigit()]
        nxt = max(nums + [2]) + 1
        k = "p" + str(nxt)
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO pool (pool_key, company_id, name, sort_no, status, created_at) "
                    "VALUES (%s, %s, %s, %s, 'active', %s)",
                    (k, cid, name, nxt, CQ._now()))
    except Exception as e:
        msg = str(e)
        if "uk_pool_name" in msg or "Duplicate entry" in msg:
            return {"ok": False, "error": f"本企业已有叫「{name}」的池，换个名字"}
        return {"ok": False, "error": f"保存池失败：{msg}"}
    # 2026-11-27：新池不再建 `lib` 记录、也不建磁盘目录。
    # 原来这两步是「让登记/节点/编辑找得到容器」的必要动作；库下线后容器就是 pool 表那一行，
    # 数据直接写 `contract.pool_key = k`，磁盘目录与读写无关。
    _pool_label_clear()          # 新池也要让 _pool_label 能查到
    return {"ok": True, "key": k, "name": name, "pools": _pools_for(cid)}


def api_pool_del(data: dict) -> dict:
    """POST /api/pool_del —— 删除一个池（超管 + 企业管理员，只动本企业）。

    四道闸，任一不过都拒绝：
      ① 权限：只有 super / ent_admin
      ② 池必须存在（且属于本企业）
      ③ **池内不能有合同** —— 有数据就先去迁走，绝不级联删业务数据
      ④ 本企业至少保留一个池（否则界面没有可选的池，导入/登记全断）

    物理目录**不删**：只清 pool 记录。理由同「删企业不级联」—— 宁可留一个空目录，
    也不要冒删错文件夹的风险。2026-11-27 起库已下线，池记录就是唯一容器。
    """
    me = auth.get_request_user() or {}
    role = me.get("role")
    if role not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理池"}
    import repo_db
    # —— 企业归属（2026-11-11 加固，防删到别家）——
    # 企业管理员：**强制**本企业，入参里的 company_id 一律无视。
    # 超级管理员：可用 company_id 显式指定（必须存在），缺省才取默认企业。
    # 池 key（ledger/main/p3…）是**企业内局部编号**，两家企业可能都有 p3，
    # 所以 key 必须和企业一起定位，绝不能只按 key 删。
    if role == U.ROLE_SUPER:
        cid = str(data.get("company_id") or "").strip()
        if cid:
            if not repo_db.db.rows("SELECT id FROM company WHERE id=%s", (cid,)):
                return {"ok": False, "error": "企业不存在"}
        else:
            cid = _default_company_id()
    else:
        cid = str(me.get("company_id") or "").strip()
        if not cid:
            return {"ok": False, "error": "当前账号没有企业归属，无法管理池"}

    key = str(data.get("key", "") or "").strip()
    if not key:
        return {"ok": False, "error": "缺少池标识"}
    # ⚠️ 这里**不做 `_norm_pool` 兜底**：那个函数把任何无法识别的值（含 `../../x`）
    # 归一到 `ledger`，在删除场景下等于「乱传一个 key 就删池1」。删除必须严格按原值查。
    rows = repo_db.db.rows(
        "SELECT pool_key, name FROM pool WHERE company_id=%s AND pool_key=%s", (cid, key))
    if not rows:
        return {"ok": False, "error": "池不存在"}
    k = str(rows[0].get("pool_key") or key)
    pool_name = str(rows[0].get("name") or k)

    # ③ 有合同就拒（直接数 pool_key，不看文件在不在）
    try:
        cnt = repo_db.db.rows(
            "SELECT COUNT(*) AS n FROM contract "
            "WHERE pool_key=%s AND company_id=%s", (k, cid))
        n_contract = int((cnt[0] or {}).get("n") or 0)
    except Exception as e:
        return {"ok": False, "error": f"统计池内合同失败：{e}"}
    if n_contract > 0:
        return {"ok": False,
                "error": f"「{pool_name}」里还有 {n_contract} 份合同，不能删除。"
                         f"要删请先迁走或清空这些合同。"}

    # ④ 至少留一个池
    total = repo_db.db.rows(
        "SELECT COUNT(*) AS n FROM pool WHERE company_id=%s AND status<>'disabled'", (cid,))
    if int((total[0] or {}).get("n") or 0) <= 1:
        return {"ok": False, "error": "至少要保留一个池，最后一个池不能删"}

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM pool WHERE pool_key=%s AND company_id=%s", (k, cid))
                # 2026-11-27：lib 表已下线，原来靠 `fk_hm_lib` / `fk_ext_lib` 的 CASCADE
                # 顺手清掉表头字典与扩展列，现在必须在这里显式清 —— 否则池删了、
                # 字典留着，将来再建同名池会「继承」上一个池的列名。
                cur.execute("DELETE FROM header_map WHERE pool_key=%s AND company_id=%s", (k, cid))
                cur.execute("DELETE FROM ext_col WHERE pool_key=%s AND company_id=%s", (k, cid))
    except Exception as e:
        return {"ok": False, "error": f"删除池失败：{e}"}

    left = _pools_for(cid)
    _pool_label_clear()          # 删掉的池不许再出现在文案里
    return {"ok": True, "key": k, "name": pool_name, "pools": left}


def api_company_del_request(data: dict) -> dict:
    """POST /api/company_del_request —— 发起「删企业」申请（2026-11-10 用户口径）。

    只给超管；要求**二次输入企业名**完全一致；空企业才让发起。
    发起后不删任何东西，只写一条 company_request + 给所有超管发一条站内通知，
    必须有人在铃铛里点「确认删除」才真删 —— 这就是用户要的「二次输入 + 通知确认留痕」。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以删除企业"}
    cid = str(data.get("id", "") or "").strip()
    confirm = str(data.get("confirm_name", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "缺少企业 id（请刷新页面重试）"}
    name, deny = _company_delete_guard(cid)
    if deny:
        return {"ok": False, "error": deny}
    if confirm != name:
        return {"ok": False, "error": f"企业名对不上：请输入「{name}」四个字原样确认"}
    old = CQ.pending_for(cid)
    if old:
        return {"ok": False, "error": f"「{name}」已经有一条待确认的删除申请，请到铃铛里处理"}
    me_name = str(me.get("name") or me.get("owner_key") or "")
    req = CQ.add(company_id=cid, company_name=name, confirm_text=confirm,
                 snapshot=_company_snapshot(cid),
                 requester_id=str(me.get("user_id") or ""), requester_name=me_name)
    # 通知所有超管（含发起人自己 —— 铃铛里点确认才是真正的"最后一下"）
    for u in _supers():
        try:
            N.add(str(u.get("user_id") or ""),
                  f"待确认：删除企业「{name}」",
                  f"{me_name} 申请删除企业「{name}」（当前 {req.get('snapshot')}）。"
                  f"确认无误请点「确认删除」，点「取消」则作废。此操作不可恢复。",
                  kind="co_del_req", link="coreq:" + str(req.get("request_id") or ""))
        except Exception:
            pass
    return {"ok": True, "request": req,
            "message": f"已提交，请到右上角铃铛里点「确认删除」才会真正删除「{name}」"}


def api_company_del_review(data: dict) -> dict:
    """POST /api/company_del_review {request_id, approve} —— 铃铛里点确认/取消。

    只有超管能批；批准那一刻**重新**跑一遍三闸（申请是空的、批准前被塞了数据 → 拒绝）。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以确认删除企业"}
    rid = str(data.get("request_id") or "").strip()
    approve = bool(data.get("approve"))
    req = CQ.get(rid)
    if not req:
        return {"ok": False, "error": "申请不存在"}
    if req.get("status") != CQ.ST_PENDING:
        return {"ok": False, "error": "这条申请已经处理过了"}
    cid = str(req.get("company_id") or "")
    name = str(req.get("company_name") or cid)
    if approve:
        _nm, deny = _company_delete_guard(cid)
        if deny:
            return {"ok": False, "error": deny}
        res = _company_delete_now(cid)
        if not res.get("ok"):
            return res
    reviewer = str(me.get("name") or me.get("owner_key") or "")
    row = CQ.update(rid, status=(CQ.ST_APPROVED if approve else CQ.ST_REJECTED),
                    reviewer_id=str(me.get("user_id") or ""),
                    reviewer_name=reviewer, reviewed_at=CQ._now(),
                    note=str(data.get("note") or ""))
    try:
        N.add(str(req.get("requester_id") or ""),
              (f"企业「{name}」已删除" if approve else f"删除「{name}」已取消"),
              f"{reviewer} {'确认删除' if approve else '取消了'}企业「{name}」。",
              kind="co_del_res", link="settings")
    except Exception:
        pass
    return {"ok": True, "status": row.get("status"), "deleted": cid if approve else "",
            "reviewer_name": reviewer, "companies": _companies_for(me)}


def api_users_save(data: dict) -> dict:
    """POST /api/users_save —— 创建账号 / 调整「身份 / 片区 / 责任人对应名」。"""
    deny = _require_hq()
    if deny:
        return deny
    name = str(data.get("name", "") or "").strip()
    if not name:
        return {"ok": False, "error": "姓名不能为空"}
    role = str(data.get("role", "") or "").strip()
    if role not in U.ROLES:
        return {"ok": False, "error": f"身份只能是：{'、'.join(U.ROLES)}"}
    zones = data.get("zones") or []
    if isinstance(zones, str):
        zones = [z for z in zones.split("|") if z.strip()]
    # 2026-11-23：片区改为动态字典，**任何非空值都合法**（不再是固定 8 项）。
    # 这里只做归一、去重和长度保护；合法值的清单由 `_zone_values()` 从合同数据算出来，
    # 前端下拉就是用它，账号绑定的值即使暂时没有合同在用也原样保留（不清配置）。
    zones = [z for z in dict.fromkeys(L.normalize_zone(z) for z in zones) if z]
    _long = [z for z in zones if len(z) > 32]
    if _long:
        return {"ok": False, "error": f"片区名太长（最多 32 字）：{'、'.join(_long)}"}
    if role == U.ROLE_ZONE and not zones:
        return {"ok": False, "error": "片区经理必须至少选一个片区"}
    if role in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT, U.ROLE_HQ) and zones:
        return {"ok": False, "error": "超级管理员/企业管理员/经营部看全部数据，请清空片区"}
    if role == U.ROLE_CLERK and len(zones) > 1:
        return {"ok": False, "error": "项目负责人只能归属一个片区（新建数据时作为默认片区）"}

    uid = str(data.get("user_id", "") or "").strip()
    before = None
    if uid:
        raw = next((u for u in U.load_users() if u.get("user_id") == uid), None)
        before = U.public_view(raw) if raw else None

    # 2026-11-10 多企业：超管可指定企业；企业管理员只能管本企业、且不能造超管。
    _me = auth.get_request_user() or {}
    _is_super = _me.get("role") == U.ROLE_SUPER
    _my_cid = str(_me.get("company_id") or "")
    if _is_super:
        company_id = str(data.get("company_id") or "").strip() or             str((before or {}).get("company_id") or "") or _default_company_id()
        if role == U.ROLE_SUPER:
            company_id = ""            # 超管跨企业，不归属任何一家
    else:
        if role == U.ROLE_SUPER:
            return {"ok": False, "error": "企业管理员不能创建超级管理员"}
        if before is not None and str(before.get("company_id") or "") != _my_cid:
            return {"ok": False, "error": "只能管理本企业的账号"}
        company_id = _my_cid

    # 2026-11-13 用户口径（第二版）：**登录账号不能重复** —— 不是姓名。
    # 数据库虽然有 uk_account 唯一索引，但真撞车时抛的是底层异常，前端只能看到"保存失败"，
    # 不知道是账号重了。这里先查一遍，给明确提示；比对忽略大小写与首尾空格。
    _acc = str(data.get("account", "") or "").strip()
    if _acc:
        for _u in U.load_users():
            if uid and str(_u.get("user_id") or "") == uid:
                continue                      # 编辑自己不算冲突
            if str(_u.get("account") or "").strip().lower() == _acc.lower():
                return {"ok": False,
                        "error": f"登录账号「{_acc}」已被占用（{_u.get('name') or ''}），请换一个"}

    # 2026-10-23：别把最后一个超管降级/停用掉（否则没人能再进系统与设置）
    guard = _guard_last_super(uid, new_role=role, new_status=str(data.get("status", "") or "") or None)
    if guard:
        return guard

    payload = {"user_id": uid, "name": name, "role": role, "zones": list(zones),
               "company_id": company_id,
               "owner_key": str(data.get("owner_key", "") or "").strip(),
               "account": str(data.get("account", "") or "").strip(),
               "email": str(data.get("email", "") or "").strip(),
               "phone": str(data.get("phone", "") or "").strip(),
               "status": str(data.get("status", "") or U.ST_ACTIVE)}
    # 2026-10-23：账号由经营部创建 —— 传了 password 就设/重置口令（PBKDF2 存散列，不存明文）
    pwd = str(data.get("password", "") or "")
    if pwd:
        if len(pwd) < 6:
            return {"ok": False, "error": "口令至少 6 位"}
        h, s = U.hash_password(pwd)
        payload["pass_hash"] = h
        payload["salt"] = s
        payload.setdefault("status", U.ST_ACTIVE)
        if payload.get("status") == U.ST_PENDING:
            payload["status"] = U.ST_ACTIVE      # 建了账号就等于已启用
    saved = U.upsert(payload)
    try:
        N.notify_perm_change(saved, before)
    except Exception as e:                     # 通知失败不该挡住权限保存
        return {"ok": True, "user": saved, "notice_error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "user": saved}


def _project_recipients(company_id: str, zone: str, me_id: str,
                        depts: set | None = None) -> list[dict]:
    """通知收件人：按前端勾选的「接收部门」筛选。

    2026-11-13 用户口径：
      · 发送时可选：经营部(hq) / 公司领导(leader) / 企业管理员(ent_admin) / 超管(super)；
      · **超管只有企管和公司领导能发** —— 服务端二次校验，不信任前端；
      · 只发**本公司**的对应部门（超管跨企业，不受此限）；
      · 片区经理不在勾选项里，仍按项目所属片区自动带上（他是项目相关人）。
    """
    depts = set(depts or ())
    _map = {"hq": U.ROLE_HQ, "leader": U.ROLE_LEADER,
            "ent_admin": U.ROLE_ADMIN_ENT, "super": U.ROLE_SUPER}
    want = {_map[d] for d in depts if d in _map}
    out: list[dict] = []
    for u in U.load_users():
        if u.get("status") == U.ST_DISABLED:
            continue
        uid = str(u.get("user_id") or "")
        if uid == me_id:
            continue
        role = u.get("role")
        ucid = str(u.get("company_id") or "")
        if role == U.ROLE_SUPER:
            # 超管跨企业，不判 company_id；但必须 depts 里勾了 super 才发
            if U.ROLE_SUPER in want:
                out.append(u)
            continue
        if company_id and ucid and ucid != company_id:
            continue
        if role in want:
            out.append(u)
        elif zone and role == U.ROLE_ZONE and zone in [str(z) for z in (u.get("zones") or [])]:
            out.append(u)
    # 去重
    seen, res = set(), []
    for u in out:
        uid = str(u.get("user_id") or "")
        if uid and uid not in seen:
            seen.add(uid)
            res.append(u)
    return res


def api_notice_send(data: dict) -> dict:
    """POST /api/notice_send {contract_id, text} —— 顶栏「发通知」。

    用户口径（2026-11-10）：选项目 + 填内容 → 发送；发送人和发送时间自动带上。
    · 项目必须是**自己看得到的**（否则拒绝，不给"存在但无权"的暗示）
    · 只写通知，不改任何业务数据；只读身份也能用
    """
    me = auth.get_request_user() or {}
    if not me:
        return {"ok": False, "error": "未登录"}
    cid = str(data.get("contract_id", "") or "").strip()
    text = str(data.get("text", "") or "").strip()
    if not text:
        return {"ok": False, "error": "请填写通知内容"}
    if len(text) > 2000:
        return {"ok": False, "error": "内容最多 2000 字"}
    if not cid:
        return {"ok": False, "error": "请选择项目"}
    vis = _visible_cids()
    if vis is not None and cid not in vis:
        return {"ok": False, "error": "项目不存在或不在你的范围内"}
    row = _contract_row_for_write(cid, _pool_dir("ledger")) or {}
    if not row:
        row = _contract_row_for_write(cid, L.MAIN_POOL_DIR) or {}
    name = str(row.get("name") or cid)
    zone = str(row.get("zone") or "")
    company_id = str(me.get("company_id") or "") or str(row.get("company_id") or "") or _current_company_id()
    sender = str(me.get("name") or me.get("owner_key") or "")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")     # 仍要用于返回给前端的 time 字段，勿删
    title = f"项目通知：{name[:30]}"
    # 2026-11-13 用户口径：正文里不要再带一遍时间 ——
    # 通知列表本身已经显示「发送时间」，正文再写一次会重复两行。
    # 只留发送人姓名 + 内容。
    body = f"{sender}：" + chr(10) + text
    # 2026-11-13 用户口径：接收部门由前端勾选（经营部/公司领导/企业管理员/超管）。
    # 服务端**再校验一次角色** —— 经营部就算伪造 depts:["super"] 也发不到超管。
    _depts = data.get("depts")
    if _depts is None:
        _depts = ["hq", "leader", "ent_admin"]          # 兼容旧版前端
    if isinstance(_depts, str):
        _depts = [_depts]
    _depts = {str(x).strip() for x in (_depts or []) if str(x).strip()}
    if "super" in _depts and str(me.get("role") or "") not in (U.ROLE_ADMIN_ENT, U.ROLE_LEADER):
        _depts.discard("super")
    if not _depts:
        return {"ok": False, "error": "请至少选择一个接收部门"}
    n = 0
    for u in _project_recipients(company_id, zone, str(me.get("user_id") or ""), _depts):
        try:
            N.add(str(u.get("user_id") or ""), title, body, kind="feedback", link="contract:" + cid)
            n += 1
        except Exception:
            pass
    return {"ok": True, "notified": n, "contract_name": name, "sender": sender, "time": ts,
            "message": f"已发送给 {n} 位相关同事"}


def api_feedback(data: dict) -> dict:
    """POST /api/feedback —— 只读身份（片区经理/项目负责人）反馈问题给有权限的人。

    用户口径（2026-11-10）：「直接写反馈发送到对应的权限账号」——
    不做审批写回、不改任何业务数据，只把小喇叭消息发给本企业经营部/领导/企管 + 超管。
    这样片区发现问题有系统内入口，但**依然碰不到数据**。
    """
    me = auth.get_request_user() or {}
    if not me:
        return {"ok": False, "error": "未登录"}
    cid = str(data.get("contract_id", "") or "").strip()
    text = str(data.get("text", "") or "").strip()
    if not text:
        return {"ok": False, "error": "请把要反馈的问题写清楚"}
    if len(text) > 1000:
        return {"ok": False, "error": "反馈内容最多 1000 字"}
    if cid:
        deny = _ensure_contract_visible(cid)      # 只能对本片区（自己看得到的）合同反馈
        if deny:
            return deny
        _row = _contract_row_for_write(cid, _pool_dir(_norm_pool(data.get("pool")))) or {}
        name = str(_row.get("name") or cid)[:30]
    else:
        name = ""
    sender = str(me.get("name") or me.get("owner_key") or "")
    title = f"节点反馈：{name}" if name else "节点反馈"
    body = f"{sender}：{text}"
    n = 0
    for u in _reviewers(str(me.get("company_id") or _current_company_id())):
        if str(u.get("user_id") or "") == str(me.get("user_id") or ""):
            continue                              # 不给自己发
        try:
            N.add(str(u.get("user_id") or ""), title, body, kind="feedback",
                  link=("contract:" + cid) if cid else "")
            n += 1
        except Exception:
            pass
    return {"ok": True, "notified": n,
            "message": f"已发送给 {n} 位有权限的同事，他们会在铃铛里看到"}


def api_append_action(data: dict) -> dict:
    """Web 入口的硬校验：合同必须存在；节点非空时必须属于该合同（空节点＝按合同整体登记）。

    校验顺序：合同非空 → 合同存在 → 节点归属 → 日期解析（日期后置，避免报错误导）。
    命令行入口 core/append_action.py 保持宽松（Agent 台账写入口，不受此处约束）。

    2026-10-22：加 `pool`（`main`/`ledger`，缺省 ledger）—— 「动作留痕」卡的合同下拉与
    落盘目标都跟着所选池走：校验用**该池**的合同/节点，写盘进**该池**的 `actions.csv`。
    """
    from append_action import append_action, DuplicateActionError
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if pool == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    atype = str(data.get("action_type", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同不能为空：请先在「合同」下拉里选择一个合同。"}
    if not atype:
        return {"ok": False, "error": "动作类型不能为空。"}
    # 2026-10-26 验收发现：这里用 `_pool_dir(pool)`，合同在库里就报「合同不存在: 1」。
    # 改为按合同反查所在目录（选了库用库，没选库就在池根+各库中找）。
    _act_dir = _pool_dir(pool)
    deny = _guard_contract_write(cid, _act_dir, "登记动作")
    if deny:
        return deny
    try:
        led = L.load_ledger(_act_dir)
        try:
            _contract = led.contract(cid)
        except L.LedgerError:
            return {"ok": False, "error": f"合同不存在：{cid}（请先在「台账与数据」登记该合同）。"}
        available = [n.node_id for n in led.nodes_of(cid)]
        if nid:
            # 认「显示编号」写法：屏幕上写 39-01，用户就该能填 39-01（反查回台账键再入参）
            real = _alias_hit(nid, available)
            if real is None:
                tip = "、".join(disp_node_no(n) for n in available) if available else "（该合同暂无应收节点）"
                return {"ok": False,
                        "error": f"节点「{disp_node_no(nid)}」不属于合同「{disp_contract_no(cid)}」。"
                                 f"该合同可用节点：{tip}。"
                                 f"若无需关联到具体节点，请把节点留空（留空＝按合同整体登记）。"}
            nid = real            # ⚠️ 落库必须用台账键，否则外键指向一个不存在的节点
        done = date.fromisoformat(str(data["done_date"])) if str(data.get("done_date", "")).strip() else None
        plan = date.fromisoformat(str(data["plan_date"])) if str(data.get("plan_date", "")).strip() else date.today()
        rec = L.ActionRecord(action_id="", contract_id=cid, node_id=nid,
                             action_type=atype, plan_date=plan,
                             done_date=done, executor=str(data.get("executor", "HUMAN")),
                             statute_interrupt=bool(data.get("interrupt")),
                             confirmed_by=data.get("confirmed_by") or None,
                             note=str(data.get("note", "")),
                             # 2026-11-20：带上内部主键 —— 存储层按编号找合同时，
                             # 同编号（两池各一份 / 跨企业撞号）会静默挂到另一份合同上。
                             contract_ref=int(getattr(_contract, "id", 0) or 0))
        # 2026-10-26：写进**合同所在目录**（池根写、库里读会导致动作日志看不见）
        aid = append_action(rec, _act_dir)
        return {"ok": True, "action_id": aid, "pool": pool}
    except DuplicateActionError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ================================================================ 动作备注附件（PDF）


# ---------------- 合同级附件（2026-12-01 用户口径） ----------------


def api_action_delete(data: dict) -> dict:
    """删除**整条动作日志**（台账行 + 它挂的全部 PDF）。

    2026-10-19 第三十五轮用户口径：「点击以后会删除对应的日志数据和内容」。
    实现：先按 `action_id` 找到该行 → 删掉 `附件/<档案键>/` 下的全部附件文件 →
    再从 `actions.csv` 删掉这一行（持写锁 + 原子落盘）。
    ⚠️ 只删这一条，绝不动同合同的其它动作行。"""
    aid = str(data.get("action_id", "") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    pdir = _pool_dir(pool)
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        # 2026-11-20 修：库模式下池根恒 0 行，原来这里直接「动作不存在」——
        # 删除功能其实一直是坏的（下面按池根读 actions 也是 0 行，两道都错）。
        # 与登记动作同一个解法：整个池的视图要逐个库找，找到再按合同反查目录。
        for _ld in L.lib_dirs(pdir):
            if _ld == pdir:
                continue
            _l = L.load_ledger(_ld, unscoped=True)
            _h = next((a for a in _l.actions if a.action_id == aid), None)
            if _h is not None:
                hit = _h
                break
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    pdir = _pool_dir(pool)

    # 2026-10-23：删动作也要判权，否则项目负责人能删掉别人合同的催收留痕
    deny = _guard_contract_write(hit.contract_id, pdir, "删除动作")
    if deny:
        return deny

    names = _attach_names(getattr(hit, "attachment", ""))
    removed_n = 0
    for n in names:
        if _attach_unlink(hit.contract_id, n):
            removed_n += 1

    path = pdir / "actions.csv"
    hit_row = False
    # 差集删除必须声明范围：不声明就只 UPSERT 不删（删最后一条时会静默无效）。
    # 用合同维度而不是库维度 —— 库维度有「本次行数 ≥ 现有行数」的护栏，删一条永远过不去。
    _ref = int(getattr(hit, "contract_ref", 0) or 0)
    if not _ref:
        # 2026-11-21：老数据 contract_ref=0 的行走不了「按 contract_refs 差集」删除
        # （repo 层 _refs_scope 会过滤掉 0，差集不执行 → 删不掉）。
        # 这类行当前库里 0 条，纯隐患。这里用 action_id + contract_id 精确删单行兜底，
        # 绝不碰同合同其它动作（铁律：写路径不能整表写回可见行）。
        try:
            import db as _db
            _db.run("DELETE FROM action WHERE action_id=%s AND contract_ref=0 AND contract_id=%s",
                    (aid, hit.contract_id))
            hit_row = True
        except Exception:
            hit_row = False
    else:
        with L.ledger_write_lock(pdir):
            rows = repo.read_table(path)
            keep = [r for r in rows if str(r.get("action_id", "")).strip() != aid]
            hit_row = len(keep) != len(rows)
            if hit_row:
                repo.write_csv(path, L.ACTION_COLS, keep,
                               replace_scope={"contract_refs": [_ref]})
    if not hit_row:
        return {"ok": False, "error": f"未找到该条动作记录：{aid}"}
    return {"ok": True, "action_id": aid, "contract_id": hit.contract_id,
            "removed_attachments": removed_n, "removed_total": len(names)}


# ============================================================ 应收节点的收款凭证（PDF）


PLACEHOLDERS = ["合同编号", "项目名称", "对方名称", "我方名称", "签订日期", "合同金额",
                "验收合格日", "约定付款期限", "应付款日", "逾期天数", "未付金额",
                "利息口径", "利息累计", "本息合计", "今日", "限期日", "联系人", "电话"]


_LOCK_PHS = (_CID_PH, _NOTE_PH)


# ================================================================ 驾驶舱数据筛选


# 2026-11-30：`_queue_table()` / `_queue_table_scope()` 删除 —— 驾驶舱筛选框后来改成
# 直接吃 `/api/collection_queue` 的实时投影，这两个函数从 2026-10-28 起就没有调用点
# （全仓 grep 0 命中，`CQ.load_queue` 也随之只剩模块自身在用）。


# ---------------------------------------------------------------- 今日待办（按合同合并）


def _audit_company(me: dict, path: str, body, result) -> str:
    """这条日志算在哪家企业名下。

    超管跨企业 → 记到**目标企业**（新建企业记新企业、删企业记被删的那家），
    这样"按公司分类"才有意义；其他身份记自己企业。
    """
    role = str(me.get("role") or "")
    cid = str(me.get("company_id") or "")
    if role != U.ROLE_SUPER:
        return cid
    b = body if isinstance(body, dict) else {}
    r = result if isinstance(result, dict) else {}
    for k in ("company_id",):
        if b.get(k):
            return str(b[k])
    if path.startswith("/api/company"):
        if isinstance(r.get("company"), dict) and r["company"].get("id"):
            return str(r["company"]["id"])
        if r.get("deleted"):
            return str(r["deleted"])
        if b.get("id"):
            return str(b["id"])
    if isinstance(r.get("company"), dict) and r["company"].get("id"):
        return str(r["company"]["id"])
    return cid or _default_company_id()


_CO_NAME_CACHE: dict[str, str] = {}


def _company_name_of(cid: str) -> str:
    """企业名（给日志做快照；企业被删后日志里仍有名字）。"""
    cid = str(cid or "").strip()
    if not cid:
        return ""
    if cid in _CO_NAME_CACHE:
        return _CO_NAME_CACHE[cid]
    name = ""
    try:
        import repo_db
        r = repo_db.db.rows("SELECT name FROM company WHERE id=%s", (cid,))
        if r:
            name = str(r[0].get("name") or "")
    except Exception:
        name = ""
    if name:                       # 空名不缓存：企业可能是刚建的，下次再查
        _CO_NAME_CACHE[cid] = name
    return name


def _audit_days(v) -> int:
    """表头「时间」筛选：只接受 1 / 7 / 30 三档，其余当「不限」。"""
    try:
        n = int(str(v or "0").strip())
    except Exception:
        return 0
    return n if n in (1, 7, 30) else 0


def api_audit_events(q: dict | None = None) -> dict:
    """GET /api/audit_events?company=&limit=&q= —— 操作日志（2026-11-10 用户口径）。

    · 企业管理员：只能看**本企业**，切不了公司；
    · 超级管理员：可看**所有企业**，按公司分组，默认只显示一家（有合同的第一家）。
    """
    me = auth.get_request_user() or {}
    role = str(me.get("role") or "")
    if role not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有企业管理员或超级管理员可以查看操作日志",
                "events": [], "companies": [], "company_id": ""}
    q = q or {}
    # 2026-11-12：只看我自己（超管可跨企业，企管仍限本企业）
    mine = str(q.get("mine") or "").strip() in ("1", "true", "on")
    my_cid = str(me.get("company_id") or "")
    if role == U.ROLE_ADMIN_ENT:
        cid = my_cid
        if not cid:
            return {"ok": True, "events": [], "companies": [], "company_id": "",
                    "can_switch": False, "limit": 100, "mine": mine}
    elif mine:
        # 超管勾「只看我自己」→ 不限企业，看自己在所有企业做过的操作
        cid = ""
    else:
        cid = str(q.get("company") or "").strip() or _default_company_id()
        known = {c["id"] for c in _companies_for(me)}
        if cid and cid not in known:
            cid = _default_company_id()
    try:
        limit = int(q.get("limit") or 100)
    except Exception:
        limit = 100
    limit = max(1, min(limit, 500))
    qs = str(q.get("q") or "").strip()
    # 2026-11-12 用户口径（两次确认后的最终版）：
    #   · 企管能看到**本企业名下的所有操作** —— 包括超管对本企业做的
    #     （超管不属于任何企业，但他的操作落在被操作企业名下，这对企管是有效信息）；
    #   · 企管看不到**别家企业**的任何记录。
    # 所以按「业务归属企业」过滤，不按操作人企业。`user_company_id` 字段保留备用。
    _mine_uid = str(me.get("user_id") or "") if mine else ""
    events = AL.query(cid, limit=limit, q=qs,
                      mine_user_id=_mine_uid,
                      result=str(q.get("result") or "").strip(),
                      role=str(q.get("role") or "").strip(),
                      action=str(q.get("action") or "").strip(),
                      target_type=str(q.get("target_type") or "").strip(),
                      user_id=str(q.get("user_id") or "").strip(),
                      days=_audit_days(q.get("days")))
    # 2026-11-28：历史行里 action 存的是接口路径（补映射之前写的），渲染成「/api/pool_del」
    # 这种给业务人看不懂的东西。这里按 ACTIONS 再翻一次，翻不到才原样保留。
    for _e in events:
        _a = str(_e.get("action") or "")
        if _a.startswith("/api/"):
            _e["action"] = AL.ACTIONS.get(_a, (_a,))[0]
    counts = AL.count_by_company()
    comps = []
    for c in _companies_for(me):
        info = counts.get(c["id"]) or {}
        comps.append({"id": c["id"], "name": c["name"],
                      "count": int(info.get("count") or 0), "deleted": False})
    # 企业被删了，但日志要留痕 —— 用快照名字补一项「已删除企业」，**只有超管**能看到。
    # ⚠️ 不能补给企管：那等于把别家企业的名字和日志条数透给他（实测踩过）。
    # 2026-11-28 用户口径：下拉里出现「out_company（已删除）」这种残留项，删干净。
    # 企业下拉只列**当前真实存在**的企业；历史日志里指向已不存在企业的记录，
    # 让它随企业一起沉底，不再单独造一项（info["name"] 为空时还会把内部 id 露出来）。
    total = len(events) if mine else int((counts.get(cid) or {}).get("count") or 0)
    # 表头筛选的可选值（2026-11-28）。动作按「中文名」聚合 —— 历史行存的是接口路径，
    # 同一个动作会同时出现「删除池」和「/api/pool_del」两个值，必须合并。
    try:
        fv = AL.facets(cid, _mine_uid)
    except Exception:
        fv = {"actions": [], "roles": [], "targets": [], "users": []}
    _am = {}
    for _it in fv.get("actions") or []:
        _v = str(_it.get("v") or "")
        _cn = AL.ACTIONS.get(_v, (_v,))[0] if _v.startswith("/api/") else _v
        _am[_cn] = int(_am.get(_cn) or 0) + int(_it.get("n") or 0)
    fv["actions"] = [{"v": k, "n": v} for k, v in
                     sorted(_am.items(), key=lambda kv: -kv[1])]
    return {"ok": True, "company_id": cid, "events": events, "companies": comps,
            "can_switch": role == U.ROLE_SUPER, "limit": limit, "total": total,
            "mine": mine, "query": qs, "facets": fv}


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


# 2026-11-27：`_ensure_lib_dirs()` 删除。它唯一的职责是「lib 表有记录 → 磁盘补一个空目录」，
# 因为旧读链靠扫描 `台账/库/*` 判断有哪些库。库下线后读链直接按 pool_key 查，磁盘目录
# 与数据完整性彻底脱钩 —— 这个函数连同它要维护的那批空目录一起作废。


def _ensure_builtin_admin() -> None:
    """启动时兜底：账号表为空就建内置超管（清空数据后不用再手动初始化）。"""
    try:
        import users as _U
        if _U.ensure_builtin_admin():
            print("  已创建内置超管账号：", _U.BUILTIN_ADMIN["account"])
    except Exception as e:          # 不让账号问题挡住服务启动
        print("  ⚠ 内置超管创建失败：", e)


        # mirror_state（导出镜像状态）库里没有这张表，且它不属于业务数据 ——
        # CSV 存储下线后不再补空文件；load_mirror_state 对"文件不存在"已返回空列表，
        # 功能自然退化成"没有镜像记录"，不影响主台账（2026-10-30）。


# ================================================================ 晨越池（第二份对等台账）


# ---------------------------------------------------------------- 池显示名（唯一来源）


def _pool_label_clear() -> None:
    """池增删改后必须调：否则同一进程里还返回旧名字。"""
    _POOL_LABEL_CACHE.clear()


# ======================================================== 写操作越权校验（2026-10-23）
# 读接口已经按身份筛行，但**写接口必须自己再判一次**：
#   · 看不见的行，不许改、不许加节点、不许记动作、不许传凭证
#   · 判据与读完全一致（走 repo.visible），避免"能看不能改"和"能改看不见"两种割裂
# ⚠️ 校验时读表要 unscope=True：这里是在**判断权限**，不是展示数据，
#    用过滤后的结果判断会得出"不存在"这种误导性结论。


BAD_CHARS = "\\/:*?\"<>|"


# 2026-11-27 库概念下线：`_safe_lib()` / `_dir_of_contract()` / `_lib_dir()` 三个函数删除。
# 它们存在的唯一目的是「把库名拼成磁盘目录」，数据搬进 MySQL 后这条路径只做一件事：
# 绕一圈回到池目录。现在调用点一律直接用 `_pool_dir(pool)`，少一次查库、少一个坑
# （旧的 `_dir_of_contract` 在 db 模式下要查一次 `JOIN lib` 才敢返回目录）。


def api_pool_contracts(q: dict | None = None) -> dict:
    """重名池合同列表（与主档 `/api/contracts` 同结构、同列，只是数据源是池目录）。

    ⚠️ 纯只读池：**不并入** `/api/overview` / `/api/dashboard` /
    `/api/collection_queue` 等主档统计 —— 池内数据独立存档（用户口径 2026-10-16）。"""
    cfg = load_cfg()
    d = POOL_DIR
    led = L.load_ledger(d)
    today = date.today()
    # 2026-11-10 隔离补漏：原来返回池内全部合同 —— 龙岗经理能看到光明、大鹏…
    _vis = _visible_cids()
    return {"contracts": [contract_brief(led, cfg, c, today)
                          for c in sorted(led.contracts, key=_row_sort_key)
                          if _vis is None or c.contract_id in _vis],
            "extra_cols": _ext_cols_live("contracts", d),
            # 2026-10-23：表格展示列 = 本池源表表头
            "columns": _ledger_columns_all(d)}


def api_add_pool_contract(data: dict) -> dict:
    """重名池新增合同：与主档同字段；编号留空 → 自动分配纯数字（001、002…，与第一个池同一套）。"""
    # 2026-10-20：与主档同口径，只强制「项目名称」，日期/金额填了才校验、留空放行。
    required = ["name"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if str(data.get("sign_date", "")).strip():
        try:
            date.fromisoformat(str(data["sign_date"]))
        except Exception as e:
            return {"ok": False, "error": f"日期格式错误: {e}"}
    if str(data.get("amount", "")).strip():
        try:
            Decimal(str(data["amount"]))
        except Exception as e:
            return {"ok": False, "error": f"金额格式错误: {e}"}
    # 2026-11-23：片区改为动态字典（`_zone_values`），**任何非空值都合法** ——
    # 不再是固定 8 项，所以这里只做归一（占位写法→无片区）和长度保护，不做白名单拒绝。
    _z = L.normalize_zone(str(data.get("zone", "") or ""))
    if len(_z) > 32:
        return {"ok": False, "error": f"所属片区名太长（{len(_z)} 字），最多 32 字"}
    data = dict(data); data["zone"] = _z
    # 2026-10-23：非经营部/超管 录入的合同**自动归到自己名下**（owner=自己），
    # 否则新建完他自己看不到这条（owner 为空只有经营部可见）。
    _s = repo.current_session()
    # 片区没填 → 用当前账号归属的片区（项目负责人/片区经理都可能是这种情形），
    # 否则片区经理看不到"片区内项目负责人写入的数据"（片区为空只对经营部可见）
    if not str(data.get("zone", "") or "").strip() and _s.zones:
        data["zone"] = _s.zones[0]
    # 2026-10-23 用户权限口径（脑图）：「经营部 补充：新增晨越池数据【必须手动选片区】」。
    # 经营部/超管没有绑定片区（_s.zones 为空），走到这里 zone 仍为空就必须拒绝 ——
    # 片区经理取数靠「数据片区 = 我的绑定片区」，没标片区的记录他们永远看不到，
    # 等于这条数据静默只对经营部可见；与其事后发现漏了，不如提交时就拦住。
    if not str(data.get("zone", "") or "").strip():
        return {"ok": False,
                "error": f"请先选择「所属片区」—— {_pool_label('main')}数据按片区分派给片区经理，未标片区的记录他们看不到"}
    cfg_cols = L.CONTRACT_COLS
    _d_main = _pool_dir("main")
    path = _d_main / "contracts.csv"
    ext_keys = _ext_col_keys("contracts", _d_main)
    _ensure_pool_files()
    # 整段持锁 + 原子落盘（与主档 api_add_contract 同因：并发登记会丢行/写坏表）
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        typed = str(data.get("contract_id", "") or "").strip()
        # 2026-11-28：编号与第一个池**完全同一套**（纯数字 001/002，无前缀），
        # 原来这里发 `num{n}`、docstring 还写着 `re{n}`，两套前缀一起废掉。
        _pool_ids = _pool_cid_rows("main")
        cid = typed or _next_cid([r.get(k) for r in _pool_ids
                                  for k in ("contract_id", "contract_no")])
        if not typed:
            cid = _alloc_cid(cid, {str(r.get("contract_id", "")) for r in _pool_ids})
        dup = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if dup is not None:
            if typed:
                same = "" if dup == cid else f"（池内键 {dup}）"
                return {"ok": False, "error": f"重名池编号已存在: {cid}{same}"}
            return {"ok": False, "error": f"重名池编号冲突: {cid}"}
        row = {k: str(data.get(k, "") or "") for k in cfg_cols}
        row["contract_id"] = cid
        row["amount"] = f"{Decimal(str(data['amount'])):.2f}" if str(data.get("amount", "")).strip() else ""
        for k in ext_keys:                     # 动态列：未填即空
            row[k] = str(data.get(k, "") or "")
        for nc in _AMOUNT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = f"{Decimal(_num_norm(row[nc]) or '0'):.2f}"
                except Exception:
                    row[nc] = ""
        for nc in _INT_NEW_COLS:
            if str(row.get(nc, "")).strip():
                try:
                    row[nc] = str(int(Decimal(_num_norm(row[nc]) or "0")))
                except Exception:
                    row[nc] = ""
        for df in _DATE_FIELDS:
            if df != "sign_date" and str(row.get(df, "")).strip():
                row[df] = _date_norm(row[df])
        row["source"] = "manual"      # 池内合同也是界面手动登记 → 序号后带「手」标（与主档一致）
        row["company_id"] = _current_company_id()   # 2026-11-10 企业归属
        row.setdefault("dispute_clause", "LITIGATION")
        row.setdefault("status", "ACTIVE")
        if not row.get("cp_type"):
            row["cp_type"] = "ORGAN"
        rows.append(row)
        repo.write_csv(path, L.merge_ledger_header(cfg_cols, path, ext_keys), rows)
    return {"ok": True, "contract_id": cid, "auto_key": not typed}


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

# 2026-11-13 用户口径（方案 B）：只读身份可以 POST 的接口白名单。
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
)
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
                # 2026-12-01：合同级附件下载（走字节流分支，权限在 api_contract_attach 里按合同可见性判）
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
    "/api/settings": (SCOPE_SUPER, lambda b: {"ok": True, "config": _masked(save_cfg(b))}),
    "/api/app": (SCOPE_WRITE, lambda b: {"ok": True, "app": save_app(b, repo.current_session().user_id)}),
    "/api/app_company_del": (SCOPE_WRITE, lambda b: {"ok": True, "app": del_company(
        str(b.get("name") or ""), repo.current_session().user_id)}),
    "/api/settings/test": (SCOPE_SUPER, lambda b: ds_ping()),
    "/api/settings/workbuddy_test": (SCOPE_SUPER, lambda b: wb_ping()),
    "/api/kb_rebuild": (SCOPE_SUPER, lambda b: api_kb_rebuild()),
    "/api/import": (SCOPE_WRITE, lambda b: api_import(b)),
    # 2026-11-20：导入前预演（只读，不写库）。确认页靠它出「列名 → 字段」对照表。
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
    # 2026-11-16：healthz 带上**进程启动时间**。用户报「我导出的和你导出的不一样」，
    # 根因是改了 server.py 但 python 进程没重启（实测：进程 10:47 启动、代码 11:39 修改，
    # 跑的仍是改到一半的版本）。版本号看不出这个（同一个 1.2.15），启动时间能。
    "/healthz": (SCOPE_PUBLIC, lambda q: {"ok": True, "app": "合同催收管理系统",
                                          "version": APP_VERSION,
                                          "started_at": APP_STARTED_AT}),
    # 权限分配 / 站内通知（2026-10-23）
    "/api/users": (SCOPE_MANAGE, lambda q: api_users()),
    "/api/companies": (SCOPE_LOGIN, lambda q: api_companies()),
    "/api/company_requests": (SCOPE_LOGIN, lambda q: api_company_requests(q)),
    "/api/pools": (SCOPE_LOGIN, lambda q: api_pools()),
    "/api/pool_contracts": (SCOPE_LOGIN, lambda q: api_pool_contracts_any(q)),
    "/api/contract_search": (SCOPE_LOGIN, lambda q: api_contract_search(q)),
    "/api/notices": (SCOPE_LOGIN, lambda q: api_notices(q)),
    "/api/libraries": (SCOPE_LOGIN, lambda q: api_libraries(q)),
    "/api/overview": (SCOPE_LOGIN, lambda q: api_overview(q)),
    # 2026-11-27：告警唯一出口（实时现算，按身份裁剪），与 overview / AI / 驾驶舱同一函数。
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


def _api_actions(q: dict) -> dict:
    led = _load_pool_ledger(q.get("pool"))
    cid = q.get("contract", "")
    acts = [a for a in led.actions if not cid or a.contract_id == cid]
    # 2026-10-23：动作流水按身份过滤 —— 否则项目负责人能看到别人合同的催收备注与金额
    # 2026-11-20：**按合同主键裁，不按编号**。原实现 `a.contract_id in _vis` 在两池/跨企业
    # 同编号时把别人的动作流水留了下来（实测 A 企业片区经理看到 B 企业 3 条）。
    _vis = _visible_cids()
    if _vis is not None:
        # 2026-11-20：**按合同主键裁，不按编号**。原实现 `a.contract_id in _vis` 在两池/跨企业
        # 同编号时把别人的动作流水留了下来（实测 A 企业片区经理看到 B 企业 3 条）。
        acts = [a for a in acts if _sub_visible(a, _vis, _visible_refs())]
    # ⚠️ 2026-10-19 第三十轮：「时效」列要显示**表单里选的那个是/否**（statute_interrupt 原值），
    #    而不是 interrupt_effective（后者要求 done_date + confirmed_by 都不空才为真，
    #    回执凭证没填时恒为 false → 界面整列全是「—」）。两个都给，各用各的。
    # 排序（2026-10-19 第三十二轮用户口径）：**降序** —— 新登记的排最上。
    # 主键 plan_date 降序；**同一日期内按登记顺序倒序**（CSV 行序＝登记序，用行号当次级键）。
    # ⚠️ 只改行序、不动任何字段：sort 稳定，若只按 plan_date 排，同一天的多条会保持文件原序
    #    （最早登记的在最上），用户看起来就是"升序"。加上行号次级键后，最新登记的在最上。
    _rows = sorted(enumerate(acts), key=lambda t: (t[1].plan_date, t[0]), reverse=True)
    return {"actions": [{"action_id": a.action_id, "contract_id": a.contract_id,
                         "contract_name": _action_contract_name(
                             led, a.contract_id, getattr(a, "contract_ref", 0)),
                         "node_id": a.node_id, "type": a.action_type,
                         "plan_date": a.plan_date.isoformat(),
                         "done_date": a.done_date.isoformat() if a.done_date else "",
                         "executor": a.executor, "interrupt": a.statute_interrupt,
                         "interrupt_effective": a.interrupt_effective,
                         "confirmed_by": a.confirmed_by or "", "note": a.note,
                         "attachment": getattr(a, "attachment", "") or ""}
                        for _i, a in _rows]}


def _action_contract_name(led, cid: str, ref=None) -> str:
    """动作「合同」列要显示**合同名称**（未编号合同的项目名即档案键，也用它）。查不到留空。

    2026-11-20：先按 `contract_ref`（主键）取 —— 同编号两份合同时按编号取会显示
    *另一份*的名字（`led.contract()` 同编号后者覆盖前者，实测动作流水显示的是同编号兄弟合同）。
    """
    try:
        if ref:
            _c = led.contract_by_id(ref)
            if _c is not None:
                return _c.name or ""
    except Exception:
        pass
    try:
        return led.contract(cid).name or ""
    except Exception:
        return ""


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
            # 2026-11-23 按行判（用户口径：金额/手机号也要拦住）：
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
            # 2026-11-20 任务二：金额 / 手机号指纹扫描。**只记账不拦人**（mode=warn）——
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

    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None):
        # 2026-12-02：统一出口记访问日志 —— 与 leak_guard 同一个位置，接口不必各自埋点。
        # 记的是**入参 code**；`_leak_check` 把 200 拦成 500 的情况也如实落盘。
        _t0 = getattr(self, "_t_req", None) or time.perf_counter()
        try:
            return self._send_impl(code, body, ctype, headers)
        finally:
            ACL.access(self, code, _t0)

    def _send_impl(self, code: int, body, ctype: str = "application/json; charset=utf-8",
                   headers: dict | None = None):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        # 2026-11-19：GET 响应带 ETag，内容没变就回 304（不传正文）。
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
                    "/api/setup_state", "/api/logout", "/healthz"}
    PUBLIC_PREFIX = ("/styles.css", "/app.js", "/vendor/", "/favicon")
    # 「系统与设置」相关接口：**只有超级管理员**能调（2026-10-23 用户口径）
    SUPER_ONLY_PREFIX = ("/api/settings", "/api/kb_rebuild", "/api/users")
    # 2026-11-10：企业管理员可以进「账号管理」这几个接口（只能管本企业，后端另有约束）
    ENT_ADMIN_PATHS = ("/api/users", "/api/users_save", "/api/users_delete")

    def _auth_boot(self) -> dict | None:
        """解析 Cookie → 校验会话 → 写入请求上下文（repo 靠它判断"你是谁"）。"""
        self._t_req = time.perf_counter()      # 请求计时起点（_send 里算耗时，2026-12-02）
        try:
            _vis_cache.v = None          # 每个请求重算可见集合（防串身份/防陈旧）
            _alerts_cache.v = None       # 告警同理：跨请求复用会把 A 的告警给 B（越权）
        except Exception:
            pass
        tok = auth.parse_cookie(self.headers.get("Cookie", "")).get(auth.COOKIE_NAME, "")
        info = auth.refresh_role(tok) if tok else None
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
        if u.path == "/api/me":
            info = self._login_info or {}
            role = info.get("role", "")
            return self._send(200, {
                "ok": True, "user": info,
                "role_cn": U.ROLE_CN.get(role, ""),
                # 2026-10-23：能力一律放在 caps 里，并带**接口契约版本**。
                # 前端只看 caps 的**显式 false** 才隐藏东西；字段缺失＝后端是旧进程，界面保持完整。
                "api_version": APP_VERSION,
                "caps_version": CAPS_VERSION,
                "caps": {"system": role in U.SYSTEM_ROLES or role == U.ROLE_ADMIN_ENT,
                         # 2026-11-10：润达池对**所有登录身份**开放，靠行级片区过滤挡数据；
                         # 字段保留（前端据此隐藏整块），但值恒真。
                         "ledger": True,
                         # 「一键导入 Excel」仍然只给经营部/企业管理员/领导/超管
                         "import": role in U.SEE_ALL_ROLES,
                         # 2026-11-04：领导＝只读（能看、能导出、不能改）。
                         # write 为显式 false，前端据此隐藏编辑入口；export 保持 true。
                         "write": role not in U.READ_ONLY_ROLES,
                         "export": True,
                         # 2026-11-13 方案 B：只读身份可调用的 POST 接口白名单，**由后端下发**。
                         # 前端不再自己硬编码一份（那两份曾经漂移，导致领导点 AI 被拦）。
                         # 以后放开新接口给只读身份，只改 RO_READONLY_ALLOW 即可。
                         "readonly_allow": list(RO_READONLY_ALLOW),
                         # 2026-11-16：把前端剩下三处「自己看角色」的判断也收上来
                         # （用户口径：权限真相源只在后端，前端只能是副本）。
                         #   super_only  → 超管专属卡（云端模型/ima/WorkBuddy）、巡检、队列重建
                         #   drafts      → 「文书工作台」整个视图
                         #   notice_super→ 发通知时能否勾「超级管理员」这个接收方
                         "super_only": role == U.ROLE_SUPER,
                         "drafts": role not in U.NO_DRAFTS_ROLES,
                         "notice_super": role in U.NOTICE_SUPER_ROLES},
                # 兼容旧前端：保留扁平字段
                # 2026-11-10：企业管理员也要进「系统与设置」—— 他只能看到「权限分配」
                # 那张卡（管本企业账号），云端模型/ima/WorkBuddy 由前端按 super-only 移除，
                # 后端 /api/settings 仍然只给超管（见 SUPER_ONLY_PREFIX 那段闸门）。
                "can_system": role in U.SYSTEM_ROLES or role == U.ROLE_ADMIN_ENT,
                "can_ledger": True})
        if u.path in ("/", "/index.html"):
            return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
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
                # 2026-11-17 用户口径：凭证要在浏览器里**直接打开预览**，不是下载。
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
                # 2026-11-18：COS 模式下走 body（服务端代转），本地模式走 path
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
            # 2026-10-23：会话 Cookie 是否打 Secure 标记，按「本次请求是不是 HTTPS」自动决定。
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

        # 2026-11-04：只读身份（领导）—— 除「标记通知已读 / 导出报表」外，写接口一律拒绝。
        # 放在分发之前：界面上藏了按钮，直接调接口也一样拦得住。
        _ro_role = (self._login_info or {}).get("role", "")
        # 白名单见模块级 RO_READONLY_ALLOW —— 唯一真相源，同时通过 /api/me 下发给前端。
        # 2026-11-10：/api/patrol 已从白名单移除（巡检会写备份与告警文件，只给超管）。
        if _ro_role in U.READ_ONLY_ROLES and u.path in ROUTES_POST                 and u.path not in RO_READONLY_ALLOW:
            _cn = U.ROLE_CN.get(_ro_role, _ro_role)
            return self._send(403, {"ok": False,
                                    "error": f"当前身份「{_cn}」为只读：只能查看和导出，不能修改、创建或删除"})

        if u.path not in ROUTES_POST:
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception as e:
            return self._send(400, {"error": f"bad json: {e}"})
        try:
            _r = ROUTES_POST[u.path][1](body)
            # 2026-11-10 操作日志：在分发器统一记，新增接口自动覆盖，不靠各接口埋点。
            # 记日志失败绝不影响业务（audit_log.add 内部已吞异常）。
            try:
                _me = self._login_info or {}
                _co = _audit_company(_me, u.path, body, _r)
                AL.add(path=u.path, user=_me, body=body, result=_r,
                       company_id=_co, company_name=_company_name_of(_co),
                       ip=(self.client_address[0] if self.client_address else ""))
            except Exception:
                pass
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
    # 2026-11-10：Windows 控制台是 GBK，启动日志里一旦出现 ⚠ 这类字符，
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
    # 2026-10-30：走库模式先验连接，连不上就带原因退出（不静默回落 CSV）
    try:
        import db as _db
        _db.require()
        print("  数据层：MySQL（已连接）")
    except RuntimeError as e:
        print("\n❌ " + str(e) + "\n")
        raise SystemExit(1)

    _ensure_ledger_files()
    _ensure_builtin_admin()
    _purge_orphans()
    # 2026-11-23：表头映射自检。健康就沉默；有问题只提醒不拦启动
    # （2026-11-14 口径：附属产物坏了不能让整个系统起不来）。
    try:
        for _p in _header_map_selfcheck():
            print("  ⚠ 表头映射自检：" + _p)
    except Exception as _e:
        print(f"  ⚠ 表头映射自检未执行：{type(_e).__name__}: {_e}")
    # 2026-11-24：跨库同名列自检。动态列 key 按库编号，同一表头名在不同库可能落在
    # 不同 xN —— 这不是故障（取列已按库作用域），但**新增库/新增列时的影响面**要看得见。
    try:
        _xl = _cross_lib_label_report()
        if _xl:
            print("  ℹ " + _xl)
    except Exception as _e:
        print(f"  ⚠ 跨库列名自检未执行：{type(_e).__name__}: {_e}")
    # 2026-11-10 多池：每个企业至少要有 池1/池2（幂等，老部署升级后自动补）
    try:
        import repo_db as _rdb
        for _co in _rdb.db.rows("SELECT id FROM company"):
            _ensure_default_pools(str(_co.get("id") or ""))
    except Exception:
        pass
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
