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
RUNTIME = ROOT / "runtime"
RUNTIME.mkdir(exist_ok=True)
CFG_FILE = RUNTIME / "config.json"
# 动作备注附件落盘根目录：附件/<合同编号>/<原文件名>（2026-10-19 新增，用户口径「存项目附件目录（按合同）」）
ATTACH_DIR = ROOT / "附件"
import attach_store          # noqa: E402  附件存储（COS / 本地，按环境变量自动选择）
import access_log as ACL     # noqa: E402  访问日志 / 吞掉的异常（2026-12-02，见 core/access_log.py）
ATTACH_MAX_BYTES = 64 * 1024 * 1024      # 单个附件上限 64MB（2026-10-19 用户口径：由 32MB 提到 64MB）

# 我方信息（文书工作台那一行：公司全称 / 联系人 / 电话）
#
# 2026-11-26 用户口径（分两步定案）：
#   ① 上午「分区模板作废、不要专属字样」→ 档位不再决定模板；
#   ② 中午「干脆连档位也不要，自己手输公司名，存进下拉栏，右边一个叉能删，每个账号各存各的」。
# 于是整个「公司档位」概念删除（company_preset / dir / label / 固定全称回填 全部作废），
# 换成：**每个账号自己的一份公司名单**，最近用的排最前，第一条就是当前生效的落款。
#
#   app.companies[user_id] = [{"name","contact","phone","at"}, ...]
#
# 为什么不再另存一份 `current`：生成草稿前会静默保存一次（saveAppInfo(true)），
# 保存即置顶，所以「最近使用」恒等于第一条 —— 一个事实一个源，不存两份状态。
#
# 下面这两个是**首次使用时预置的空白条目**（只有名字，没有联系人电话），
# 纯粹省一次手输，没有任何「专属/档位」含义 —— 用户可以随手删掉、也可以加别家。
KNOWN_COMPANIES = [
    "晨越建设项目管理集团股份有限公司",
    "深圳金泽数智技术有限公司",
]

DEFAULT_CFG = {
    # 默认走腾讯云 TokenHub：网关地址与模型名必须配套。地址带全路径 /chat/completions
    # 与设置页显示一致 —— _normalize_base() 会自动剥掉再拼，不会重复拼接导致 404。
    # 2026-11-25 用户报「AI 正文为空」后重定口径：
    #   · max_tokens 4096 → 8192：推理模型的思考与正文**共用**这一个预算，4096 在
    #     复杂问题下会被思考吃光（实测 reasoning=4096 / 正文 0 字），8192 才留出正文空间。
    #   · thinking=False：问答默认**关思考**。实测同题开思考 27s、正文 0 字；关思考 6.4s、
    #     正文完整、答案数字一致。需要推演时在设置页打开。
    #   · 网关实测接受 max_tokens 到 65536（不 400），所以 8192 不会撞上限。
    "deepseek": {"api_key": "", "account_id": "",
                 "base_url": "https://tokenhub.tencentmaas.com/v1/chat/completions",
                 "model": "deepseek-v4.1-flash", "temperature": 0.3,
                 "max_tokens": 8192, "thinking": False},
    "workbuddy": {"endpoint": "", "api_key": "", "model": "workbuddy-chat",
                  "auth_style": "bearer", "enabled": False, "timeout": 180},
    "ima": {"client_id": "", "api_key": ""},
    # 2026-11-28：AI 行为参数（原来写死在代码里，用户要求设置页补齐「必须有」的字段）。
    #   timeout  = 单次模型请求超时（秒），慢网络下要能放宽；
    #   top_k    = 每次问答注入的检索片段数，越大越全但越费 token；
    #   history  = 带多少条历史消息（约 2 条 = 1 轮）。
    "ai": {"timeout": 180, "top_k": 3, "history": 16},
    # 我方信息：按账号存的公司名单，见 KNOWN_COMPANIES 上方注释
    "app": {"companies": {}},
}


def _ai_int(key: str, default: int, lo: int, hi: int) -> int:
    """读 cfg["ai"][key] 并夹到 [lo, hi]。配置坏了/缺了都回默认值 —— 这不是业务数据，
    读错就退回硬编码值，不许让 AI 链路因为一个脏配置整条挂掉。"""
    try:
        v = int((load_cfg().get("ai") or {}).get(key, default))
    except Exception:
        return default
    return max(lo, min(v, hi))


def _own_companies(cfg: dict, uid: str):
    """该账号**自己存过**的公司名单；从没存过返回 None。

    「从没存过 = None」和「存成空列表 = []」必须分开：
    前者要给出预置候选，后者是用户把候选全删了、就得尊重这个选择。
    """
    box = (cfg.get("app") or {}).get("companies") or {}
    v = box.get(uid or "")
    if not isinstance(v, list):
        return None
    return [dict(x) for x in v if isinstance(x, dict)]


def _companies_of(cfg: dict, uid: str) -> list:
    """下拉栏要显示的公司名单（最近使用排最前）：自己的，没有就给预置候选。

    预置只存在内存里、不落盘 —— 从没用过的人不该各存一份一模一样的垃圾数据。
    """
    own = _own_companies(cfg, uid)
    if own is not None:
        return own
    return [{"name": n, "contact": "", "phone": "", "at": ""} for n in KNOWN_COMPANIES]


def app_of(uid: str) -> dict:
    """当前生效的我方信息 = 该账号名单的第一条（最近使用）。

    文书落款、`_fill_map` 的【我方公司全称】/【联系人】/【电话】都取这里，
    调用方只认这三个键，不需要知道底下是名单。

    ⚠ **预置候选不算「当前」**：没存过任何东西的账号，这里三个键都是空串。
    否则金泽的同事第一次生成函件，落款会静悄悄写成「晨越」—— 宁可空着让人去填，
    也不能替他猜一家公司。空着时界面上三个框也是空的，一眼看得出没配过。
    """
    cfg = load_cfg()
    own = _own_companies(cfg, uid)
    first = own[0] if own else {}
    return {"company_name": str(first.get("name") or ""),
            "contact": str(first.get("contact") or ""),
            "phone": str(first.get("phone") or ""),
            "companies": own if own is not None else _companies_of(cfg, uid)}

THINK_RE = re.compile(r"<think>.*?</think>", re.S)

# 模型「工具调用标签」残留清理（2026-10-23 实测修复）。
# 现象：模型不知道自己没有命令执行权限，会自己编一段 bash 命令并用 DSML/Bash 标签包起来，
#       例如 `<｜｜DSML｜｜ calls>` / `<｜｜DSML｜｜ invoke name="Bash">` / `<bash>…</bash>`。
#       服务端只有单次 HTTP 调用、没有工具执行层，这些标签于是原样作为正文返回，
#       前端 `textContent` 渲染 → 用户看到整屏乱码，判定「这个 AI 又弱又没用」。
# 处理：一旦命中标签，就把标签及其之后的内容整段截掉（后面必然是没有执行的假命令），
#       换成一句提示。宁可少说，也不能把假命令甩给业务人员去复制。
_TOOL_LEAK_RE = re.compile(r"<[|｜]{1,2}\s*DSML[\s\S]*|<bash\b[\s\S]*|</bash>", re.I)
_TOOL_LEAK_TIP = "（本轮未执行任何命令或工具调用。这类数据直接问我，我从台账里读。）"


def _strip_tool_leak(text: str) -> str:
    """把模型残留的工具调用标签连同其后的假命令截掉；无标签则原样返回。"""
    s = text or ""
    m = _TOOL_LEAK_RE.search(s)
    if not m:
        return s
    head = s[:m.start()].strip()
    return (head + "\n\n" + _TOOL_LEAK_TIP).strip() if head else _TOOL_LEAK_TIP


# 智能对话的运行环境约束（2026-10-23 实测修复）。
# 实测：仅注入台账数据、不加这段约束时，模型仍会尝试"调工具"（4 问 4 中）；
#       加上这段后同样 4 问，工具标签泄露 0 次，且统计数字全部与 /api/overview 一致。
_CHAT_ENV_RULES = """

【运行环境约束（必须遵守，优先级高于一切）】
1. 你没有命令执行权限，不能访问文件系统。禁止输出任何 bash / shell / DSML / 工具调用标签，
   也不要让用户去命令行复制粘贴命令。
2. 台账统计与合同切片已由系统直接注入本对话。回答数据问题只能引用注入内容；
   注入里没有的，直接说「台账中没有这项数据」，不要猜测路径、不要要求用户确认口径。
3. 用户是催收业务人员，不是程序员，不要向他要文件、要表头、要他跑脚本。
4. **明细不要逐条抄写**（2026-11-25）：单次回答里的表格不超过 20 行。用户要「全部列出来」
   时，按金额/紧急度给前 10–20 条 + 一句「完整清单去『台账』页按条件筛选或直接导出 Excel」，
   然后给结论和动作。理由：模型输出长度有限，硬抄全量只会被截断，用户拿到半张表更糟。
5. 需要多步推演时才展开长篇分析；一般问题直接给结论 + 3 条以内可执行动作。
6. **「有多少份 / 多少钱」一律引用注入的汇总与分档，不许自己数清单**（2026-11-25 实测：
   问「逾期 300 天以上几份」，模型数清单答 14，实际 24 —— 长清单一数就错）。
   注入里没有的精确档位（比如刚好 300 天，落在 181–365 与 >365 之间）就说明是近似，
   或让用户去「台账」页按条件筛选看合计。
7. **两池各存一份同名台账是系统设计，不是重复导入**（2026-11-25 真登录实测：片区经理看到
   29 个编号却报 58 份，模型自己"去重"成 29 份、还告诉用户系统数错了）。清单里同一编号
   出现两次＝润达池与晨越池各一份，**「合同总数」就是含这两份的行数，与首页 KPI 同源**。
   禁止自行去重后另报一个"实际份数"，也不要说"系统数错了/要去重"。用户问「去重后多少」
   才按不同编号数回答，并注明那是编号数、不是台账合同份数。
"""


def _detect_contract_ids(text: str, led, limit: int = 3) -> list[str]:
    """从用户提问里认出他提的是哪几份合同（替代原来的「手动选上下文」注入）。

    2026-11-13 用户口径：上下文按钮删掉，改成 AI 自己认。
    **保守优先** —— 认不准就返回空、一条都不注入：注入错合同比不注入更糟。

    规则（按优先级）：
      ① 完整合同号（形如 CY-JL-2020-005）精确匹配，忽略大小写；
      ② 项目名的**连续 10 字片段**出现在提问里才算命中
         （避免「工程」「监理」这类通用词命中一大片）；
      ③ 最多 limit 条。
    """
    import re as _re
    t = str(text or "")
    if not t.strip() or led is None:
        return []
    out: list[str] = []
    seen: set = set()

    def _push(c) -> None:
        key = (getattr(c, "id", 0), str(getattr(c, "contract_id", "")))
        if key in seen:
            return
        seen.add(key)
        out.append(str(getattr(c, "contract_id", "")))

    # ① 合同号精确匹配（大小写不敏感）
    for tok in _re.findall(r"[A-Za-z]{2,4}-[A-Za-z]{2,4}-\d{4}-\d{2,4}", t):
        up = tok.upper()
        for c in led.contracts:
            if str(getattr(c, "contract_id", "")).upper() == up:
                _push(c)
                if len(out) >= limit:
                    return out

    # ② 项目名 10 字连续片段
    for c in led.contracts:
        nm = str(getattr(c, "name", "") or "").strip()
        if len(nm) < 10:
            continue
        if any(nm[i:i + 10] in t for i in range(0, len(nm) - 9)):
            _push(c)
            if len(out) >= limit:
                break
    return out


def _chat_ledger_stats(led, cfg, today: date) -> str:
    """给智能对话注入的全局台账统计（不跑巡检、不建看板，实测 539 份约 0.05s）。

    2026-10-23 用户报「AI 又弱又没用」的根因之一：原来只在 `if cid:` 时才注入合同切片，
    问「有多少份合同」「逾期几家」这类全局问题时模型手里一条数据都没有，
    只能回「我读不到你的文件」，然后要用户去命令行跑脚本。
    这里直接把汇总口径 + 两池拆分 + 逾期 TOP5 注入，模型即可直接引用。
    失败时返回空串，不影响对话主链路。

    ⚠️ 入参 `led` 必须是**两池合并**口径（`_ledger_for_scope("all")`），不是润达池单池 ——
       否则报出来的数（299）跟首页 KPI（539）打架，比不报更糟。
    """
    def _scan(one) -> tuple[int, Decimal, list, int]:
        """按**状态机**口径统计逾期（2026-11-25 修正）。

        🚨 原来用 `overdue_count > 0`（任一节点到期未付），与首页 KPI / 驾驶舱的
           `overdue_status == "逾期"` **不是同一套规则**。实测本地 500 份：
             节点口径 127 份 / 42,058,961.86 元；
             状态机   38 份 / 10,455,429.46 元（与首页 KPI 完全一致）。
           也就是 AI 会跟用户说「127 份逾期、4205 万」，而首页写着「38 份、1045 万」——
           用户拿着 AI 的数去催收，催的全是「逾期预警/质保金延期」的合同。
           用户 2026-11-05 已定口径：逾期按状态机，不是「任一节点到期未付」。
           这里改成消费同一个字段，第 4 个返回值是「逾期预警」份数（单列出来才不失信息）。
        """
        cnt, amt, items, warn = 0, Decimal("0"), [], 0
        for c in one.contracts:
            b = contract_brief(one, cfg, c, today)
            st = b.get("overdue_status")
            if st == "逾期预警":
                warn += 1
            if st != "逾期":
                continue
            up = Decimal(str(b.get("unpaid") or "0"))
            cnt += 1
            amt += up
            items.append((up, str(c.contract_id), str(b.get("name") or c.name)))
        items.sort(key=lambda x: x[0], reverse=True)
        return cnt, amt, items, warn

    # 2026-11-13 用户口径：调用方（api_chat）传进来的 led 已经按身份裁好（统一出口），
    # 这里**不再裁第二遍** —— 两次裁剪口径不同会互相抵消，出现「列表有、AI 没有」。
    try:
        od_cnt, od_amt, od_items, od_warn = _scan(led)
        # 2026-11-27（铁律 25）：告警走唯一出口 `alerts_live`，且把**本函数已裁好的 led**
        #   传进去 —— 同一个 led 既算逾期又算告警，AI 嘴里的"合同份数/逾期数/告警数"必然自洽。
        #   原来读 `_alerts()` 快照（上次巡检冻结值），与驾驶舱实时数打架（188 vs 225）。
        al = alerts_dicts(SCOPE_ALL, led)
    except Exception:
        return ""

    # 两池拆分（用户会追问「润达池和晨越池各多少」；数据现成，别让它答"没有这项"）
    pool_line = ""
    try:
        led_m = _clip_ledger(_ledger_for_scope("main"), _vis)
        m_n = len(led_m.contracts)
        l_n = len(led.contracts) - m_n
        m_od, _, _, _ = _scan(led_m)
        pool_line = (f"- {_pool_label('ledger')}：{l_n} 份（逾期 {od_cnt - m_od} 份）\n"
                     f"- {_pool_label('main')}：{m_n} 份（逾期 {m_od} 份）\n")
    except Exception as e:
        ACL.exc("_chat_ledger_stats", e)

    # 逾期 TOP5（用户常问「列出逾期合同 / 金额最高的是哪几份」；
    # 全量 71 行太长，只给前 5，并明确告诉它完整清单在台账页）
    top_line = ""
    if od_items:
        rows = [f"  {i}. {cid}｜{name[:22]}｜未付 {up:,.2f} 元"
                for i, (up, cid, name) in enumerate(od_items[:5], 1)]
        top_line = ("- 逾期未付 TOP5（按金额）：\n" + "\n".join(rows) + "\n"
                    f"  （全量 {od_cnt} 份请到「台账」页按逾期筛选查看）\n")

    red = sum(1 for a in al if a.get("severity") == 3)
    # —— 2026-11-13 用户口径「AI 拿到的数据不能是残缺版」——
    # ① 补金额合计：原来只有「逾期未付」，问合同总额只能答"没有这项数据"。
    # ② 补项目清单：让模型直接看到「有哪些项目」，而不是只有几个汇总数。
    #    上限 300 条 —— 1 万条时也是 300，token 不随数据量线性涨。
    _briefs_all = [contract_brief(led, cfg, c, today) for c in led.contracts]
    _amt_sum = _paid_sum = _unpaid_sum = Decimal("0")
    for _b in _briefs_all:
        try:
            _amt_sum += Decimal(str(_b.get("amount") or "0"))
            _paid_sum += Decimal(str(_b.get("paid_amount") or "0"))
            _unpaid_sum += Decimal(str(_b.get("unpaid") or "0"))
        except Exception as e:
            ACL.exc("_chat_ledger_stats", e)

    # —— 逾期分档 + 分片区（2026-11-25）——
    # 起因：问「逾期 300 天以上的项目有哪些」，模型答「共 14 份」，实际 **24 行**。
    # 让它去数 500 行清单是数不准的（长清单必然看漏），所以常用的计数口径由系统先算好，
    # 模型只引用。多算这几行的成本 ≈ 60 tokens，换来的是「有多少份」这类问题不再瞎猜。
    # 🚨 分组统计的唯一不变量（2026-11-25 边界修复）：
    #    **各组份数合计 = 逾期总数，各组金额合计 = 逾期总额**。任何一组都必须落档，
    #    超量的维度合并成「其他 N 项」并带合计，绝不静默丢行 —— 否则模型引用的是残缺
    #    统计，用户问「哪个片区欠最多」就漏掉没列出来的片区，而且系统自己不知道漏了。
    #    这条对数据增长同样成立：片区从 4 个涨到 40 个，份数/金额仍对得上。
    _BUCKETS = ((0, 30, "≤30 天"), (31, 90, "31–90 天"), (91, 180, "91–180 天"),
                (181, 365, "181–365 天"), (366, None, ">365 天"))   # None = 无上界，防极端值漏档
    _UNKNOWN_DAYS = "天数不详"
    _bst = {b[2]: [0, Decimal("0")] for b in _BUCKETS}
    _bst[_UNKNOWN_DAYS] = [0, Decimal("0")]      # 天数不详单列，不混进 ≤30 天当"刚逾期"
    _by_zone: dict = {}
    for _b in _briefs_all:
        if _b.get("overdue_status") != "逾期":
            continue
        _raw_days = str(_b.get("overdue_days_new") or "").strip()
        try:
            _dd = int(_raw_days) if _raw_days else None
        except Exception:
            _dd = None
        _up = Decimal(str(_b.get("unpaid") or "0"))
        if _dd is None or _dd < 0:
            _bst[_UNKNOWN_DAYS][0] += 1
            _bst[_UNKNOWN_DAYS][1] += _up
        else:
            for _lo, _hi, _lab in _BUCKETS:
                if _dd >= _lo and (_hi is None or _dd <= _hi):
                    _bst[_lab][0] += 1
                    _bst[_lab][1] += _up
                    break
        _z = str(_b.get("zone") or "").strip() or "未分片区"
        _v = _by_zone.setdefault(_z, [0, Decimal("0")])
        _v[0] += 1
        _v[1] += _up
    _bucket_line = "- 逾期天数分档（份数 / 未付金额）：" + "；".join(
        f"{_lab} {_n} 份 / {_amt:,.2f} 元" for _lab, (_n, _amt) in _bst.items()) + "\n"
    _zone_line = ""
    if _by_zone:
        # 🚨 长期口径（2026-11-25）：**统计行与明细清单是两类东西，限流规则不能共用**。
        #   明细清单行数 = 合同数（会上万），必须按规模降级 Top100（见下方 _FULL_LIMIT）；
        #   片区统计行数 = **片区数**（组织单元，几百顶天），一行约 20 tokens，
        #   100 个片区才 ~2000 tokens —— 全列给模型，它查表就能回答任何一个片区，
        #   不需要「先识别用户话里的片区名再去查」那套脆弱方案（别名/口语/项目名带片区字都会误判）。
        #   上限 200 只是防 `zone` 被写脏（每个合同一个不同值）时把 prompt 撑爆，正常业务碰不到。
        _ZONE_SOFT_LIMIT = 200
        _zs = sorted(_by_zone.items(), key=lambda kv: kv[1][1], reverse=True)
        _parts = [f"{_z} {_n} 份 / {_amt:,.2f} 元" for _z, (_n, _amt) in _zs[:_ZONE_SOFT_LIMIT]]
        if len(_zs) > _ZONE_SOFT_LIMIT:
            _rest = _zs[_ZONE_SOFT_LIMIT:]
            _rn = sum(v[0] for _, v in _rest)
            _ra = sum((v[1] for _, v in _rest), Decimal("0"))
            _parts.append(f"其他 {len(_rest)} 个片区合计 {_rn} 份 / {_ra:,.2f} 元"
                          f"（完整明细去「台账」页按片区筛选）")
        _zone_line = ("- 逾期按片区（按未付金额降序，共 " + str(len(_zs)) + " 个片区）："
                      + "；".join(_parts) + "\n")
    # —— 项目清单（2026-11-25 瘦身 + 规模阈值）——
    # 原来每行 6 个字段（编号｜名称｜合同额｜已收｜未付｜状态），262 行就吃掉 1.8 万 tokens
    # （实测 prompt_tokens=18,325）。省下的那 7 千 token 不是省在"少给数据"上，而是：
    #   ① 去掉「已收」—— 已收 = 合同额 − 未付，模型自己减得出来，重复给纯浪费；
    #   ② 名称截到 24 字（再长也是同一个项目名，前 24 字足够认人）；
    #   ③ 逾期天数只在真逾期时追加 —— 这是"该怎么推进"唯一缺的关键字段，加上才叫全量。
    #
    # 🚨 规模阈值（2026-11-25 实测后加的保险）：
    #   实测约 44 tokens/份（500 份 = 26,143 input tokens）；网关能吃到 23.8 万 tokens
    #   （238,213 一次过），所以**窗口不是瓶颈，钱和等待时间才是** —— 3000 份就是 15 万
    #   tokens/问、十几秒起步，而且清单越长模型越容易看漏。
    #   因此：≤800 份照旧全量（用户口径"读所有数据回答"）；>800 份自动降级成
    #   「汇总 + 未付金额 Top 100」，并在提示里说清"还有 N 份没列、要查请点名/给条件"。
    #   分条件注入（按逾期/片区/业主筛行）等真到那个量级再用真实提问习惯去调，现在不猜。
    _FULL_LIMIT = 800
    _TOP_N = 100
    _n_all = len(_briefs_all)
    if _n_all > _FULL_LIMIT:
        _pick = sorted(_briefs_all, key=lambda b: float(b.get("unpaid") or 0), reverse=True)[:_TOP_N]
        _scope_note = "按未付金额降序（全量太大，这里只给 Top %d）" % _TOP_N
    else:
        _pick = _briefs_all[:_TOP_N * 10]        # 兜底上限 1000，正常走不到
        _scope_note = "全部合同"
    _rows = []
    for _b in _pick:
        try:
            _row = ("  " + str(_b.get("contract_id") or "") + "｜"
                    + str(_b.get("name") or "")[:24] + "｜合同额 "
                    + f"{Decimal(str(_b.get('amount') or '0')):,.2f}｜未付 "
                    + f"{Decimal(str(_b.get('unpaid') or '0')):,.2f}｜"
                    + str(_b.get("overdue_status") or ""))
            _d = str(_b.get("overdue_days_new") or "").strip()
            if _d and _d != "0":
                _row += "｜逾期 " + _d + " 天"
            # 2026-11-25：源表金额格是文字（「中标下浮率：25 %」）时，amount 是 0.00 ——
            # 不告诉模型原文，它会把这类合同当成"合同额 0 元"去算比例、下结论。
            _t = str(_b.get("amount_type") or "").strip()
            if _t and _t not in ("固定", "暂定"):
                _row += "｜金额原文：" + _t[:20].replace("\n", " ")
            _rows.append(_row)
        except Exception as e:
            ACL.exc("_chat_ledger_stats", e)
    _proj_block = ""
    if _rows:
        _proj_block = (f"\n【你的项目清单（共 {_n_all} 条，均在你可见范围内；{_scope_note}；"
                       f"「已收」= 合同额 − 未付，未单列）】\n"
                       + "\n".join(_rows) + "\n")
        if _n_all > len(_pick):
            _proj_block += (f"【清单说明：这里只列出 {len(_pick)} 条，另有 {_n_all - len(_pick)} 条"
                            f"未列出。用户要查这些，让他给出项目名/编号/片区/状态范围，"
                            f"或直接去「台账」页筛选、导出 Excel；**不要凭这份清单回答「一共有多少份逾期」"
                            f"这类需要逐条数的结论** —— 总数看上面的汇总统计。】\n")
        else:
            _proj_block += ("【清单说明：以上即全部合同；明细（节点、逐笔回款、附件）"
                            "不在本清单里，用户说出项目名或编号时系统会自动另附切片】\n")
        # 2026-11-25 真登录实测踩坑：模型看到清单里编号成对出现，自行"去重"后告诉用户
        # 「实际 18 份、系统报 36 份是错的」。两池各存一份是设计，总数就是含重复的行数。
        _proj_block += (f"【两池口径：{_pool_label('ledger')}与{_pool_label('main')}各存一份同名台账，同一编号在清单里出现两次"
                        "是设计（重复导入已被清理）；上面的「合同总数」就是两池行数合计，与首页 KPI 同源。"
                        "**不要自行去重后另报「实际份数」，也不要说系统数多了**。"
                        "只有用户明确问「去重后有几个编号」才按不同编号数回答。】\n")
    return (f"【系统实时台账统计（{today.isoformat()}，由系统直接读取，可直接引用）】\n"
            f"- 合同总数：{len(led.contracts)} 份\n"
            f"- 合同额合计：{_amt_sum:,.2f} 元\n"
            f"- 已收合计：{_paid_sum:,.2f} 元\n"
            f"- 未收合计：{_unpaid_sum:,.2f} 元\n"
            f"{pool_line}"
            f"- 逾期合同：{od_cnt} 份（状态机口径，与首页 KPI 同源）\n"
            f"- 逾期未付金额：{od_amt:,.2f} 元\n"
            f"- 逾期预警：{od_warn} 份（未达逾期标准，只能提醒，不要当逾期催收）\n"
            f"{_bucket_line}"
            f"{_zone_line}"
            f"- 待办告警：{len(al)} 条（红色 {red} 条）\n"
            f"{top_line}"
            f"{_proj_block}")


# ================================================================ 配置
def load_cfg() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CFG))          # deep copy
    if CFG_FILE.exists():
        try:
            user = json.loads(CFG_FILE.read_text(encoding="utf-8"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as e:
            ACL.exc("load_cfg", e)
    # 环境变量兜底
    if not cfg["deepseek"]["api_key"] and os.environ.get("DEEPSEEK_API_KEY"):
        cfg["deepseek"]["api_key"] = os.environ["DEEPSEEK_API_KEY"]
    # 2026-11-25 一次性迁移：max_tokens 4096 → 8192。
    # 🚨 只改 DEFAULT_CFG 是不够的 —— save_cfg 会把**整份默认值**一起落盘，所以只要用户在
    #    设置页点过一次保存，config.json 里就明明白白写着 "max_tokens": 4096（本地和线上都是）。
    #    这里只搬"恰好等于旧默认 4096 且没搬过"的配置；搬过打标记，
    #    之后用户在设置页主动改回 4096 不会被再覆盖。
    _ds = cfg.setdefault("deepseek", {})
    if str(_ds.get("max_tokens")) == "4096" and not _ds.get("maxtok_migrated"):
        _ds["max_tokens"] = 8192
        _ds["maxtok_migrated"] = "1"
    # 我方信息：2026-11-26 起按账号存名单（app.companies[user_id]），档位概念已废。
    # 老配置里那几个全局字段（company_preset / company_name / custom_company_name /
    # contact / phone）**读到就丢掉**：留着只会被下一次落盘原样写回，变成一串没人读的僵尸键。
    # 不迁移旧全局值 —— 没人知道那条记录当初是哪个账号填的，猜错就是张三的名义写进李四的函。
    app = cfg.setdefault("app", {})
    app.setdefault("companies", {})
    for _dead in ("company_preset", "company_name", "custom_company_name", "contact", "phone"):
        app.pop(_dead, None)
    return cfg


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


def _normalize_base(base: str) -> str:
    """把 base_url 规整为「主机 + /v1」形式，容忍用户误填完整接口路径。

    常见误填：https://tokenhub.tencentmaas.com/v1/chat/completions
              → https://tokenhub.tencentmaas.com/v1
    （否则再拼一次 /chat/completions 会得到 .../chat/completions/chat/completions → 404）
    """
    b = (base or "").strip().rstrip("/")
    if not b:
        return "https://api.deepseek.com"
    for suffix in ("/chat/completions", "/completions"):
        if b.endswith(suffix):
            b = b[: -len(suffix)]
            break
    b = b.rstrip("/")
    return b


# ================================================================ DeepSeek
def _ds_http_error_text(status: int, raw: str, endpoint: str, base: str) -> str:
    """把网关的 HTTP 错误翻成**能照着做**的中文提示（2026-10-22）。

    用户原话：「密钥我已经配置了但是还是没用」——原来只回 `HTTP 401 {原始JSON}`，
    用户看不出是密钥问题、套餐问题还是模型没开通。这里按网关错误码给结论 + 下一步。
    `raw` 是网关响应体原文（保留在末尾，便于排查时复制给服务商）。"""
    code = ""
    msg = ""
    try:
        err = (json.loads(raw).get("error") or {})
        code = str(err.get("code") or "")
        msg = str(err.get("message_zh") or err.get("message") or "")
    except Exception as e:
        ACL.exc("_ds_http_error_text", e)

    # 腾讯云 TokenHub / 通用 OpenAI 兼容网关的错误码
    if status == 401 and code == "401002":
        head = ("API Key 被网关拒绝（401002 签名校验失败）。**这个错误有四种常见成因**，"
                "按顺序核对：① Key 少字符/多空格（尾部长串最容易漏一位）；"
                "② **通道选错**——TokenPlan 企业专业版的 Key（`sk-tp-…`）必须走 "
                "`/plan/v3`，填 `/v1` 会一律 401002；③ Key 与站点点不匹配"
                "（广州 `tokenhub.tencentmaas.com` 与新加坡 `tokenhub-intl.tencentmaas.com` 互相独立）；"
                "④ Key 被禁用/过期/重建过。")
        todo = ("TokenPlan 企业专业版请填：Base URL = https://tokenhub.tencentmaas.com/plan/v3 、"
                "模型 = deepseek/deepseek-flash 。"
                "确认 Key 状态可到 https://console.cloud.tencent.com/tokenhub/apikey ；"
                "或用 DeepSeek 官方兜底：https://api.deepseek.com + deepseek-chat + 官方 Key。")
    elif status == 403 and code == "403002":
        head = "鉴权已通过，但**这个模型不在你当前套餐/授权范围内**（403002）。"
        todo = ("把「模型」换成套餐里有的 ID。实测 TokenPlan 企业专业版可用："
                "deepseek/deepseek-flash 、deepseek/deepseek-v4-pro 、deepseek-v4-pro-202606 、"
                "deepseek/deepseek-v4-flash-vision-exp（deepseek-chat / deepseek-v4.1-flash "
                "在按量通道才可用）。")
    elif status == 401 and code == "401001":
        head = "请求里没有带上 API Key（401001）。"
        todo = "到设置页「云端模型」把 API Key 填上并点「保存全部设置」。"
    elif status == 401:
        head = "API Key 鉴权失败（401）。"
        todo = ("核对 Key 是否复制完整（不要带空格/换行）、是否已过期；"
                "并确认 Base URL 与 Key 的签发方配套（DeepSeek 官方 Key 只能配 api.deepseek.com）。")
    elif status == 403:
        head = "鉴权通过但**没有该模型的调用权限**（403）。"
        todo = ("常见原因：Key 未授权该模型 / 套餐不含该模型 / 账号被限制。"
                "到控制台给这个 Key 授权对应模型，或把「模型」改成已开通的名字。")
    elif status == 402:
        head = "账号额度不足（402）。"
        todo = "到服务商控制台充值或换套餐。"
    elif status == 404:
        head = f"接口地址不存在（404）：{endpoint}"
        todo = ("Base URL 只填到协议层级即可：TokenPlan 企业版 = https://tokenhub.tencentmaas.com/plan/v3 、"
                "TokenHub 按量 = https://tokenhub.tencentmaas.com/v1 、"
                "DeepSeek 官方 = https://api.deepseek.com 。系统会自己拼 /chat/completions。")
    elif status == 429:
        head = "触发限流（429）。"
        todo = "稍后重试，或降低并发/请求频率。"
    elif status >= 500:
        head = f"服务商侧错误（{status}）。"
        todo = "稍后重试；持续失败请把下面的原文反馈给服务商。"
    else:
        head = f"HTTP {status}"
        todo = "请核对 Base URL、模型名与 Key 三者是否配套。"

    tail = f"（当前 Base URL：{base}）"
    detail = f"  网关原文：{raw[:300]}" if raw.strip() else ""
    return f"{head}\n{todo}{tail}{detail}"


def _ds_max_tokens(cfg: dict) -> int:
    """输出预算（正文 + 思考共用一个池子）。夹到 [512, 32768]。

    2026-11-25：默认 4096 改成 8192。实测网关接受 max_tokens 到 65536 不报错，
    所以上限卡在 32768 只是防手滑（填一百万也照发就是事故），不是网关限制。
    """
    try:
        n = int(cfg["deepseek"].get("max_tokens") or 8192)
    except Exception:
        n = 8192
    return max(512, min(n, 32768))


def _ds_post(payload: dict, key: str, endpoint: str, base: str) -> dict:
    """一次 HTTP 调用，只负责发与收；业务判定交给 ds_chat。"""
    req = urllib.request.Request(endpoint, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_ai_int("timeout", 180, 30, 600)) as resp:
            return {"ok": True, "data": json.loads(resp.read().decode("utf-8"))}
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception as e:
            ACL.exc("_ds_post", e)
        return {"ok": False, "status": e.code,
                "error": _ds_http_error_text(e.code, raw, endpoint, base)}
    except Exception as e:
        # 2026-11-25：超时/连不上都要说人话。实测网关偶发卡住 180 秒（同题重跑 10.9s 正常），
        # 原来直接把 "TimeoutError: The read operation timed out" 甩给业务人员。
        if isinstance(e, (TimeoutError, socket.timeout)):
            return {"ok": False, "error": "模型响应超时（180 秒没返回）。多半是服务商侧拥堵，"
                                          "点气泡下面的「重试一次」通常就好。"}
        if isinstance(e, urllib.error.URLError):
            return {"ok": False, "error": f"连不上模型网关（{e.reason}）。"
                                          f"检查服务器出网、或设置页的 Base URL 是否填错。"}
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _ds_read(data: dict) -> dict:
    """从响应里取正文/思考/结束原因。"""
    usage = data.get("usage") or {}
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message", {}) or {}
    content = THINK_RE.sub("", (msg.get("content") or "")).strip()
    content = _strip_tool_leak(content)      # 2026-10-23：截掉模型自编的 bash/DSML 工具调用标签
    return {"content": content,
            "reasoning": msg.get("reasoning_content") or "",
            "finish": choice.get("finish_reason") or "",
            "tokens_in": usage.get("prompt_tokens", 0),
            "tokens_out": usage.get("completion_tokens", 0),
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)}


def ds_chat(messages: list[dict], *, long_output: bool = True,
            max_tokens: int | None = None, probe: bool = False,
            think: bool | None = None) -> dict:
    """云端模型调用（OpenAI 兼容协议）。

    base_url 兼容 DeepSeek 官方（https://api.deepseek.com）与腾讯云 TokenHub
    （https://tokenhub.tencentmaas.com/v1）等 OpenAI 兼容网关；填了完整接口路径会自动纠正。
    返回 {ok, content, latency_ms, tokens, truncated, error}。

    🚨 2026-11-25 用户报「AI 正文为空」后重定三条口径（实测依据在 临时/7a/）：
      ① 默认**关思考**（`thinking={"type":"disabled"}`）。推理模型的思考与正文共用
         max_tokens，复杂问题下思考能把 4096 全吃光、正文 0 字（实测 reasoning=4096）。
         同题关思考：6.4s 出完整答案、数字与台账一致；开思考 27s 还是空。
         关思考是网关参数级生效（实测 reasoning_tokens 归零），不是"提示词让它想少点"。
      ② 正文为空且 finish=length 时**自动重试一次**（强制关思考 + 双倍预算，封顶 16384）。
         单次失败不能让用户白问一遍 —— 用户已经把问题打完发出来了。
      ③ 正文非空但被截断（finish=length）不再静默当成功：返回 `truncated=True`，
         前端挂一条提示。**没截断的答案和被截断的答案长得一样**，这是最坑的一种。

    probe=True 为「健康探活」模式：只判定通道是否可达，不把「推理模型正文为空」
    判成故障（探活用极小 max_tokens，思维链必然吃光预算，正文空属正常），
    且不写审计日志（探活不是业务调用，避免虚增调用计数）。
    `long_output` 已无实际作用（保留仅为兼容老调用方）。
    """
    cfg = load_cfg()
    key = cfg["deepseek"]["api_key"]
    if not key:
        return {"ok": False, "error": "未配置 API Key（设置页填写或设环境变量 DEEPSEEK_API_KEY）"}
    base = _normalize_base(cfg["deepseek"]["base_url"])
    endpoint = base + "/chat/completions"
    budget = int(max_tokens or _ds_max_tokens(cfg))
    if think is None:
        think = bool(cfg["deepseek"].get("thinking") or False)
    payload = {"model": cfg["deepseek"]["model"] or "deepseek-chat",
               "messages": messages, "stream": False,
               "temperature": cfg["deepseek"]["temperature"],
               "max_tokens": budget}
    if not think:
        payload["thinking"] = {"type": "disabled"}

    t0 = time.time()
    got = _ds_post(payload, key, endpoint, base)
    if not got["ok"]:
        return {"ok": False, "error": got["error"]}
    res = _ds_read(got["data"])

    # —— 兜底重试：空正文且被截断 → 强制关思考 + 加倍预算，只重试一次 ——
    if not res["content"] and not probe and res["finish"] == "length":
        retry = dict(payload)
        retry["thinking"] = {"type": "disabled"}
        retry["max_tokens"] = min(max(budget * 2, 8192), 16384)
        got2 = _ds_post(retry, key, endpoint, base)
        if got2["ok"]:
            res2 = _ds_read(got2["data"])
            if res2["content"]:
                res2["note"] = "首次因思考占满长度预算失败，已自动关思考重答一次"
                res2["retried"] = True
                res2["latency_ms"] = int((time.time() - t0) * 1000)
                res2["provider"] = "deepseek_cloud"
                res2["ok"] = True
                res2["truncated"] = res2["finish"] == "length"
                return res2

    if not res["content"] and not probe:
        detail = (res["reasoning"] or "")[:80]
        if res["finish"] == "length":
            return {"ok": False, "tokens_in": res["tokens_in"], "tokens_out": res["tokens_out"],
                    "error": "这次问题太复杂，模型把输出长度全用在推演上了，没能给出正文；"
                             "已自动重试一次仍未成功。建议拆成两步问：先问「有哪些」，再问「怎么推进」。"
                             f"（技术细节：finish=length，reasoning_tokens={res['reasoning_tokens']}，"
                             f"max_tokens={budget}）"}
        if detail:
            return {"ok": False, "tokens_in": res["tokens_in"], "tokens_out": res["tokens_out"],
                    "error": "模型只输出了思考过程、没有给出正文。请再点一次发送，"
                             "或把问题说得更具体（比如点名某个项目）。"}
        return {"ok": False, "tokens_in": res["tokens_in"], "tokens_out": res["tokens_out"],
                "error": "模型返回了空内容（可能被网关拦截或超时）。请再试一次。"}

    out = {"ok": True, "content": res["content"],
           "latency_ms": int((time.time() - t0) * 1000),
           "tokens_in": res["tokens_in"],
           "tokens_out": res["tokens_out"],
           "truncated": res["finish"] == "length",
           "provider": "deepseek_cloud"}
    if probe and not res["content"]:
        out["note"] = "通道可达；正文为空（推理模型思维链占满探活预算），不影响实际起草"
    if probe:
        return out          # 探活不写审计，避免虚增调用次数
    # 审计由 api_chat 统一写，此处不再写（避免一次对话重复计两条）。
    return out


def ds_ping() -> dict:
    """连接测试 / 健康探活：只判定通道是否可达。

    探活用极小 max_tokens 省 token；推理模型的思维链会占满这点预算，
    正文必然为空 —— 这是探活的正常现象，不能当作故障（probe=True）。
    """
    cfg = load_cfg()
    if not cfg["deepseek"]["api_key"]:
        return {"ok": False, "error": "未配置 API Key"}
    r = ds_chat([{"role": "user", "content": "hi"}], max_tokens=4, probe=True)
    if r["ok"]:
        return {"ok": True, "latency_ms": r["latency_ms"],
                "model": cfg["deepseek"]["model"],
                "note": r.get("note", "")}
    return r


# ================================================================ WorkBuddy 自定义连接器（v1.1）
def wb_chat(messages: list[dict], *, max_tokens: int | None = None, probe: bool = False) -> dict:
    """WorkBuddy 平台自定义连接器：OpenAI 兼容 chat 协议适配（设计 v2 §4.7 CHAT_PLATFORM）。

    连接器三要素全部来自设置页（runtime/config.json → cfg["workbuddy"]）：
      - endpoint：宿主平台开放的对话入口 URL（可编程入口，未知区8 的自动化路径）
      - api_key：宿主签发的访问凭证（auth_style=bearer 走 Authorization 头）
      - model：平台模型名（留空则透传默认）
    内容按原文发送（2026-10-16 起不再做脱敏/分级：见 文档/系统现状与接续.md（10-16 口径））。
    失败不抛异常，返回 {ok: False, error}，由调用方决定降级链。

    probe=True 时（设置页「测试连接」）不写审计，避免虚增调用次数（与 ds_chat 口径一致）。
    """
    cfg = load_cfg()
    wb = cfg.get("workbuddy", {})
    if not wb.get("enabled", False):
        return {"ok": False, "error": "WorkBuddy 连接器未启用（设置页开启）"}
    endpoint = (wb.get("endpoint") or "").strip()
    if not endpoint:
        return {"ok": False, "error": "WorkBuddy 连接器未配置端点 URL"}
    url = endpoint if endpoint.endswith("/chat/completions") else endpoint.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if wb.get("api_key"):
        if wb.get("auth_style") == "api_key_header":
            headers["X-Api-Key"] = wb["api_key"]      # 部分宿主网关用自定义头
        else:
            headers["Authorization"] = "Bearer " + wb["api_key"]
    payload = {"messages": messages, "stream": False}
    if wb.get("model"):
        payload["model"] = wb["model"]
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    t0 = time.time()
    try:
        try:
            _wb_to = int((load_cfg().get("workbuddy") or {}).get("timeout", 180))
        except Exception:
            _wb_to = 180
        with urllib.request.urlopen(req, timeout=max(30, min(_wb_to, 600))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception as e:
            ACL.exc("wb_chat", e)
        return {"ok": False, "error": f"HTTP {e.code} {body}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    # 响应体兼容 OpenAI choices 结构；同时容错 {content: ...} / {reply: ...} 简式
    content = ""
    try:
        content = THINK_RE.sub("", (data.get("choices") or [{}])[0]
                               .get("message", {}).get("content", "")).strip()
    except Exception as e:
        ACL.exc("wb_chat", e)
    if not content:
        content = str(data.get("content") or data.get("reply") or "").strip()
    content = _strip_tool_leak(content)      # 2026-10-23：同上，WorkBuddy 通道也要兜底
    out = {"ok": True, "content": content,
           "latency_ms": int((time.time() - t0) * 1000),
           "tokens_in": (data.get("usage") or {}).get("prompt_tokens", 0),
           "tokens_out": (data.get("usage") or {}).get("completion_tokens", 0),
           "provider": "workbuddy"}
    if probe:
        return out          # 测试连接不写审计（审计统一由 api_chat 写）
    return out


def wb_ping() -> dict:
    """WorkBuddy 连接器连通性测试（设置页「测试连接」）。"""
    cfg = load_cfg()
    wb = cfg.get("workbuddy", {})
    if not wb.get("enabled", False):
        return {"ok": False, "error": "连接器未启用"}
    if not (wb.get("endpoint") or "").strip():
        return {"ok": False, "error": "未配置端点 URL"}
    r = wb_chat([{"role": "user", "content": "hi"}], max_tokens=4, probe=True)
    if r["ok"]:
        return {"ok": True, "latency_ms": r["latency_ms"],
                "model": wb.get("model") or "default"}
    return r


def wb_probe_status() -> dict:
    """WorkBuddy 健康快照（不消耗 token：仅判断配置与端点可达性）。"""
    wb = load_cfg().get("workbuddy", {})
    if not wb.get("enabled", False):
        return {"status": "DISABLED", "latency_ms": None, "error": "未启用（自定义连接器）"}
    endpoint = (wb.get("endpoint") or "").strip()
    if not endpoint:
        return {"status": "NO_ENDPOINT", "latency_ms": None, "error": "未配置端点"}
    url = endpoint if endpoint.endswith("/chat/completions") else endpoint.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"},
                                 method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=3):
            pass
        return {"status": "UP", "latency_ms": int((time.time() - t0) * 1000)}
    except urllib.error.HTTPError as e:
        # 400/401/405 = 端点活着但拒绝空请求，视为可达
        if e.code in (400, 401, 403, 404, 405):
            return {"status": "UP", "latency_ms": None}
        return {"status": "DOWN", "latency_ms": None, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"status": "DOWN", "latency_ms": None, "error": type(e).__name__}


def audit_log(task_kind: str, provider: str, result: dict, *, reason: str) -> None:
    """写一条调用审计：谁在什么时候调了哪个通道、用了多少 token、本次什么情况。

    ⚠️ 2026-10-16 用户口径（自建云服务器运维）：脱敏 / 数据分级路由 / S3 拦截已整体删除，
    审计记录里不再有 data_class / blocked_external_s3 / queued / sanitize_enabled /
    sensitive_hit 这些安全字段 —— 只留运维要看的那几个。
    （历史上写过的老记录里仍带这些字段，读的时候不认即可，见 api_audit。）
    """
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "task_kind": task_kind,
           "provider": provider,
           "tokens_in": result.get("tokens_in", 0),
           "tokens_out": result.get("tokens_out", 0),
           "ok": bool(result.get("ok", True)),
           "reason": reason}
    # 2026-11-25：失败也要留痕。原来只在成功时写，线上「AI 报错」事后查不到任何记录，
    # 只能靠用户截图（实测 docker logs 近 72h 零命中）。错误原文截 300 字够定位。
    if not result.get("ok", True):
        rec["error"] = str(result.get("error") or "")[:300]
    p = ROOT / "备份" / "router_audit.jsonl"
    try:
        p.parent.mkdir(exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        ACL.exc("audit_log", e)


# ================================================================ 业务计算
def _load_all():
    """读配置 + 台账。

    ⚠️ 2026-10-15 全量自检补：台账文件缺失时**先补空头文件**再读 —— 原来只有「一键导入」
    会补，于是全新安装（或像这次把测试数据清空还原纯净 app）后每个读接口都 500
    （`LedgerError: missing_file`），页面全白。"""
    cfg = config_loader.load_config(ROOT)
    _ensure_ledger_files()
    led = L.load_ledger()
    return cfg, led


# ================================================================ 双池统计口径（2026-10-20）
# 用户拍板：两个池（润达池 / 晨越池）字段结构完全一致；首页 KPI / 驾驶舱 / 巡检统计
# 默认「合算」= 两池合并，可切「台账」/「主表」单独看。scope 三态：all / ledger / main。
SCOPE_ALL = "all"
SCOPE_LEDGER = "ledger"
SCOPE_MAIN = "main"


def _norm_scope(scope) -> str:
    s = str(scope or "").strip() or SCOPE_ALL
    return s if s in (SCOPE_ALL, SCOPE_LEDGER, SCOPE_MAIN) else SCOPE_ALL


# 2026-11-16：两池合并规则收敛到 `ledger.merge_ledgers()`（patrol 里那份同名实现已改为引用它）。
_merge_ledgers = L.merge_ledgers


def _ledger_for_scope(scope: str) -> "L.Ledger":
    """按统计口径取台账：`all` 合算（两池合并）/ `ledger` 润达池 / `main` 晨越池。

    晨越池为空或缺表时合并退化为只润达池 —— 不因第二池缺失把整站读接口打崩。"""
    s = _norm_scope(scope)
    if s == SCOPE_LEDGER:
        _ensure_ledger_files()
        return L.load_ledger()
    if s == SCOPE_MAIN:
        return _load_pool()
    _ensure_ledger_files()
    led = L.load_ledger()
    try:
        pool = _load_pool()
    except Exception:
        pool = L.Ledger()
    return _merge_ledgers(led, pool)


def _interest_of(led, c, today: date, cfg: dict) -> tuple[Decimal, list[dict]]:
    """一份合同各节点的利息与节点明细。

    2026-11-26：入参从「编号」改成**合同对象** —— 两池同编号时按编号取会拿到另一份合同，
    利息跟着串。计算只用 `effective_nodes`（拆过明细的合同不再把「合同款」汇总节点算一遍），
    但明细行仍返回**全部节点**（前端自己按 visibleNodes 过滤），保持接口结构不变。
    """
    icfg = cfg.get("interest", {})
    cid = getattr(c, "contract_id", "")
    try:
        _ref = int(getattr(c, "id", 0) or 0)
    except (TypeError, ValueError):
        _ref = 0
    all_nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(cid)
    counted = led.effective_nodes(c)
    # 用 node_id 判「这个节点算不算数」——不能用对象相等，dataclass 同字段会被判成同一个
    counted_ids = {getattr(n, "node_id", "") for n in counted}
    total = Decimal("0")
    rows = []
    for n in all_nodes:
        it = Decimal("0")
        od = 0
        eff_due = L.resolve_due_date(n, c)           # 无应付日时按项目进度兜底（已竣工→竣工日）
        overdue = L.node_is_overdue(n, c, today)
        if overdue and getattr(n, "node_id", "") in counted_ids:
            od = L.node_overdue_days(n, c, today)
            if eff_due is not None:
                it = compute_overdue_interest(n.unpaid, eff_due, today,
                                              rule_from_config(icfg, c))
            total += it
        rows.append({"node_id": n.node_id, "desc": n.desc,
                     "amount": str(n.amount),
                     "due_date": n.due_date.isoformat() if n.due_date else "",
                     "effective_due": eff_due.isoformat() if eff_due else "",
                     "status": L.derive_node_status(eff_due, n.amount, n.paid_amount, today,
                                                    progress=getattr(c, "progress", "")),
                     "paid": str(n.paid_amount), "unpaid": str(n.unpaid),
                     "overdue": overdue, "overdue_days": od, "interest": str(it),
                     "progress": getattr(c, "progress", "")})
    return total, rows


def _extra_with_computed(c, nodes, unpaid=None) -> dict:
    """源表动态列的**计算覆盖层**：这几列不取源表原值，改由系统统一算法给出。

    2026-11-06 用户口径（原话）：
      「首先你要确认他们的数据来源是一样的，都是一个模块被映射过去的，
        一旦有一个节点改动，其他地方显示的数据肯定也是改动过的数据，
        因为他们本就是一体的，只不过显示的方式不一样。」

    所以要覆盖的只有两类，都是「节点一动就必须变」的派生值：

      ① 最近开票   = 该合同所有节点开票日的最大值（节点一个日期都没有时保留源表原值）
      ② 未收款类   = contract_brief 算出的 unpaid（晨越合同金额 − 已收）

    源表这两列本身是导入时的历史公式产物（实测 261 条里 209 条「未收款」写的是 0，
    而实际欠 52,852.15），照抄原值就会和「工作台／队列／催收函」显示的数字打架。

    其余列一律原样透传 —— 「列＝源表表头、导入什么样显示什么样」是硬规则。
    """
    extra = {k: v for k, v in (getattr(c, "extra", None) or {}).items()}

    # ① 最近开票：取节点日期最大值
    # 业务方 2026-11-09 说「最近开票时间」这一列晚点会加进来 —— 提前把几种叫法都认上，
    # 表加列后不用再改代码（找不到就保持源表原值，不会误覆盖）。
    # 2026-11-24：改用 `c.col()` —— 库 id 跟着合同对象走，不再"全库首个命中"
    # （跨库同名列曾把未收款写进主表池的「其他附件」列，见 L.ext_col_map）。
    key = (c.col("最近开票") or c.col("最近开票时间")
           or c.col("最后开票时间") or c.col("最近开票日期"))
    if key and key in extra:
        dates = []
        for n in (nodes or []):
            d = getattr(n, "due_date", None)
            if d:
                try:
                    dates.append(d.isoformat()[:10])
                except Exception as e:
                    ACL.exc("_extra_with_computed", e)
        if dates:
            extra[key] = max(dates)

    # ② 未收款：统一成系统算的 unpaid（只有这一个口径，不再分「合同额/实际额」两套）
    if unpaid is not None:
        _uv = f"{Decimal(str(unpaid)):.2f}"
        for hdr in ("未收款", "未收款金额（依据实际投资额）", "未收款金额（依据合同额）",
                    "未收款合计（按计费基数）"):
            k = c.col(hdr)
            if k and k in extra:
                extra[k] = _uv
    return extra


def _invoice_count_display(c, nodes) -> str:
    """开票笔数 = 源表值 + 界面新增（manual）节点数。

    2026-11-04 用户口径：「创建一个节点就同步那个项目的开票次数 +1」。
    · 导入时自动生成的汇总「合同款」不算（它代表整份合同，不是某一笔开票）；
    · 删除节点后这里现算会自然减回去，不需要额外回滚；
    · 源表值不是数字时原样返回，不擅自改写。
    """
    manual = sum(1 for n in (nodes or [])
                 if str(getattr(n, "source", "") or "").strip() == "manual")
    raw = str(getattr(c, "invoice_count", "") or "").strip()
    if not raw:
        return str(manual) if manual else ""
    try:
        base = int(float(raw))
    except Exception:
        return raw
    return str(base + manual)


_STD_OF_HDR_CACHE: dict[tuple, str] = {}
# 2026-11-24：`_EXT_KEY_CACHE` 已删 —— 取列 key 统一走 `L.ext_col_map(lib_id)`（按库缓存）。


# 2026-11-24：「表头名 → 动态列 key」只有**一个**入口：`Contract.col(header)`（库 id 跟着对象走）。
# 原来这里有个 `_ext_key_of_header(header, lib_id=None)`，默认"全库首个命中"——跨库同名列
# 会解析到别的库的 xN（主表池 250 份合同的未收款实测被写进「其他附件」列）。函数已删，
# 实现落在 `ledger.ext_col_map(lib_id)`；确实没有库上下文的导入预演显式传 `0`。


def _std_of_header(header: str) -> str:
    """按**源表表头原名**反查它被映射成了哪个标准列（如「规范状态」→ `progress`）。

    2026-11-20 事故：1.2.123 把「规范状态」加进 progress 别名后，这一列不再落进
    extra（x31），而逾期状态机仍用 `_contract_field(c, "规范状态")` 去 extra 里找 →
    永远读到空 → 全部合同被判「待审核」→ 首页逾期 0 份、逾期金额 0.00。
    「表格是什么样，导入就是什么样」不变，但读的地方必须知道它已经升级成标准列了。

    ⚠️ 2026-11-23：快照查不到时，再用**别名规则现算**（`_map_columns`）兜底。
    这样无论这列是不是在本次导入的表头里、快照有没有被覆盖，升级过的列都认得出。
    规则表是权威，快照只是加速。
    """
    ck = ("std", header)
    if ck in _STD_OF_HDR_CACHE:
        return _STD_OF_HDR_CACHE[ck]
    std = ""
    try:
        if _header_map_in_db():
            import repo_db
            # 2026-11-27：库已下线，同一个表头在池之间的映射顺序不再有库里那一层
            got = repo_db.db.rows(
                "SELECT std FROM header_map WHERE raw=%s AND std IS NOT NULL "
                "ORDER BY company_id, pool_key, idx LIMIT 1", (header,))
            std = str(got[0]["std"]) if got else ""
        else:
            for d in L.lib_dirs(_pool_dir("ledger")) + L.lib_dirs(_pool_dir("main")):
                f = d / "_header_map.json"
                if not f.exists():
                    continue
                hm = json.loads(f.read_text(encoding="utf-8"))
                for h in (hm.get("raw_headers") or []):
                    if (str(h.get("std") or "").strip()
                            and str(h.get("raw") or "").strip() == header):
                        std = str(h["std"]).strip()
                        break
                if std:
                    break
    except Exception:
        std = ""
    if not std:
        try:
            _m = _map_columns([header])
            std = _m[0][1] if _m else ""
        except Exception:
            std = ""
    _STD_OF_HDR_CACHE[ck] = std
    return std


def _contract_field(c, header: str) -> str:
    """取源表某一列的原文（用于「规范状态」这类字段）。

    先看这一列是不是已经映射成标准列（读字段），再退回 extra 里的动态列（读 xN）。
    只读而不改数据：两种存放方式并存时以标准列为准，因为那是本次导入的意图。
    """
    std = _std_of_header(header)
    if std and hasattr(c, std):
        v = str(getattr(c, std) or "").strip()
        if v:
            return v
    k = c.col(header)
    if not k:
        return ""
    return str((getattr(c, "extra", None) or {}).get(k) or "").strip()


def _add_years(d, years: int):
    """按**自然年**加年：2021-12-07 + 2 年 = 2023-12-07。

    2026-11-09 用户口径：「直接在逾期时间+两年再算不就好了，2026 的两年不就是 2028 的
    同一天；采用固定天数每过四年就少一天，从闰年开始逾期就少两天。」

    所以不能用 730 天：
      · 跨 1 个闰年  → 固定 730 天会比自然年早 1 天
      · 跨 2 个闰年  → 早 2 天
    2 月 29 日起算的，目标年没有 2/29 → 落到 2/28（与诉讼时效那条口径一致）。
    """
    try:
        return d.replace(year=d.year + years)
    except ValueError:                      # 2 月 29 日 → 目标年无 2/29
        return d.replace(year=d.year + years, day=28)


def _retention_amount(nodes) -> Decimal:
    """质保金金额 = 名称含「质保金」的节点金额合计（2026-11-05 用户口径）。

    系统没有独立的质保金字段，来源就是节点；这里现算，避免和节点脱节。
    """
    return sum((n.amount for n in (nodes or []) if "质保金" in str(n.desc or "")),
               Decimal("0"))


def _overdue_status(c, nodes, unpaid: Decimal, base: Decimal, today):
    """按用户 2026-11-05 口径判「逾期状态」，返回 (状态, 说明, 逾期天数)。

    用户原话（微信，2026-11-05）：
      第一条  有竣工报告、两年内、已付 90% 的；没有竣工报告但已付超 90% 的 → 正常履约
      第二条  超过两年但未付 <10% → 质保金延期，按「竣工报告时间 + 2 年」算逾期时间
      第三条  实质已完工 / 已完工，不满两年但未付 >10% → 项目进度款逾期；
              有竣工报告按竣工报告时间算，没有的话时间空着、只标记状态

    判定顺序（顺序即优先级，先命中先返回）：

      ① 待审核        规范状态是 `/` —— 不判，等人工归类
      ② 已收清        未付 ≤ 0 —— 不管几年都不算逾期
      ③ 逾期          满两年 且 未付 > 10%（已付不足 90%）
      ④ 质保金延期    满两年 且 未付 ≤ 10%（剩下的就是质保金那部分）
      ⑤ 逾期预警      不满两年（或没有竣工报告）且状态含「实质已完工/已完工」且未付 > 10%
                      —— 性质是进度款逾期；天数有竣工报告才填，没有留空
      ⑥ 正常履约      其余

    「两年」一律以 **竣工验收日 + 2 年（自然年）** 为应付清之日；逾期天数从这一天起算。
    2026-11-09 起：固定 730 天改为自然年 —— 用户原话「2026 的两年不就是 2028 的同一天」，
    固定天数每跨一个闰年就少算 1 天。

    质保金条件（质保金 < 合同额 5% + 满两年 → 逾期）**已启用**，但只在合同真的
    有质保金节点（名称含「质保金」）时生效；一份都没有视为「未约定」，不参与判定。
    """
    gh = _contract_field(c, "规范状态")
    if not gh or gh.strip() in ("/", "／"):
        return "待审核", "规范状态为 /，需人工归类", None

    if unpaid <= 0:
        return "正常履约", "已收清", None

    acc = getattr(c, "acceptance_date", None)
    paid_off = base > 0 and unpaid <= base * Decimal("0.1")   # 未付 ≤10% 即「已付 ≥90%」

    # 有没有满两年（没有竣工报告就无从判断，按 null 处理）
    over_days = None
    if acc is not None:
        try:
            due = _add_years(acc, 2)          # 自然年：竣工日 + 2 年的同一天
            over_days = (today - due).days
        except Exception:
            over_days = None

    if over_days is not None and over_days > 0:          # ③④⑤ 满两年
        # 2026-11-09 用户口径：「质保金没达总金额的 5% 且超过两年也算逾期」——已启用。
        # 但只对**真的约定了质保金**的合同生效：
        #   质保金金额取「节点名称含质保金」的合计；一份都没有 → 视为未约定，这条不适用。
        # 否则 252 条全都没有质保金节点，0 < 5% 恒成立，会把钱已收完的也判成逾期。
        ret = _retention_amount(nodes)
        if ret > 0 and base > 0 and ret < base * Decimal("0.05"):
            return ("逾期",
                    f"满两年，质保金 {ret:.2f} 不足合同额 5%（应留 {base * Decimal('0.05'):.2f}）",
                    over_days)
        if paid_off:
            return "质保金延期", f"满两年仍余 {unpaid:.2f}（未付 ≤10%，按质保金延期）", over_days
        return "逾期", f"满两年，未付 {unpaid:.2f} 超过合同额 10%", over_days

    # ⑤ 不满两年（或没有竣工报告）：进度款逾期 —— 只认「实质已完工 / 已完工」
    if ("实质已完工" in gh or "已完工" in gh) and not paid_off:
        if acc is not None:
            try:
                return ("逾期预警",
                        f"{gh}，进度款逾期（未付 {unpaid:.2f}，未满两年）",
                        (today - acc).days)
            except Exception as e:
                ACL.exc("_overdue_status", e)
        return ("逾期预警",
                f"{gh}，进度款逾期（未付 {unpaid:.2f}，无竣工报告、天数不详）", None)

    # ⑤-2 2026-11-09 用户口径（选 B）：规范状态「已完结」但**仍有欠款** → 逾期预警。
    # 「已完结」按业务含义应当钱已收完；还有未收说明没真正结清，只标状态提醒人工处理，
    # 不并入「逾期」—— 这类多数没有竣工验收日，证不了满两年，强行算逾期不成立。
    # 判据用「未收 > 0」，不套 10% 阈值（用户原话是「有欠款」，不是「欠超过 10%」）。
    if "已完结" in gh and unpaid > 0:
        if acc is not None:
            try:
                return ("逾期预警",
                        f"已完结但仍余 {unpaid:.2f}（竣工未满两年）",
                        (today - acc).days)
            except Exception as e:
                ACL.exc("_overdue_status", e)
        return "逾期预警", f"已完结但仍余 {unpaid:.2f}（无竣工报告、天数不详）", None

    # ⑥ 正常履约
    if acc is None:
        return "正常履约", f"无竣工验收日（当前状态：{gh}），未到验收节点", None
    if paid_off:
        return "正常履约", f"竣工不满两年（还差 {-over_days} 天满两年），已付超 90%", None
    return "正常履约", f"竣工不满两年（还差 {-over_days} 天满两年）", None


def contract_overdue(led, c, today):
    """合同级「逾期状态 + 逾期天数」的**唯一入口**（2026-11-26 收口）。

    返回 `(状态, 说明, 逾期天数, 未付, 未收基数)`；天数含义见 `_overdue_status`：
      · 逾期 / 质保金延期 → 应清之日（竣工验收日 + 2 自然年）至今天，也就是"时效届满后过了多少天"；
      · 逾期预警        → 竣工验收日至今天（未满两年，正常展示）；
      · 其余            → None。

    为什么要有这一层：2026-10-16 先做了节点级天数（竣工日至今），11-05 才加合同级状态机，
    但只接进了 `contract_brief` 一条链 —— 文书、待办、时效图各算各的，同一份合同出现
    32 天和 762 天两个数。以后任何地方要显示「逾期几天」，一律调这里，禁止自己遍历节点。

    ⚠️ 节点集合走 `effective_nodes`（排除「合同款」汇总节点，否则拆过节点后 5% 质保金规则会失效）；
       金额走 `contract_money` 且必须传**全部节点**（它内部要认导入侧已收）。
    """
    try:
        _ref = int(getattr(c, "id", 0) or 0)
    except (TypeError, ValueError):
        _ref = 0
    nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(getattr(c, "contract_id", ""))
    money = L.contract_money(c, nodes)
    st, reason, days = _overdue_status(c, led.effective_nodes(c),
                                       money["unpaid"], money["base"], today)
    return st, reason, days, money["unpaid"], money["base"]


def _cell_show(raw, fallback: str) -> str:
    """一格该显示什么：原文是文字（「待定」）就用原文，否则用系统算出来的值。

    2026-11-21 一格里允许填文字之后，所有「从 Contract 对象取数展示」的地方都要过这一道 ——
    `amount` 在文字时是 Decimal(0)、日期在文字时是 None，直接格式化会把用户写的字吃掉。
    只判"是不是数字"，不判日期：日期原文可能是「2021-09」这种半精度，
    能解析出来的日期仍然以解析值为准（那是系统统一口径）。
    """
    s = str(raw or "").strip()
    if s:
        try:
            Decimal(s.replace(",", ""))
        except (ValueError, ArithmeticError):
            return s
    return fallback


def contract_brief(led, cfg, target, today: date) -> dict:
    """一行合同的展示数据。

    2026-11-13：`target` 可以是 **`Contract` 对象**（列表/导出/驾驶舱，推荐）或编号字符串
    （「按编号打开一条合同」的旧接口）。原因：源表编号允许重复（`CY-JL-2020-009` 有两条），
    按编号取会命中同一条 → 列表里两条显示成一样、节点还互相串。传对象则天然精确。
    """
    if isinstance(target, str):
        c = led.contract(target)
    else:
        c = target
    cid = c.contract_id
    _ref = int(getattr(c, "id", 0) or 0)
    nodes = led.nodes_of_ref(_ref) if _ref else led.nodes_of(cid)
    # 2026-11-26 收口：节点集合全系统只有一个定义（`Ledger.effective_nodes`）——
    # 有明细就排除「合同款」汇总节点。原来这段判断在 server / 文书 / 时效图各写一份，
    # 只有这里改了，另外两处没改（催款函拆过节点后金额翻倍的真实原因）。
    _counted = led.effective_nodes(c)
    # 逾期判定统一走 ledger.node_is_overdue：有应付日按应付日，无则按项目现实进度兜底
    # ⚠️ 只判 `_counted`（算数的节点）：汇总节点挂着整份未付，一起判会让"到期未付金额"翻倍
    od_nodes = [n for n in _counted if L.node_is_overdue(n, c, today)]
    # 2026-10-21 用户口径：「质保金不纳入金额」→ 未付合计不含质保金节点
    # （台账里现存节点全是「合同款」，故此改动对既有数字零影响）。
    # 2026-10-22 用户报「我都全部收款了怎么还是欠款」→ 同一份合同既有导入时自动生成的
    # 汇总节点「合同款」、又被手动拆成了明细节点（预付款/进度款/结算…）时，汇总节点是
    # 重复的老口径：明细节点全部收清后它仍在算未付（如 num1：明细 5 个节点全 PAID，
    # 汇总「合同款」仍留 23,678,299.73 未收）。→ **有明细就不算「合同款」**，
    # 与前端 `visibleNodes()` 的展示过滤、表格「节点」按钮计数保持同一口径。
    # （`_counted` 已在函数开头由 `led.effective_nodes(c)` 算好，这里不再重复一份）
    # 2026-10-30 用户口径：合同的「已回款」就应该是**节点已收合计**。
    # 原来读源表「已回款金额」列 —— 手工建的合同没有那一列，永远显示空；
    # 同一张卡片上「未收款」是节点算的、「已回款」是读列，两处口径不一致。
    # 现在：有节点 → 按节点算；没节点（纯导入的老账）→ 仍读源表列，不受影响。
    #
    # 🚨 2026-11-06 修复（用户实测「加一个节点未收反而从 33,527 涨到 123,273」）：
    # 原写法 `_paid_nodes = Σ(_counted)`，而 `_counted` 在**存在明细节点时会排除
    # 「合同款」汇总节点**（见上一条 2026-10-22 的注释）。于是一旦有人在界面上加一个
    # 「进度款」节点，_detail 非空 → _counted 只剩这个新节点 → 源表原来那 123,273
    # 的已收款凭空消失，欠款被虚增。
    #
    # 正确语义：界面新增的节点是**追加的一笔**，不是把整份合同重拆一遍。
    #   已收 = 导入侧已收（明细合计，无明细则用「合同款」汇总/源表列） + 界面新增节点合计
    # 这样加节点只会让欠款变小（或不变），删掉自动回退。
    # 「已收」的三段拆解（导入明细 / 「合同款」汇总节点 / 源表列，再加手工节点）已经搬进
    # `ledger.contract_money` —— 上面那串历史注释里的口径与教训都随函数一起搬过去了。
    # 这里只取值，不再自己算：三份实现已经在 2026-11-09 让首页和驾驶舱差了 200 万。
    _money = L.contract_money(c, nodes)

    # 2026-11-02 用户口径（原话：「欠款什么的就是以晨越合同金额为准」）：
    # 未收一律以「晨越合同金额」为基数，不再用「实际合同额（依据实际投资额）」。
    # 实测差异：CY-C0001 晨越 528,521.49 / 实际 475,669.34，已收 475,669.34
    #   → 旧口径未收 0，新口径未收 52,852.15（原数据里真实存在的差额）。
    # 没有晨越金额的合同（老数据/空列）仍按原来的节点口径走，不受影响。
    # 2026-11-09 业务方口径（微信确认，用户指示「以左边的人说的为主」）：
    #   「1. 实际投资额   2. 回款/实际」
    #   → 未收、逾期判定、回款率的基数一律改用**实际合同额（依据实际投资额）**，
    #     晨越合同金额只在该列为空时兜底。
    # 历史沿革：2026-11-02 曾按「晨越合同金额为准」，现被本次口径覆盖。
    # 影响（252 条）：未收 1.028 亿 → 9192 万；已收清 40 条 → 70 条。
    # 回款率(实际) 的分母只认实际合同额（**不带晨越兜底**）—— 叫「实际」就只算实际。
    _amt_base = _dec_or_zero(getattr(c, "amount", ""))
    _paid_nodes = _money["paid"]
    _base_amt = _money["base"]
    unpaid = _money["unpaid"]
    # 2026-11-05：新口径的逾期状态（规范状态 + 满两年 + 未收/质保金阈值）。
    # 先只做展示，KPI 仍走原来的节点口径，等用户核对完数字再切。
    _ovd = _overdue_status(c, _counted, unpaid, _base_amt, today)
    # _ovd = (状态, 说明, 逾期天数)；天数只在「逾期 / 质保金延期」时有值
    interest, _ = _interest_of(led, c, today, cfg)
    # 2026-11-26：时效中断按**内部主键**取 —— 两池同编号时按编号会把另一份合同的
    # 催收动作算成本合同的时效中断，起算日一错，「时效剩余」列就错。
    li = led.last_interrupt_ref(c)
    _od_dates = [L.resolve_due_date(n, c) for n in od_nodes]
    base = min((d for d in _od_dates if d is not None), default=None)
    rem = statute_days_remaining(li, base, today, int(cfg.get("statute", {}).get("years", 3)))
    # 🚨 2026-11-13 修复（用户实测：驾驶舱「项目现实进度」筛选框 0 个取值、列表全显示「未登记」）：
    # `contract.progress` 这个正式列**从来没有被写入过**（252 行全空），
    # 真实进度一直存在源表「规范状态」列里（extra.x19：已完工 78 / 已完结 74 / 在建 71 / 实质已完工 29）。
    # 所以这里必须兜底到「规范状态」，否则 classify_progress 恒为 UNKNOWN → 一律「未登记」。
    # 口径说明：这与 `_overdue_status()` 取的是**同一个源字段**（它也读「规范状态」），
    # 逾期判定不经过本函数，改这里**不改变任何 KPI**，只影响展示与筛选下拉。
    prog = getattr(c, "progress", "") or _contract_field(c, "规范状态")
    # 展示 label：源表用「？」表示**进度未确定**（真实取值，非空值）——
    # 它对 classify_progress 仍是 UNKNOWN（不触发逾期，判定逻辑不动），
    # 但 tooltip 不能写成「未登记」（那会让人误以为台账漏填）。
    if str(prog).strip() in ("?", "？"):
        prog_label = "进度未确定（源表标注「？」）"
    else:
        prog_label = L.PROGRESS_STATE_CN.get(L.classify_progress(prog), "")
    # 2026-11-27：没有源表原编号（手动登记）时回**显示编号**（001），不再回内部键 CY-0001 ——
    # 前端 contractLabel() 直接把这个字段显示给用户，回原始键就会出现「一份合同两个编号」。
    return {"id": getattr(c, "id", 0),
            "contract_no": getattr(c, "contract_no", "") or disp_contract_no(c.contract_id),
            "contract_id": c.contract_id, "name": c.name, "counterparty": c.counterparty,
            "cp_type": c.cp_type,
            # 2026-11-25 口径修正：`amount` **永远是数值**（"0.00"），原文一律走 `amount_type`。
            # 原来这里是 `_cell_show(amount_raw, …)`，于是源表金额格写成「中标下浮率：25 %」时
            # `amount` 会变成那句文字 —— 同一个编号在两池分别返回 **0.00** 和 **文字**（实测 8 份，
            # lib1 有 amount_type 无 amount_raw、lib2 两个都有），后果三个：
            #   ① 按金额排序/筛选把文字当 0，位置飘；② 汇总求和抛异常按 0 算；
            #   ③ AI 清单里 `Decimal(amount)` 直接抛 → **那 8 份从清单独消失了**（静默少行）。
            # 显示不受影响：表格走 `fmtAmtCell`（读 amount_type 显示原文 + （0.00）），
            # 编辑卡与文书那两处仍各自 `_cell_show`，原文照旧看得到。
            "amount": f"{(c.amount if c.amount is not None else Decimal('0')):.2f}",
            "sign_date": (c.sign_date.isoformat() if c.sign_date
                          else getattr(c, "sign_date_raw", "") or ""),
            "acceptance_date": (c.acceptance_date.isoformat() if c.acceptance_date
                                else getattr(c, "acceptance_date_raw", "") or ""),
            "pay_term_days": (c.pay_term_days if c.pay_term_days is not None
                              else getattr(c, "pay_term_days_raw", "") or ""),
            "dispute_clause": c.dispute_clause, "status": c.status,
            "progress": prog, "progress_state": L.classify_progress(prog),
            "progress_label": prog_label,
            "progress_color": L.progress_color(prog),
            "source": getattr(c, "source", ""),      # "manual" → 主档序号后带「手」标
            # 2026-10-24：负责人已取消，只回片区
            "zone": getattr(c, "zone", ""),
            "node_count": len(nodes), "overdue_count": len(od_nodes),
            # 2026-10-21：节点明细随合同一起回传 —— 润达池 / 晨越池表格末尾的「节点」列
            # 二级菜单直接用这份数据渲染（无需为每个合同再发一次请求；474 份合同量级可接受）。
            "nodes": [{"node_id": n.node_id, "desc": n.desc,
                       "amount": f"{n.amount:.2f}", "paid_amount": f"{n.paid_amount:.2f}",
                       # 2026-11-27：状态**现算**（`L.node_status`），不再回传库里的
                       # `n.status`。那个值只有巡检会刷新，不跑巡检就停在旧状态 ——
                       # 实测 500 份里 51 个节点与真实情况不符。派生值不落库，见 ledger.node_status。
                       "status": L.node_status(n, c, today),
                       "due_date": n.due_date.isoformat() if n.due_date else "",
                       "is_retention": _is_retention(n.desc),
                       # 2026-10-22：已收款节点的收款凭证 PDF（`;` 分隔，前端按文件名列表渲染）
                       "paid_attachment": (getattr(n, "extra", None) or {}).get("paid_attachment", ""),
                       # 2026-11-18：来源（import=导入生成 / manual=界面新增），抽屉里显示「导入/手动」标签
                       "source": (getattr(n, "source", "") or "import")} for n in nodes],
            "unpaid": f"{unpaid:.2f}", "interest": f"{interest:.2f}",
            "statute_remaining": rem,
            # ---------------------------------------------------------------
            # 2026-10-17 用户口径：台账 18 栏全部可填可写回 → 列表也并排展示这 12 个
            # 台账原始列（原只在编辑卡可见）。一律原样回传字符串，格式化交给前端。
            "delivery_date": (c.delivery_date.isoformat() if c.delivery_date
                              else getattr(c, "delivery_date_raw", "") or ""),
            "interest_clause": c.interest_clause or "",
            "arbitrator": c.arbitrator or "",
            "amount_type": c.amount_type or "",
            "seq": getattr(c, "seq", ""),
            # 2026-11-13 用户口径（选项 A）：源表压根没有「项目类型」这一列 —— contract.proj_type
            # 252 行全空，驾驶舱筛选框「共 0 个取值」。改取源表「行业类型」（idx=6 → extra.x3）：
            #   市政公用工程 185 / 房屋建筑工程 34 / 水利水电工程 24 / 机电安装 5 / 民用建筑 3 / 建筑行业 1。
            # 手工登记时填过 proj_type 的（如「监理 / 全过程」）仍优先显示自己填的值，不被覆盖。
            "proj_type": getattr(c, "proj_type", "") or _contract_field(c, "行业类型"),
            "amount_all": getattr(c, "amount_all", ""),
            "amount_cy": getattr(c, "amount_cy", ""),
            # 有节点时用节点合计（系统算）；但如果这一格原本写的是文字（「待定」），
            # 仍然显示原文 —— 用户口径「有文字就不联动」，不然他会以为系统把字吃了。
            "paid_amount": (_cell_show(getattr(c, "paid_amount_raw", ""), f"{_paid_nodes:.2f}")
                            if _counted else getattr(c, "paid_amount", "")),
            "invoice_unpaid": getattr(c, "invoice_unpaid", ""),
            # 2026-11-06：这两列原来是源表「未收款(合同)/未收款(实际)」原值，和工作台算出的
            # unpaid 打架（209 条不一致）。系统只有「晨越合同金额 − 已收」一个未收口径，
            # 这里一并输出同一个数，避免同一份合同在两张表上出现两个欠款金额。
            "unpaid_by_contract": f"{unpaid:.2f}",
            "unpaid_by_invest": f"{unpaid:.2f}",
            # 回款率：有节点就按「已收 / 未收基数」重算（0~1 小数，前端自己乘 100）。
            # 🚨 2026-11-06 修：原来分母用 `c.amount`（实际合同额），而未收用的是 `_base_amt`
            # （晨越合同金额优先）——两者不是同一个基数，于是出现「回款率 100% 却还欠 3.35 万」。
            # 现在分子分母与 unpaid 完全同源：回款率 = 已收 / 未收基数。
            "collect_rate": ((f"{(_paid_nodes / _base_amt):.4f}" if _base_amt else "")
                             if _counted else getattr(c, "collect_rate", "")),
            # 2026-11-20：与 collect_rate 同样**现算**。原来直读库值，没确认过收款的合同
            # 显示的是源表旧数（实测 500 条里 81 条与 collect_rate 不同源，id=255 存 0.26
            # 实际应为 0.263761），确认一笔收款后两个回款率会各走各的。
            # 分母只取「实际合同额」，与 _recalc_contract_money 的 collect_rate_actual 一致
            # （那一列没有晨越兜底 —— 叫「实际」就只认实际合同额）。
            "collect_rate_actual": ((f"{(_paid_nodes / _amt_base):.6f}" if _amt_base > 0 else "")
                                    if _counted else getattr(c, "collect_rate_actual", "")),
            # 2026-11-04 用户口径：建一个节点 = 多一笔开票 → 开票笔数 = 源表值 + 界面新增节点数。
            # 导入生成的汇总「合同款」不计（它代表整份合同，不是一笔开票）；
            # 删除节点会自动减回来（这里每次现算，不落库，所以不存在算错累积）。
            "invoice_count": _invoice_count_display(c, nodes),
            # 2026-11-05 新增：质保金金额（节点汇总）+ 逾期状态（新口径，仅展示，暂不动 KPI）
            "retention_amount": f"{_retention_amount(nodes):.2f}",
            "overdue_status": _ovd[0],
            "overdue_reason": _ovd[1],
            "overdue_days_new": ("" if _ovd[2] is None else str(_ovd[2])),
            # 2026-11-26：天数从哪天起算 —— 前端只负责显示，不在页面上猜。
            #   届满 = 竣工验收日 + 2 年（逾期 / 质保金延期）；
            #   竣工 = 竣工验收日至今（逾期预警，未满两年）；
            #   空   = 没有天数或已收清。
            "overdue_days_basis": ("届满" if _ovd[0] in ("逾期", "质保金延期")
                                   else ("竣工" if _ovd[0] == "逾期预警" and _ovd[2] is not None
                                         else "")),
            # 2026-11-26 改名：`overdue_amount` → `past_due_amount`（节点级"到期未付金额"）。
            # 旧名与首页 KPI 的 `overdue_unpaid`（合同级）撞名，实测两者差 3,160 万；
            # 这一列只取 od_nodes 的未付合计，语义是"到期没付的节点钱"，不是合同级逾期。
            "past_due_amount": f"{sum((n.unpaid for n in od_nodes if n.unpaid > 0), Decimal('0')):.2f}",
            "zone": getattr(c, "zone", ""),
            # 2026-11-20：5 个新字段原样透传。**不参与任何金额计算** ——
            # amount_orig 是源表「合同额（元）」原值，仅供排序/对账；
            # 未收与回款率的基数仍是 `_base_amt`（实际合同额优先），与这里无关。
            "amount_orig": getattr(c, "amount_orig", ""),
            "last_invoice_date": getattr(c, "last_invoice_date", ""),
            "province": getattr(c, "province", ""),
            "city": getattr(c, "city", ""),
            "district": getattr(c, "district", ""),
            # 2026-10-20：动态列（导入自动扩容出的真实列）原样透出；key=台账列名，值=该行内容。
            "extra": _extra_with_computed(c, nodes, unpaid)}


def api_overview(q: dict | None = None) -> dict:
    """首页态势（2026-10-20 双池口径）：`?scope=all|ledger|main`，默认 `all`（两池合算）。

    契约列表按 scope 返回该口径下的合同；KPI / 利息 / 预警同口径。"""
    # 🚨 2026-11-06 权限收口：这个接口原来对任何登录账号都返回全量 KPI 与合同清单
    # （片区经理也能看到全公司 261 条的逾期额、未收合计）。
    # 现在与 /api/contracts 同源：先判池，再按身份过滤行。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    scope = _norm_scope((q or {}).get("scope"))
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    _vis = _visible_cids()
    if _vis is not None:
        # 2026-11-20：统一走 _clip_ledger —— 子表按主键裁，别再在这里手写第二份口径
        led = _clip_ledger(led, _vis)
    today = date.today()
    # 2026-10-29：首列显示的是源表序号 → 就按序号排（原来按文件顺序，序号看着跳来跳去）
    contracts = [contract_brief(led, cfg, c, today)
                 for c in sorted(led.contracts, key=_row_sort_key)]
    # 2026-11-27：告警只算一次（`alerts_live`，实时），**对象**给驾驶舱、**dict** 给 JSON。
    # 原来这里读快照、驾驶舱内部再跑一次实时，两个数能差一个巡检周期（188 vs 225）。
    _alerts_obj = alerts_live(scope, led)
    alerts = [a.to_dict() for a in _alerts_obj]
    from generate_dashboard import gen_dashboard_snapshot
    mirror = L.load_mirror_state()
    # 2026-11-10 移除：这里原来误插了一段给驾驶舱用的 `sub` 过滤（sub 在 overview 未定义），
    # 超管因为 _vis=None 不触发，非超管一进首页就 500。行过滤已在上面用 led 做过。
    # 2026-11-05 用户口径：逾期按新状态机（规范状态 + 竣工满两年 + 未付比例）判，
    # 不再是「任一节点到期未付」。驾驶舱传同一批合同，两个页面不会各说各话。
    # 2026-11-13：这里原来全部按**编号**做 key。编号允许重复（源表就有两组），实测两处错：
    #   ① `len(_od_ids)` 按编号去重 → 首页逾期显示 19，实际是 20 行（CY-JL-2020-009 两行都逾期）；
    #   ② `unpaid_map` 同编号后者覆盖前者 → 驾驶舱逾期未付 9,443,588.77，
    #      而逐行求和是 8,542,643.95，多算 900,944.82（= 3,200,944.82 − 2,300,000.00）。
    # 统计层一律改用内部主键 id（与 contract_brief / 节点归属同一口径）。
    _od_refs = {str(x.get("id") or "") for x in contracts if x.get("overdue_status") == "逾期"}
    # 2026-11-27：驾驶舱吃的是**上面那一份** alerts（同一对象），不在本函数里再跑一遍巡检 ——
    # 否则 overview.kpis.alerts 与 d.alerts 又变成两次计算，跟快照/实时那对矛盾一个性质。
    dash = gen_dashboard_snapshot(led, _alerts_obj, mirror, today,
                                  overdue_cids=_od_refs,
                                  unpaid_map={str(x.get("id") or ""): x["unpaid"] for x in contracts})
    # 🚨 2026-11-14 统一口径（用户点名）：逾期金额与逾期份数**只由 dashboard 算一次**，这里消费它的结果。
    # 原来这里又遍历 contracts 自己 sum 一遍，等于两套算法 —— 11-13 就因为两处不同源，
    # 驾驶舱算出 9,443,588.77、逐行求和是 8,542,643.95，多算 900,944.82。
    # 现在 `recovery.overdue_unpaid` / `overdue_contracts` 是唯一真相
    # （见 generate_dashboard.py 里 od_unpaid 的算法），首页不再自算。
    # `_f()` 已 quantize 到 2 位，转 Decimal(str(...)) 不会引入浮点尾差。
    _rec = dash.recovery or {}
    od_amount = Decimal(str(_rec.get("overdue_unpaid") or "0"))
    od_count = int(_rec.get("overdue_contracts") or 0)
    return {"date": today.isoformat(),
            "scope": scope,
            "kpis": {"contracts": len(contracts),
                     # 2026-11-14：逾期份数也改成取 dashboard 的口径（见上方 od_count 注释）
                     "overdue": od_count,
                     # 预警单独给一个数，首页可以并列显示（不混进「逾期」）
                     "overdue_warning": sum(1 for x in contracts
                                            if x.get("overdue_status") == "逾期预警"),
            # 2026-11-26：原字段名 `overdue_amount` 与 contract_brief 里的**节点级**同名字段
            # 撞名（一个是合同级、一个是节点级，实测差 3,160 万）。这里改名成与 dashboard
            # `recovery.overdue_unpaid` 同源同义，彻底消除"同名不同义"。
            "overdue_unpaid": f"{od_amount:.2f}",
            "interest_total": f"{Decimal(dash.interest_total):.2f}",
                     # 2026-10-15 用户口径：暂不计利息 —— 前端据此把 KPI 标成「未计息」
                     "interest_enabled": str((cfg.get("interest") or {}).get("enabled", True)
                                             ).strip().lower() not in ("false", "0", "no", "off"),
                     "alerts": len(alerts),
                     "red_alerts": sum(1 for a in alerts if a["severity"] == 3)},
            "contracts": contracts, "alerts": alerts}


def _live_alerts(led, cfg, today):
    from patrol import run_daily_check
    return run_daily_check(led, today, cfg)


_alerts_cache = threading.local()   # 请求级告警缓存（与 _vis_cache 同生命周期，见 _auth_boot）


def alerts_live(scope=None, led=None):
    """**告警的唯一出口**（2026-11-27 铁律 25：一个事实 = 一个函数 = 一个出口）。

    对外出数字的地方（`/api/alerts`、`overview.kpis.alerts`、AI 问答、驾驶舱）**只准调这里**，
    一律实时跑 `patrol.run_daily_check` 现算。`台账/alerts_pending.json` 降级为**巡检审计产物**，
    不再参与任何页面/AI 数字 —— 那是上次巡检的冻结值，跨一天就会让用户拿过期名单去催收。

    为什么必须收成一个函数：11-26 实测快照 **188** vs 实时 **225**，同一个「预警」两个数；
    11-27 线上三处**恰好都是 225** 只是因为当天巡检刚刷新过快照，是假象（本地快照文件缺失时
    `_alerts()` 直接返回 0，而实时非 0）。两个源不断在"偶然相等 / 突然分叉"之间跳。

    两个入参都只为省一次重复取数，不改变口径：
      · `scope` —— 与调用方同口径（`all` / `ledger` / `main`），默认 `all`；
      · `led`   —— 调用方**已按身份裁好**的两池台账（AI 问答走这条），直接用，不再裁第二遍。
    请求内只算一次：缓存键 = 口径 + 角色 + 片区 + 企业，请求开始由 `_auth_boot` 清空。
    """
    scope = _norm_scope(scope)
    s = repo.current_session()
    _key = (scope, str(s.role), tuple(sorted(str(z) for z in (s.zones or ()))),
            str(getattr(s, "company_id", "") or ""))
    _hit = getattr(_alerts_cache, "v", None)
    if _hit and _hit[0] == _key:
        return _hit[1]
    cfg = config_loader.load_config(ROOT)
    if led is None:
        led = _ledger_for_scope(scope)
        _vis = _visible_cids()
        if _vis is not None:
            led = _clip_ledger(led, _vis)      # 权限同源：与 overview / contracts 同一套裁剪
    alerts = _live_alerts(led, cfg, date.today())
    _alerts_cache.v = (_key, alerts)
    return alerts


def alerts_dicts(scope=None, led=None):
    """JSON 出口的唯一序列化点：`alerts_live` 的 Alert 对象 → 与旧快照同形状的 dict。

    只是序列化，不重算（算的只有 `alerts_live` 一处）。分开的理由：驾驶舱
    `gen_dashboard_snapshot` 要对象（按 `a.severity` 排序分色），接口/AI 要 dict
    （AI 直接 `a.get("severity")`，历史上就这么读的，别为统一把它改成属性访问）。
    """
    return [a.to_dict() for a in alerts_live(scope, led)]


_vis_cache = threading.local()

_UNSET = object()          # 区分「没传」与「传了 None（全可见）」


def _vis_pair():
    """(可见合同**编号**集合, 可见合同**主键**集合)；跨企业全可见 → (None, None)。

    一次请求只算一次（缓存键＝角色+片区+企业）。不缓存的话，片区账号每请求要重读两池
    全表 2~4 次（实测 1 万条时单请求从 0.8s 涨到 3.2s）。请求开始时清空（见 _auth_boot）。

    ⚠️ 两个集合**必须同源同算**：编号用于「按编号打开的接口、附件目录、告警文本」，
    主键用于「裁剪子表行（node/action 的 contract_ref）」。
    编号在两池、跨企业都会重复（500 条里 250 组），拿它裁子表就是越权的入口（2026-11-20）。
    """
    s = repo.current_session()
    _key = (str(s.role), tuple(sorted(str(z) for z in (s.zones or ()))),
            str(getattr(s, "company_id", "") or ""))
    _hit = getattr(_vis_cache, "v", None)
    if _hit and _hit[0] == _key:
        return _hit[1], _hit[2]
    if s.sees_all():
        _vis_cache.v = (_key, None, None)
        return None, None                 # 超管 / 后台作业：跨企业不过滤
    # 2026-11-25 收口：可见名单只由 `repo.visible_pair()` 算，判据只剩 `repo.visible()` 一份。
    # 这里原来自己重写了一遍「先企业、再片区」，与 repo 那份靠注释约定必须一致 ——
    # 实际已经分叉：空 `company_id` 行 repo 拒、这里放行（本库 0 条，所以没暴露）。
    # 逐「池 + 库」算：`read_table` 对池根返回空表（库名要从路径反推），直接传池根会算成空。
    ids: set[str] = set()
    refs: set[int] = set()
    for d in (L.LEDGER_DIR, L.MAIN_POOL_DIR):
        try:
            for _lib_dir in L.lib_dirs(d):
                _ids, _refs = repo.visible_pair(_lib_dir, s)
                if _ids:
                    ids |= _ids
                if _refs:
                    refs |= _refs
        except Exception:
            continue
    _vis_cache.v = (_key, ids, refs)
    return ids, refs


def _visible_cids() -> set[str] | None:
    """当前身份可见的合同**编号**集合；全可见身份返回 None ＝ 调用方跳过过滤。

    ⚠️ 只能用于「按编号比对」的场景（搜索、告警文本、附件目录、单合同打开校验）。
    **裁子表行一律用 `_visible_refs()`** —— 编号会重复，拿它裁 node/action 会串企业。

    2026-10-23 权限收口：有几个读接口**不经过 ledger 模型**、直接读文件，
    原来任何登录用户都能看到全部合同的内容，属真实越权：
      · `_alerts()` 读 alerts_pending.json → 能看到别人合同的告警（含合同号、金额、时效）；
      · `_api_actions()` 动作流水 → 能看到别人合同的催收备注；
      · `api_attachment()` 附件下载 → 知道 action_id + 文件名就能下别人的 PDF 凭证。
    统一用这个集合做交集，判据与 `repo.visible` 完全同源，不另造一套。
    后台作业（巡检/脚本）没有登录上下文 → `sees_all()` 为真 → 返回 None，不受影响。
    """
    return _vis_pair()[0]


def _visible_refs() -> set[int] | None:
    """当前身份可见的合同**主键**集合；全可见返回 None。只给子表裁剪用。

    node / action 的行靠 `contract_ref`（＝`contract.id`）归户。这是 2026-11-20 修的
    真实越权：A 企业片区经理的编号集合里含 "X"，B 企业同编号合同的 action 行
    `contract_id="X"` 就通过了编号比对（跨企业撞编号几乎必然，两家都用 CY- 命名）。
    """
    return _vis_pair()[1]


def _sub_visible(row, vis, refs) -> bool:
    """子表行（node / action）能不能给当前身份看 —— 全系统只此一处判据。

    正常行按 `contract_ref`（＝`contract.id`）判：编号在两池/跨企业都会重复，
    拿编号判就是越权的入口（2026-11-20 实测 A 企业片区经理看到 B 企业 3 条动作）；
    只有没有 ref 的老行才回落编号。

    2026-11-25：判据搬到 `repo.sub_visible`，这里只做转调。原来 `repo._apply_scope`
    与这里各写一份同一规则，两处都改过一次才修全（越权事故的补丁打了两个地方）。
    """
    return repo.sub_visible(row, refs, vis)


def _clip_ledger(led, vis=None, refs=_UNSET):
    """按可见集合裁剪 Ledger（vis=None = 全可见，原样返回）。

    2026-11-10：AI 助手 / 巡检等地方原来直接吃**全量**台账，片区经理一问就能拿到
    别家片区的合同号、名称、金额。统一在这里裁，别每个接口各写一份。

    2026-11-20：**子表按合同主键裁，不按编号**。原实现拿 `r.contract_id in vis` 判
    receivables / actions，两池/跨企业同编号时把别人的节点与催收流水留了下来
    （实测：A 企业片区经理看到 B 企业同编号合同的 3 条动作）。
    `refs` 默认取 `_visible_refs()`（同一请求内已缓存），调用方一般不用传。
    """
    if vis is None:
        return led
    if refs is _UNSET:
        refs = _visible_refs()

    def _ok_contract(c) -> bool:
        if str(c.contract_id) not in vis:
            return False
        if refs is None:                     # 全可见（理论上不会走到这里）
            return True
        try:
            rid = int(getattr(c, "id", 0) or 0)
        except (TypeError, ValueError):
            rid = 0
        return (rid in refs) if rid else True

    return L.Ledger(contracts=[c for c in led.contracts if _ok_contract(c)],
                    receivables=[r for r in led.receivables if _sub_visible(r, vis, refs)],
                    actions=[a for a in led.actions if _sub_visible(a, vis, refs)])


def _alerts() -> list[dict]:
    """读 `台账/alerts_pending.json` —— **巡检审计产物，禁止再对外出数字**（2026-11-27 铁律 25）。

    这个函数现在只允许两处调用：
      ① `api_patrol_run`（「立即巡检」跑完 patrol 后回读自己刚写下的结果）；
      ② 审计 / 排查脚本。
    任何页面、接口、AI 问答要告警数，一律走 `alerts_live()` —— 否则立刻退回到
    「快照 188 vs 实时 225」那套两源分叉（改代码时务必自己盯住这一点）。
    """
    p = L.LEDGER_DIR / "alerts_pending.json"
    if p.exists():
        try:
            al = json.loads(p.read_text(encoding="utf-8"))["alerts"]
        except Exception:
            return []
        # 2026-10-23：按身份过滤（合同号为空的系统级告警保留）
        vis = _visible_cids()
        if vis is not None:
            al = [a for a in al
                  if not str(a.get("contract_id") or "").strip()
                  or str(a.get("contract_id")) in vis]
        return al
    return []


def api_patrol() -> dict:
    """跑巡检子进程（独立解释器，与命令行行为完全一致）。默认全量（all 合算两池）。

    🚨 2026-11-10 隔离补漏：巡检输出是**全量**告警流水（合同号 + 未付金额 + 逾期天数），
    而 `/api/patrol` 又在只读白名单里 —— 片区经理点一下就能拿到全公司 71 条。
    现在只给管理侧（超管/企管/经营部/领导）；片区/项目负责人一律拒绝。
    """
    _me = auth.get_request_user() or {}
    _role = str(_me.get("role") or "")
    # 2026-11-10：巡检是**系统级**动作（备份全库 + 扫全部合同 + 重建驾驶舱），
    # 输出里带所有企业、所有片区的合同号与未付金额，只能给超管。
    # 原来还给经营部/企管/领导（SEE_ALL_ROLES 是本企业口径，巡检却是全库），实测企业B能拿到金泽 71 条。
    if _role and _role != U.ROLE_SUPER:
        return {"ok": False, "output": "", "alerts": [],
                "error": "巡检是系统运维动作，只对超级管理员开放"}
    script = ROOT / "core" / "patrol.py"
    try:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        r = subprocess.run([sys.executable, str(script), "--scope", "all"], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=180,
                           encoding="utf-8", errors="replace", env=env)
        # 这里读快照是**唯一允许**的例外：上面 subprocess 刚跑完 patrol 并重写了
        # alerts_pending.json，读回来就是本次结果；再调 alerts_live 等于把巡检跑第二遍。
        # 前端拿到这份只用于「巡检结果面板」，页面上任何 KPI 数字仍走 alerts_live。
        return {"ok": r.returncode == 0, "output": r.stdout[-4000:], "error": r.stderr[-2000:],
                "alerts": _alerts()}
    except Exception as e:
        return {"ok": False, "error": str(e), "alerts": _alerts()}


def api_contract_detail(cid: str) -> dict:
    """单合同详情（节点/动作/草稿/利息）。

    ⚠️ 2026-10-15 全量自检：合同号不存在时 `led.contract()` 抛 LedgerError，被兜底成
    **HTTP 500**（"服务端出错" 的语义），前端只能看到原始技术串。现在返回与其它接口一致的
    `{ok:false, error}`（HTTP 200），前端按 ok 判定即可。"""
    # 🚨 2026-11-10 隔离测试补漏：这个接口原来**完全不判权限** ——
    # 龙岗账号直接 /api/contract?id=<光明合同> 能拿到完整合同（名称/金额/业主/节点）。
    # 它只加载润达池，而润达池对片区角色本应完全不可见，所以两道闸：
    #   ① 池闸：非 SEE_ALL_ROLES 一律拒绝（片区角色根本不该调这个接口）；
    #   ② 行闸：万一将来放开池，仍按 contract_id 再校验一次可见性。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _vis = _visible_cids()
    if _vis is not None and str(cid or "").strip() not in _vis:
        return {"ok": False, "error": f"合同不存在：{cid or '(空)'}——请核对合同编号。"}
    cfg, led = _load_all()
    today = date.today()
    try:
        c = led.contract(cid)
    except L.LedgerError:
        return {"ok": False, "error": f"合同不存在：{cid or '(空)'}——请核对合同编号，"
                                      f"或先在「台账与数据」登记该合同。"}
    interest, nodes = _interest_of(led, c, today, cfg)
    actions = [{"action_id": a.action_id, "node_id": a.node_id, "type": a.action_type,
                "plan_date": a.plan_date.isoformat(),
                "done_date": a.done_date.isoformat() if a.done_date else "",
                "executor": a.executor, "interrupt": a.statute_interrupt,
                "interrupt_effective": a.interrupt_effective,
                "confirmed_by": a.confirmed_by or "", "note": a.note,
                "attachment": getattr(a, "attachment", "") or ""}
               for a in sorted(led.actions_of(cid), key=lambda x: x.plan_date)]
    drafts = api_drafts(cid)
    return {"contract": contract_brief(led, cfg, cid, today), "nodes": nodes,
            "actions": actions, "drafts": drafts,
            "interest_total": f"{interest:.2f}"}


# ---------------- 催收队列（两池口径，2026-10-22 加「选池」栏） ----------------
# · 润达池：财务源表 `项目收款分析（主表）.xlsx` 的快照文件（`台账/催收队列.csv`），
#           由「按源表重建」生成 —— 与 `core/collection_queue.py` 完全同口径。
# · 晨越池：**晨越池合同数据的实时投影** —— 那 15 列在晨越池 `contracts.csv` 里全部是真实列
#           （实证：240 份合同 × 15 列 3600 格，与源表快照逐格比对仅「竣工验收报告时间」因
#           日期列不含文本而不同：源表写「无/暂未交至公司」= 没有竣工报告，池里存空白 = 同义）。
#           实时投影的好处：晨越池一有数据就有队列，不需要再点一次「按源表重建」。
# 两池口径独立、互不影响；都不参与任何逾期/时效判定，也不写台账。
_QUEUE_POOL_MAP = (
    ("项目名称", "name"),
    ("项目类型", "proj_type"),
    ("业主单位（甲方单位）", "counterparty"),
    ("合同签订时间", "sign_date"),
    ("竣工验收报告时间", "acceptance_date"),
    ("全部合同金额", "amount_all"),
    ("晨越合同金额", "amount_cy"),
    # ⚠️ 这里的第二项是 **Contract 对象的属性名**（`_pool_queue` 用 getattr 取），不是 brief 的键。
    # 2026-11-25 试过换成 `amount_show` → 队列这一列整列变空，已改回。
    ("实际合同额（依据实际投资额）", "amount"),
    ("已回款金额", "paid_amount"),
    ("未收款金额（依据实际投资额）", "unpaid_by_invest"),
    ("回款率", "collect_rate"),
    ("回款率（实际）", "collect_rate_actual"),
    ("开票笔数", "invoice_count"),
    ("项目现实进度", "progress"),
    ("所属片区", "zone"),
)
# 2026-11-06 用户口径（选 A）：催收队列末尾加一列「逾期状态」，与台账同名同色。
# 它**不是源表列**，所以在 QUEUE_COLS 之外单独追加 —— 源表重建那段按列名找位置，
# 把派生列塞进 QUEUE_COLS 会被判成「源表缺列」。
QUEUE_OVD_COL = "逾期状态"
_QUEUE_DISPLAY_COLS: list[str] = []      # 在 _pool_queue 里按 CQ.QUEUE_COLS 现拼（见下）

_QUEUE_AMOUNT_COLS = ("全部合同金额", "晨越合同金额", "实际合同额（依据实际投资额）",
                      "已回款金额", "未收款金额（依据实际投资额）")
_QUEUE_RATE_COLS = ("回款率", "回款率（实际）")
_QUEUE_INT_COLS = ("开票笔数",)


def _q_raw(v) -> str:
    """原值 → 去空白字符串。**不能用 `v or ""`** —— 台账里金额是 `Decimal`，
    `Decimal("0.00")` 在 Python 里是**假值**，用 or 会把「金额就是 0」的行整列吞成空串
    （实测 num39/num173/num183 三行因此漏掉「实际合同额为 0」的整行归零规则）。"""
    return "" if v is None else str(v).strip()


def _q_amount(v) -> str:
    """金额 → 2 位小数；非数字**原样**（与 core/collection_queue.py 的 _fmt_amount 同口径）。"""
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return f"{float(s):.2f}"
    except (TypeError, ValueError):
        return s


def _q_rate(v) -> str:
    """回款率存小数（0.4537＝45.37%）→ 6 位小数；非数字原样。"""
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return f"{float(s):.6f}"
    except (TypeError, ValueError):
        return s


def _q_int(v) -> str:
    s = _q_raw(v)
    if not s:
        return ""
    try:
        return str(int(float(s)))
    except (TypeError, ValueError):
        return s


def _q_is_zero(v) -> bool:
    """是否「就是 0」：只认能解析成数字且 == 0 的；空串 / 「无」/ 解析不了都不算。"""
    s = _q_raw(v)
    if not s:
        return False
    try:
        return float(s) == 0.0
    except (TypeError, ValueError):
        return False


def _pool_queue(pool: str = "main") -> dict:
    """催收队列（实时投影）：把一个**池**的合同数据按源表行序投影成 15 列（与快照同结构）。

    顺序 = `_pool_sort_key`（num1、num2…），与源表行序一致（源表第 1 行导入即 num1）。
    2026-11-27：去掉 `lib` 参数（库已下线）。"""
    import collection_queue as CQ
    # 2026-11-10：润达池队列对片区角色明确拒绝（原来返回 200 + 0 条，看着像"没数据"）
    if _norm_pool(pool) == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    # 展示列 = 源表 15 列 + 系统派生的「逾期状态」
    global _QUEUE_DISPLAY_COLS
    _QUEUE_DISPLAY_COLS = list(CQ.QUEUE_COLS) + [QUEUE_OVD_COL]
    # 2026-11-27：库概念下线，`lib` 参数保留但忽略 —— 一个池就是一个数据容器
    led = L.load_ledger(_pool_dir(pool))
    # 2026-11-06：未收列改用 contract_brief 统一口径，需要 cfg 与当天日期
    _cfgd = config_loader.load_config(ROOT)
    _today0 = date.today()
    nodes_by_cid: dict[str, list] = {}
    for _nd in led.receivables:
        nodes_by_cid.setdefault(str(getattr(_nd, "contract_id", "")), []).append(_nd)
    rows = []
    metas = []
    _vis_q = _visible_cids()          # 2026-11-10：队列同样按片区过滤
    for c in sorted(led.contracts, key=_row_sort_key):
        if _vis_q is not None and c.contract_id not in _vis_q:
            continue
        rec = {}
        for qcol, mcol in _QUEUE_POOL_MAP:
            v = _q_raw(getattr(c, mcol, ""))
            if qcol in _QUEUE_AMOUNT_COLS:
                v = _q_amount(v)
            elif qcol in _QUEUE_RATE_COLS:
                v = _q_rate(v)
            elif qcol in _QUEUE_INT_COLS:
                v = _q_int(v)
            rec[qcol] = v
        # 与快照同口径：「实际合同额」= 0 的行，金额/比率/笔数一律按 0
        # （源表这些格是拿 0 当分母的公式产物，如 #DIV/0! / 负的未收款，不是可核对的真实数字）。
        if _q_is_zero(rec.get("实际合同额（依据实际投资额）", "")):
            for k in _QUEUE_AMOUNT_COLS:
                rec[k] = "0.00"
            for k in _QUEUE_RATE_COLS:
                rec[k] = "0.000000"
            for k in _QUEUE_INT_COLS:
                rec[k] = "0"
        # 🚨 2026-11-06 修复（测试报告 P0-1）：这一列原来取源表原值，和台账/首页对不上
        # （实测 261 条里 209 条不一致，队列全显示 0.00）。
        # 统一改成调用 contract_brief 算出来的 unpaid —— 全系统只有一个未收口径。
        _bf = contract_brief(led, _cfgd, c, _today0)
        _uv = str(_bf.get("unpaid") or "0")
        rec["未收款金额（依据实际投资额）"] = f"{Decimal(_uv):.2f}"
        # 2026-11-06 用户口径「四处同一份数据」：开票笔数也要跟着节点走
        #（建一个节点 = 多一笔开票）。原来取源表原值，与台账算的差 12 条。
        rec["开票笔数"] = str(_bf.get("invoice_count") or "0")
        rec[QUEUE_OVD_COL] = str(_bf.get("overdue_status") or "")
        # 回款率与已回款同理：源表存的是两位小数（0.79），台账算的是 0.7861，
        # 两个数摆在一起会让人以为哪个错了。统一取 brief 的计算值。
        for _qc, _bk in (("回款率", "collect_rate"), ("回款率（实际）", "collect_rate_actual"),
                         ("已回款金额", "paid_amount")):
            _bv = _bf.get(_bk)
            if _bv not in (None, ""):
                rec[_qc] = str(_bv)
        rows.append([rec.get(k, "") for k in _QUEUE_DISPLAY_COLS])
        # 未收款徽标 + 逾期状态与台账同源：
        #   unpaid       → contract_brief 的 unpaid（唯一未收口径）
        #   status       → contract_brief 的 overdue_status（五态状态机，不再用节点到期日）
        #   days         → 逾期/延期天数（没有竣工报告时为空）
        # 前端不再自己判，避免「队列说已逾期、台账说正常履约」这种打架。
        metas.append({
            "unpaid": _uv,
            "status": str(_bf.get("overdue_status") or ""),
            "days": str(_bf.get("overdue_days_new") or ""),
            "reason": str(_bf.get("overdue_reason") or ""),
        })
    ts = ""
    p = L.MAIN_POOL_DIR / "contracts.csv"
    if p.exists():
        ts = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
    # exists 语义与润达池快照一致＝「有没有可看的行」：晨越池为空 → False，
    # 前端据此显示「晨越池暂无合同数据」，而不是摆一张恒空的表还以为加载成功。
    return {"columns": list(_QUEUE_DISPLAY_COLS), "rows": rows, "meta": metas, "updated_at": ts,
            "exists": len(rows) > 0, "pool": "main",
            "source": f"{_pool_label('main')}合同数据（实时投影）"}


def api_collection_queue(q: dict | None = None) -> dict:
    """催收队列（只读投影）。`?pool=ledger|main`，缺省润达池。

    · ledger → 读财务报告快照 CSV（`台账/催收队列.csv`）；
    · main   → 晨越池合同数据实时投影（见 `_pool_queue`）。
    两种口径都不参与任何逾期/时效判定，也不写台账。
    """
    import collection_queue as CQ
    _pool = _norm_pool((q or {}).get("pool"))
    if _pool == "main":
        return _pool_queue("main")
    # 2026-10-23：润达池的催收队列快照同样只对经营部/超管开放
    _deny = _ledger_denied()
    if _deny:
        return {"ok": False, "columns": [], "rows": [], "exists": False, "pool": "ledger",
                "error": _deny["error"]}
    # 2026-11-27：库下线后**一律实时投影**。原来判断「有库就走实时投影，没库就读旧快照」，
    # 现在池就是容器，那份旧快照（财务报告 CSV）已经没有任何池对应，直接走实时。
    return _pool_queue("ledger")


def api_collection_rebuild(q: dict | None = None) -> dict:
    """用财务报告源表重建催收队列快照（源表缺失则报错，不覆盖已有快照）。

    ⚠️ 晨越池的队列是**实时投影**，没有独立快照文件 → 无「重建」概念，直接回 `noop`。
    """
    import collection_queue as CQ
    # 2026-11-10：重建会按**全局源表**覆盖快照文件（含所有企业），属系统级动作，只给超管。
    _me = auth.get_request_user() or {}
    if str(_me.get("role") or "") not in ("", U.ROLE_SUPER):
        return {"ok": False, "error": "重建催收队列是系统动作，只对超级管理员开放"}
    if _norm_pool((q or {}).get("pool")) == "main":
        return {"ok": True, "noop": True, "pool": "main",
                "rows": len((_pool_queue().get("rows") or [])),
                "note": f"{_pool_label('main')}队列直接取自{_pool_label('main')}合同数据（实时投影），无需按源表重建"}
    src = CQ.resolve_source()          # 固定一处（项目外层目录）或环境变量指定，不做目录搜索
    if not src.exists():
        return {"ok": False,
                "error": f"源表不存在：{CQ.source_hint()}——把「{CQ.SRC_NAME}」放到项目外层目录后重试"
                         f"（若放在别处，请用环境变量 HTCS_SOURCE_XLSX 指定完整路径）"}
    try:
        info = CQ.build(src, CQ.OUT_PATH)
        if info.get("missing_cols"):
            info["warning"] = "源表缺少列（已留空）：" + "、".join(info["missing_cols"])
        return info
    except SystemExit as e:            # build() 用 SystemExit 表达「拒绝覆盖」这类硬失败
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}



# 2026-11-16：档案键规则收敛到 `ledger.safe_name()`（以前 server.py、
# generate_dashboard.py 各写一份，靠注释互相约定"必须一致"）。
# 前端 `web/app.js` 的 safeKey() 跨语言无法共用，那一份保留并在注释里指回 ledger。
_safe_name = L.safe_name


def _key_aliases(typed: str) -> list[str]:
    """用户手输的编号 → 台账里可能存在的一组等价写法（**显示编号反推**）。

    2026-11-28 起自动编号**本身就是** `001`、`002`（纯数字、无前缀），所以
    `1` / `001` / `01` 必须互通；`CY-0001` 只是**旧安装/旧备份**里可能存在的历史键，
    反推分支保留着，否则老数据会查重漏判、长出重复合同（用户 2026-10-15 口径）。
    若只比对原始键，就会出现两种坑：
      · 登记合同填「39」→ 台账里又长出一条 id=`39` 的重复合同（与 039 的合同并存）；
      · 动作/节点填「39-01」→ 报「节点不属于该合同」，可那个节点明明就在屏幕上。
    """
    s = str(typed or "").strip()
    out = [s] if s else []
    if re.fullmatch(r"\d+", s):
        # 显示编号 3 位（`001`），手输 1 / 001 / 旧键 CY-0001 指向同一条合同。
        out.append(f"{int(s):03d}")
        out.append(f"CY-{int(s):04d}")           # 历史键兼容（旧安装/旧备份）
    m = re.fullmatch(r"(\d+)-(\d+)", s)
    if m:
        out.append(f"{int(m.group(1)):03d}-{m.group(2)}")
        out.append(f"CY-{int(m.group(1)):04d}-{m.group(2)}")
    # 反向也要认：手输 CY-0039（或其显示号 039 / 39）时，两边都能匹配上
    m2 = re.fullmatch(r"CY-0*(\d+)", s, re.I)
    if m2:
        out.append(f"{int(m2.group(1)):03d}")
        out.append(str(int(m2.group(1))))
    m3 = re.fullmatch(r"CY-0*(\d+)-(\d+)", s, re.I)
    if m3:
        out.append(f"{int(m3.group(1)):03d}-{m3.group(2)}")
        out.append(f"{int(m3.group(1))}-{m3.group(2)}")
    return list(dict.fromkeys(out))          # 去重保序：别名列表别掺重复项


def _alias_hit(typed: str, candidates) -> str | None:
    """在 candidates 里找与手输编号等价的**已有台账键**，找到就返回它。"""
    cand = {str(c) for c in candidates}
    for a in _key_aliases(typed):
        if a in cand:
            return a
    return None


def _cid_seq(s) -> int:
    """编号 → 纯序号（`CY-0001` / `0001` / `1` 都算 1）；认不出返回 0。

    2026-11-27 用户口径：「档案编号不填直接输入应该是 001…往后延续；如果导入已有的
    001，再手动登记是不是默认 002」——所以**导入表里本来就写 `001` 这种纯数字档案编号
    也要参与排序**，否则自动号从 001 重新发一遍，和导入的 001 撞号。
    ⚠️ 只认「纯数字」或「CY-数字」；`CY-2023-LG-BL-001` 这种源表完整编号整串不匹配，
       里面的 2023 不会被当成序号（否则导一次表自动号就跳到 2024）。
    """
    t = str(s or "").strip()
    if not t:
        return 0
    m = re.fullmatch(r"CY-0*(\d+)", t, re.I)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r"0*(\d+)", t)
    return int(m.group(1)) if m else 0


def _pool_cid_rows(pool: str) -> list[dict]:
    """**当前池**已占用的编号，只取编号两列。

    用户口径（2026-11-27）：池与池数据隔离，编号按池独立，各自从 001 起 —— 不跨池顺延。
    池内必须唯一：原来「整池唯一」靠遍历库目录里的 `contracts.csv`，数据 2026-11-18
    搬进 MySQL 后磁盘上没有 csv → 循环恒为空，编号只按当前库顺延。现在按数据源取本池全量。

    2026-11-27：库下线后直接 `WHERE pool_key=%s`，不再 JOIN lib。

    ⚠️ 写路径必须 `unscope=True` 读全量，否则片区角色登记时会落到别人已占的号上。
    """
    import repo
    key = _norm_pool(pool)
    if repo.db_mode():
        import db as _db
        try:
            return [{"contract_id": r.get("contract_id") or "",
                     "contract_no": r.get("contract_no") or ""}
                    for r in _db.rows("SELECT contract_id, contract_no FROM contract "
                                      "WHERE pool_key=%s", (key,))]
        except Exception:
            return []
    out: list[dict] = []
    for dd in L.lib_dirs(_pool_dir(key)):
        f = dd / "contracts.csv"
        if f.exists():
            out.extend(repo.read_table(f, "contracts", unscope=True))
    return out


def _next_cid(ids) -> str:
    """**全系统唯一的自动编号生成器**：本池已有编号的最大序号 +1，纯数字三位（001、002…）。

    2026-11-28 用户口径：自动编号从生成 → 落库 → 接口 → 界面 → 导出 → 文书，全链路就是
    `001`，**内部也不带任何前缀**（原 `CY-0001` 的内部键已废）。编号模板只有一套 ——
    第一个池、第二池、企业自建池一律用这一套，池间各自从 001 起（数据隔离，不串号）。

    排序依据同时看 `contract_id` 与 `contract_no`：导入表里本来就写 `001` 这种纯数字
    档案编号也占号，手动登记因此落到 002（用户 2026-11-27 明确问过这一条）。
    ⚠️ `_cid_seq` 只认「纯数字」或历史 `CY-数字`；`CY-2023-LG-BL-001` 这类源表完整编号
    整串不匹配，里面的 2023 不会被当成序号（否则导一次表自动号就跳到 2024）。
    """
    max_seq = 0
    for s in ids:
        max_seq = max(max_seq, _cid_seq(s))
    return f"{max_seq + 1:03d}"


def api_add_contract(data: dict) -> dict:
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 2026-11-10 多池：登记可以落到任意池（池1/池2/企业自建池），按 key 定位目录。
    # ⚠️ 必须校验池归属：非法 key 原来会被 _norm_pool 兜底成 ledger，
    #    于是一条"池不存在"的请求会静默写进池1（回归实测出 6 条垃圾合同）。
    _raw_pool = str(data.get("pool") or "").strip()
    _pool_now = _norm_pool(_raw_pool)
    _known = {p["key"] for p in _pools_for(_current_company_id())}
    if _raw_pool and _pool_now not in _known:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    # 2026-11-06 用户口径：「所有栏都不是必填项，输入好内容点按钮就能上传」。
    # 原来强制「项目名称」——现在也放开：名称空时自动命名为「未登记-<自动编号>」，
    # 保证主档仍可识别、可排序，也不会出现空标题行。
    # （合同编号本来就由服务端自动顺延，前端不传。）
    # 日期 / 金额仅在**填了**时才校验，留空一律放行（口径同上，不再硬性要求）。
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
    cfg_cols = L.CONTRACT_COLS
    # 2026-11-27：库概念下线，手工登记直接落**当前池**（`contract.pool_key`）。
    # 旧的「lib 留空 → 落到池根 → 整表写回把该库其余合同全删」那段事故史（2026-11-06）
    # 随库一起作废：现在作用域恒为 (企业, 池)，没有"落错容器"这回事。
    _d_led = _pool_dir(_pool_now)
    path = _d_led / "contracts.csv"
    # 动态列（2026-10-20）：登记时一并接受动态列值；写盘表头保留既有动态列。
    ext_keys = _ext_col_keys("contracts")
    # 读 → 查重 → 追加 → 写，整段持台账写锁 + 原子落盘（2026-10-15：并发登记会丢行/写坏表）
    with L.ledger_write_lock():
        rows = repo.read_table(path)
        # 2026-11-27 修：原来这里遍历库目录读 `contracts.csv` 拼「整池行」，
        # 但数据 2026-11-18 起全在 MySQL、磁盘上没有 csv → 恒为空，
        # 编号实际只按**当前库**顺延；同一池内两个库会各发一遍 001。
        # 现在编号的唯一依据 = `_pool_cid_rows(pool)`（**当前池**所有库，按池独立）。
        _pool_rows = _pool_cid_rows(_pool_now)
        typed = str(data.get("contract_id", "") or "").strip()
        # 2026-10-16 用户口径：界面已删「合同编号」框 → 一律自动顺延。
        # 2026-11-28：自动编号 = 纯数字 001、002…（内部也不带前缀）。
        # 若调用方**显式**传了编号（命令行/接口脚本），仍尊重传入值 —— 只在留空时自动分配。
        if typed:
            cid = typed
        else:
            cid = _next_cid([r.get(k) for r in (_pool_rows or rows)
                             for k in ("contract_id", "contract_no")])
            exist = {str(r.get("contract_id", "")) for r in (_pool_rows or rows)}
            cid = _alloc_cid(cid, exist)      # 撞号顺延：与导入共用同一条逻辑，别留第二份
        # 查重带「显示编号反推」：填 39 而台账已有 CY-0039 时，不能再长出一条重复合同。
        # 自动编号查**当前池全量**（`_pool_rows`），显式传编号仍只查当前库 ——
        # 导入脚本会按源表原编号写，两个池用同一个源编号是既有事实，不能拦。
        _dup_src = (_pool_rows if (not typed and _pool_rows) else rows)
        dup = _alias_hit(cid, (r.get("contract_id", "") for r in _dup_src))
        if dup is not None:
            if typed:
                same = "" if dup == cid else f"（台账键 {dup}）"
                return {"ok": False, "error": f"合同编号已存在: {cid}{same}"}
            return {"ok": False, "error": f"自动编号冲突: {cid}"}
        row = {k: str(data.get(k, "") or "") for k in cfg_cols}
        row["contract_id"] = cid
        if str(data.get("amount", "")).strip():
            row["amount"] = f"{Decimal(str(data['amount'])):.2f}"
        else:
            row["amount"] = ""
        # 2026-10-20：动态列值原样写入（未填即空）
        for k in ext_keys:
            row[k] = str(data.get(k, "") or "")
        # 2026-10-17：新增 12 栏也接受界面传入（全栏可填）—— 金额/整数列归一化，
        # 日期列按可得精度规范化（与导入/台账修改同口径），失败即留空不阻断登记。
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
        # 2026-11-06：所有栏非必填 —— 名称留空时自动命名，保证列表里认得出是哪条
        # 2026-11-27：名字里用**显示编号**（001），别把内部键 `CY-0001` 露给用户看
        if not str(row.get("name", "") or "").strip():
            row["name"] = f"未登记-{disp_contract_no(cid)}"
        # 2026-11-06 用户口径：「库里现有 145，新建就是 146」——
        # 序号留空时按**本库现有最大序号 + 1** 顺延（非数字序号忽略）。
        if not str(row.get("seq", "") or "").strip():
            _nums = [int(str(r.get("seq", "")).strip())
                     for r in rows if str(r.get("seq", "")).strip().isdigit()]
            row["seq"] = str((max(_nums) + 1) if _nums else 1)
        row.setdefault("dispute_clause", "LITIGATION")
        row.setdefault("status", "ACTIVE")
        if not row.get("cp_type"):
            row["cp_type"] = "ORGAN"
        row["source"] = "manual"      # 界面手动登记 → 主档序号后带「手」标（2026-10-16）
        row["company_id"] = _current_company_id()   # 2026-11-10 企业归属
        rows.append(row)
        repo.write_csv(path, L.merge_ledger_header(cfg_cols, path, ext_keys), rows)
    # 2026-10-15 用户口径：**不建证据专卷目录**（原件在现实里管理；主档数据 + 动作留痕已足够）。
    # 原 `(ROOT / "合同档案" / cid).mkdir(exist_ok=True)` 已删除
    # （2026-10-15 用户口径：原件现实管理，系统不再建合同档案目录）。
    return {"ok": True, "contract_id": cid, "auto_key": not typed}


def _next_node_id(cid: str, rows: list[dict], ref: int | str | None = None) -> str:
    """节点编号自动顺延：`{合同编号}#{合同id}-01`、`-02`…

    2026-11-16 用户口径：编号要**既能唯一区分、又能看出归属**。
    - 归属：前缀就是合同编号（人一眼看出是哪份合同）
    - 区分：`#12` 是合同内部主键 —— 源表有同编号的两份合同（009），
      带上 id 后 `...#12-01` 与 `...#250-01` 不会混
    只在**该合同自己的节点**里找空位，不再做全局判重。
    """
    tag = f"{cid}#{ref}" if ref not in (None, "", 0) else cid
    used = {str(r.get("node_id", "")) for r in rows}
    n = 1
    while f"{tag}-{n:02d}" in used:
        n += 1
    return f"{tag}-{n:02d}"


def _normalize_node_ids() -> int:
    """把节点编号规范成 `{合同编号}#{合同id}-{序号}`（幂等，已是新格式的跳过）。

    为什么需要：导入时合同 id 还没生成，节点只能先写 `{合同编号}-01`；
    合同落库后再补上 `#{id}`，这样同编号的两份合同（009）节点不再同名。
    收款明细与动作里的 node_id 一并同步，避免关联断掉。
    """
    try:
        import repo_db
    except Exception:
        return 0
    fixed = 0
    with repo_db.db.tx() as conn:
        cur = conn.cursor()
        for table, col in (("node", "node_id"), ("node_payment", "node_id"), ("action", "node_id")):
            cur.execute(
                f"UPDATE `{table}` t JOIN contract ct ON ct.id = t.contract_ref "
                f"SET t.`{col}` = CONCAT(ct.contract_id, '#', ct.id, '-', SUBSTRING_INDEX(t.`{col}`, '-', -1)) "
                f"WHERE t.`{col}` IS NOT NULL AND t.`{col}` <> '' AND t.`{col}` NOT LIKE '%#%'")
            fixed += cur.rowcount or 0
    return fixed


def api_add_receivable(data: dict) -> dict:
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 2026-10-20 用户口径：只强制「合同编号」（节点归属），金额/其余栏没填就留空（amount 空 → 0）。
    required = ["contract_id"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if data["contract_id"] not in {c.contract_id for c in _load_all()[1].contracts}:
        return {"ok": False, "error": "合同编号不存在"}
    try:
        due = date.fromisoformat(str(data["due_date"])) if str(data.get("due_date", "")).strip() else None
        amt = Decimal(_num_norm(str(data["amount"]))) if str(data.get("amount", "")).strip() else Decimal("0")
    except Exception:
        # 2026-12-01 QA：原来这里直接把异常拼进提示，用户填「abc」会看到
        # 「格式错误: [<class 'decimal.ConversionSyntax'>]」—— 改成说人话。
        return {"ok": False, "error": "金额或日期格式不正确（金额只能填数字，日期用日期选择器）"}
    # 2026-11-30 用户口径：节点金额不许为负。`api_update_receivable` 早就拦了，
    # **新增这条路原来没拦** —— 图 6/7 那个 ¥-11,000 的进度款就是这么进来的。
    # 注意：收款明细（node_payment）的负数仍允许，那是红冲/退款，不是这里。
    if amt < 0:
        return {"ok": False, "error": "金额不能为负数"}
    import csv as _csv
    # 2026-10-30：写到合同所在的库目录（手动建的合同落在「手工登记」库），
    # 不写池根 —— 池根在库模式下没有对应容器。
    _base = _pool_dir(_norm_pool(data.get("pool")))
    path = _base / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", _base)
    # 同 api_add_contract：整段持锁 + 原子写（并发下「自动顺延编号」也必须串行，否则会撞号）
    # 2026-11-16：**锁外**先解析合同主键 —— _load_all() 会触发 _ensure_ledger_files()，
    # 后者内部可能再取一次台账写锁；在锁内调用就是自己等自己（实测 30 秒后报
    # 「台账写锁等待超时」，新增节点接口整个挂掉）。
    _cid_now = str(data["contract_id"])
    _ref_guess = next((getattr(c, "id", None) for c in _load_all()[1].contracts
                       if c.contract_id == _cid_now), None)
    with L.ledger_write_lock():
        rows = repo.read_table(path, unscope=True)
        typed = str(data.get("node_id", "") or "").strip()
        nid = typed or _next_node_id(_cid_now, rows, _ref_guess)
        # 查重同样认显示编号写法：手输「39-01」而台账已有 CY-0039-01 → 判重，不再并存两个节点
        dup_nid = _alias_hit(nid, (r.get("node_id", "") for r in rows))
        if dup_nid is not None:
            same = "" if dup_nid == nid else f"（台账键 {dup_nid}）"
            return {"ok": False, "error": f"节点编号已存在: {disp_node_no(nid)}{same}"}
        # 2026-11-25 用户口径：预付款 / 结算 一个合同各只能有一个
        _kind = _node_single_kind(data.get("desc"))
        if _kind:
            _ref_now = _ref_guess or _contract_ref_of(_cid_now)
            _dup = _node_kind_conflict(rows, _ref_now, _kind)
            if _dup is not None:
                return _node_kind_dup_error(_kind, _dup)
        # 2026-11-12 口径「保存节点不再自动记为已收」：新节点一律 paid=0，
        # 收款只能由 node_payment 明细产出。**忽略**入参 paid_amount ——
        # 旧前端会传 amount（表格上没有「已收」输入框），等于把每个新节点记成已收，
        # 而明细表里一条记录都没有（2026-11-13 清理时发现，润达池/晨越池两处都有）。
        paid = Decimal("0")
        status = L.derive_node_status(due, amt, paid)
        # 2026-11-30：进度款自动编号（进度款1 / 进度款2 …），其它类型原样返回
        _desc_final = _node_auto_number(rows, _ref_guess, str(data.get("desc", "")))
        new_row = {"node_id": nid, "contract_id": data["contract_id"],
                   "desc": _desc_final, "amount": f"{amt:.2f}",
                   # 2026-11-04：界面新增的节点标 manual —— 合同「开票笔数」按
                   # 「源表值 + manual 节点数」算，导入生成的「合同款」不算。
                   "source": "manual",
                   "due_date": due.isoformat() if due else "",
                   "invoice_no": str(data.get("invoice_no", "") or ""),
                   "request_date": "", "status": status, "paid_amount": f"{paid:.2f}"}
        for k in ext_keys:                     # 动态列：未填即空
            new_row[k] = str(data.get(k, "") or "")
        rows.append(new_row)
        repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys), rows)
    return {"ok": True, "node_id": nid, "auto_id": not typed}


# 2026-11-25 用户口径：「尾款」改叫「结算」；**一个项目（合同）里预付款、结算各只能有一个**。
NODE_SINGLE_KINDS = ("预付款", "结算")

# 2026-11-30 用户口径：进度款可以有多笔，自动编号「进度款1 / 进度款2 / 进度款3」。
# 只在**新增**时编号 —— 编辑/改名不重编，否则改一次金额就把编号改掉了。
_NODE_AUTO_NUM_KINDS = ("进度款",)


def _node_auto_number(rows, ref, desc) -> str:
    """新增节点时给可重复的类型自动加序号。其它类型原样返回。

    规则（2026-11-30 用户口径「从 1 开始叠加」）：
        下一个序号 = max(本合同该类节点**条数**, 已有最大编号) + 1
    · 两条都没编号的「进度款」→ 下一条是「进度款3」（按条数走，符合"第 3 笔"）
    · 已有「进度款1/2/5」→ 下一条是「进度款6」（按最大编号走，绝不复用）
    · 一条都没有 → 「进度款1」
    只认 contract_ref 归户的行（两池同编号，按编号数会串）。
    """
    s = str(desc or "").strip()
    if s not in _NODE_AUTO_NUM_KINDS:
        return s
    r0 = str(ref or "")
    cnt = 0
    top = 0
    for r in rows or []:
        if str(r.get("contract_ref") or "") != r0:
            continue
        d = str(r.get("desc") or "").strip()
        if d == s:
            cnt += 1
            continue
        m = re.fullmatch(re.escape(s) + r"(\d+)", d)
        if m:
            cnt += 1
            top = max(top, int(m.group(1)))
    return f"{s}{max(cnt, top) + 1}"


def _node_single_kind(desc) -> str:
    """节点名称 → 「只能有一个」的类型；不是这两类返回空串。

    只认严格同名：前端下拉写入的就是干净值；「其他-预付款」属于「其他」，不参与唯一性
    （用户主动选了「其他」，责任在录入侧，这里不猜）。
    """
    s = str(desc or "").strip()
    return s if s in NODE_SINGLE_KINDS else ""


def _node_kind_conflict(rows, ref, kind, skip_nid="") -> dict | None:
    """同一合同是否已有该类型节点（skip_nid＝编辑时排除自己）。返回命中的行或 None。"""
    r0 = str(ref or "")
    for r in rows or []:
        if str(r.get("contract_ref") or "") != r0:
            continue
        if skip_nid and str(r.get("node_id") or "") == str(skip_nid):
            continue
        if _node_single_kind(r.get("desc")) == kind:
            return r
    return None


def _node_kind_dup_error(kind: str, row: dict) -> dict:
    nid = disp_node_no(str(row.get("node_id") or ""))
    return {"ok": False,
            "error": f"该项目已有「{kind}」节点（{nid}），一个合同只能有一个{kind}"}


def _node_rows_for(cid: str, pool: str = "ledger") -> tuple[list[dict], Path]:
    """取某合同所在池的应收表全部行 + 文件路径（写回要用）。"""
    base = _pool_dir(pool)
    # 节点可能落在某个库里 —— 先按合同反查所在库，再取该库的 receivables.csv
    d = _pool_dir(pool)
    path = d / "receivables.csv"
    # 库模式下 path 是「虚拟路径」，文件并不存在 —— 不能靠 exists() 判断
    rows = repo.read_table(path, unscope=True)
    return rows, path


def api_update_receivable(data: dict) -> dict:
    """修改一个应收节点（2026-10-30 用户口径：节点要能增删改查）。

    可改：名称 / 金额 / 到账日 / 已收金额 / 发票号。
    状态（未到期/逾期/已付清…）不让人手填，按金额与日期**重算**。
    允许把已收节点改小/改大 —— 录错了要能改（用户明确要求），改了只重算，不留痕。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "修改节点")
    if deny:
        return deny

    rows, path = _node_rows_for(cid, pool)
    hit = next((r for r in rows if str(r.get("node_id", "")) == nid), None)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{nid}"}

    desc = str(data.get("desc") if data.get("desc") is not None else hit.get("desc", "")).strip()
    if not desc:
        return {"ok": False, "error": "节点名称不能为空"}
    # 2026-11-25：把节点改名为 预付款/结算 时，同一合同也不能有第二个。
    # 本来就叫这个名字（只改金额/日期）不拦 —— 否则线上历史重复节点连金额都改不了。
    _kind = _node_single_kind(desc)
    if _kind and str(hit.get("desc") or "").strip() != _kind:
        _dup = _node_kind_conflict(rows, hit.get("contract_ref"), _kind, skip_nid=nid)
        if _dup is not None:
            return _node_kind_dup_error(_kind, _dup)

    raw_amt = data.get("amount")
    raw_amt = hit.get("amount", "") if raw_amt is None else raw_amt
    try:
        amt = Decimal(_num_norm(str(raw_amt))) if str(raw_amt).strip() else Decimal("0")
    except Exception:
        return {"ok": False, "error": f"金额格式错误：{raw_amt}"}
    if amt < 0:
        return {"ok": False, "error": "金额不能为负"}

    raw_due = data.get("due_date")
    raw_due = hit.get("due_date", "") if raw_due is None else raw_due
    due_s = _date_norm(str(raw_due)) if str(raw_due).strip() else ""
    if str(raw_due).strip() and not due_s:
        return {"ok": False, "error": f"到账日无法识别：{raw_due}"}

    # 2026-11-12 口径：已收金额由收款明细（node_payment）汇总，这里**不再接受手写**。
    # 2026-11-13 清理：旧前端把 paid_amount 回填成 amount → 改一次金额就把已收记成全额，
    # 而明细里没有对应记录。现在一律沿用行内原值，只改开票侧（名称/金额/开票日）。
    _paid_s = str(hit.get("paid_amount", "") or "").strip()
    try:
        paid = Decimal(_num_norm(_paid_s)) if _paid_s else Decimal("0")
    except Exception:
        paid = Decimal("0")

    due = date.fromisoformat(due_s) if due_s else None
    new_row = dict(hit)
    new_row.update({
        "desc": desc,
        "amount": f"{amt:.2f}",
        "due_date": due_s,
        "paid_amount": f"{paid:.2f}",
        "status": L.derive_node_status(due, amt, paid),
    })
    if data.get("invoice_no") is not None:
        new_row["invoice_no"] = str(data.get("invoice_no") or "")

    # 2026-11-12：把改动前的值带回去，操作日志显示「节点名称: A → B」。
    # 老行 `hit` 本来就在手上，直接比，不额外查库。
    _NODE_CN = {"desc": "节点名称", "amount": "金额", "due_date": "到账日",
                "paid_amount": "已收金额", "invoice_no": "发票号"}
    before: dict[str, str] = {}
    for _k in _NODE_CN:
        _ov = str(hit.get(_k, "") or "")
        _nv = str(new_row.get(_k, "") or "")
        if _ov != _nv:
            before[_k] = _ov
    applied = {k: str(new_row.get(k, "") or "") for k in before}

    with (L.ledger_write_lock(_pool_dir(pool)) if pool == "main" else L.ledger_write_lock()):
        cur = repo.read_table(path, unscope=True)
        out, found = [], False
        for r in cur:
            if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid:
                out.append({**r, **{k: new_row.get(k, r.get(k, "")) for k in r}})
                found = True
            else:
                out.append(r)
        if not found:
            return {"ok": False, "error": f"节点不存在：{nid}"}
        ext_keys = _ext_col_keys("receivables", path.parent)
        cols = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        repo.write_csv(path, cols, out)
    return {"ok": True, "node_id": nid, "status": new_row["status"],
            "before": before, "applied": applied,
            "labels": {k: _NODE_CN[k] for k in before}}


# ================================================================ 收款明细（2026-11-12）
# 设计文档：文档/节点改版设计_20261112.md
# 一个开票节点可挂**多条**收款记录；node.paid_amount 是这些明细的合计（冗余，供列表/统计读）。
#
# 硬规则：
#   · 禁止用 repo.write_csv 写 node 表 —— 它是整表删光重插，rows 为空时会清空全部节点；
#   · 明细与汇总必须在**同一个 db.tx()** 里改，否则出现"有收款记录但汇总没变"；
#   · 合同级派生值用现成的 _recalc_contract_money() 重算，不另写一套。

def _contract_ref_of(cid: str, ref=None):
    """合同编号 → contract.id（node 表用 contract_ref 关联）。查不到返回 None。

    2026-11-13：编号允许重复（源表就有两组），`WHERE contract_id=%s LIMIT 1` 永远取第一条。
    调用方手上如果有 `ref`（内部主键），必须传进来 —— 否则第二条同编号合同的收款
    会挂到第一条身上。
    """
    r0 = _ref_int(ref)
    if r0:
        return r0
    import repo_db
    r = repo_db.db.rows("SELECT id FROM contract WHERE contract_id=%s LIMIT 1", (cid,))
    return int(r[0]["id"]) if r else None


def _recompute_node_paid(cur, creg: int, nid: str, progress: str = "") -> tuple[str, str]:
    """按收款明细重算 node.paid_amount 并派生状态。**必须在事务内调用**。

    返回 (合计字符串, 状态)。节点不存在时返回 (合计, "")。
    """
    cur.execute("SELECT COALESCE(SUM(amount),0) AS s FROM node_payment "
                "WHERE contract_ref=%s AND node_id=%s", (creg, nid))
    _r = cur.fetchone()
    if _r is None:
        total = Decimal("0")
    else:
        _v = _r["s"] if isinstance(_r, dict) else _r[0]
        total = Decimal(str(_v if _v is not None else "0"))

    cur.execute("SELECT amount, due_date FROM node WHERE contract_ref=%s AND node_id=%s",
                (creg, nid))
    nrow = cur.fetchone()
    if nrow is None:
        return f"{total:.2f}", ""
    _amt, _due = (nrow["amount"], nrow["due_date"]) if isinstance(nrow, dict) else (nrow[0], nrow[1])
    amt = Decimal(str(_amt if _amt is not None else "0"))
    due = _due if isinstance(_due, date) else L.parse_date(_due)
    status = L.derive_node_status(due, amt, total, date.today(), progress or "")
    cur.execute("UPDATE node SET paid_amount=%s, status=%s "
                "WHERE contract_ref=%s AND node_id=%s",
                (f"{total:.2f}", status, creg, nid))
    return f"{total:.2f}", status


def _has_payment(cur, creg: int, nid: str) -> bool:
    """该节点有没有收款明细（判断"这笔已收是不是已经落成流水了"）。"""
    cur.execute("SELECT 1 FROM node_payment WHERE contract_ref=%s AND node_id=%s LIMIT 1",
                (creg, nid))
    return cur.fetchone() is not None


def _record_payment(cur, creg: int, nid: str, amount, paid_date=None,
                    note: str = "", created_by: str = "") -> tuple[str, str]:
    """**唯一**的「记一笔收款」入口：插明细 → 重算该节点已收/状态。

    必须在事务内调用（`cur` 必须是事务游标）。
    合同级金额**不在这里改** —— 调用方在事务提交后调 `_sync_contract_money`（单笔），
    或导入末尾调 `_sync_contract_money_bulk`（批量）。原因见 `_sync_contract_money`
    的 docstring：事务刚提交时读连接可能还在旧快照上，事务里重算会空转。

    为什么只留这一个入口（2026-11-14 用户口径，逐字）：
        「对，直接把这个期初改成登记收款，然后直接加到那个模块里面，
          不是有统一接口吗，把这个模块直接放到那里面就可以了」

    以前「已收」有**三个**写入口：导入直接写 `node.paid_amount`、旧接口
    `api_node_confirm` 直接写、新增收款写明细。三个入口＝三套口径，
    最终表现就是「已收自己消失」（11-14 实测 332.8 万）。
    现在：只有这里能插明细，只有 `_recompute_node_paid` 能改 `node.paid_amount`，
    所以节点的已收**结构上**必然等于它自己的明细合计 —— 不靠"记得同步"。
    """
    cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
    _p = cur.fetchone()
    progress = str((_p["progress"] if isinstance(_p, dict) else _p[0]) if _p else "") or ""
    cur.execute("INSERT INTO node_payment (contract_ref, node_id, amount, paid_date, "
                "note, created_by) VALUES (%s,%s,%s,%s,%s,%s)",
                (creg, nid, f"{Decimal(str(amount)):.2f}", paid_date or None,
                 note or None, created_by or None))
    return _recompute_node_paid(cur, creg, nid, progress)


def _record_opening_payments(items: list[dict],
                             note: str = "期初：导入时源表回款汇总（无逐笔日期）") -> int:
    """导入后，把源表的「已回款金额」按**统一收款入口**落成一条条期初明细。

    `items` = `[{contract_ref, node_id, amount}]`；已有明细的节点跳过（幂等）。
    一条事务批量写入 —— 既有统一入口的语义，又不必开 252 个事务。
    失败不抛（导入不能因为期初而整批失败），返回成功写入的条数。
    """
    if not items:
        return 0
    import repo_db
    created_count = 0
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                for item in items:
                    try:
                        creg = int(item.get("contract_ref") or 0)
                        nid = str(item.get("node_id") or "")
                        pay_amount = Decimal(str(item.get("amount") or "0"))
                    except Exception:
                        continue
                    if not creg or not nid or pay_amount <= 0:
                        continue
                    if _has_payment(cur, creg, nid):
                        continue
                    _record_payment(cur, creg, nid, pay_amount, None, note, "import")
                    created_count += 1
    except Exception:
        return created_count
    return created_count


def _payments_of(creg: int, nid: str) -> list[dict]:
    """某节点的收款明细（按到账日升序，同日按 id）。"""
    import repo_db
    rows = repo_db.db.rows(
        "SELECT id, amount, paid_date, note, created_by, created_at FROM node_payment "
        "WHERE contract_ref=%s AND node_id=%s ORDER BY paid_date, id", (creg, nid))
    out = []
    for r in rows:
        out.append({
            "id": int(r["id"]),
            "amount": f"{Decimal(str(r['amount'] if r['amount'] is not None else '0')):.2f}",
            "paid_date": str(r["paid_date"] or ""),
            "note": str(r["note"] or ""),
            "created_by": str(r["created_by"] or ""),
            "created_at": str(r["created_at"] or ""),
        })
    return out


def _rows_of_contract(rows: list[dict], ref=0, cid: str = "") -> list[dict]:
    """从一批台账行里挑出属于**某一份**合同的节点（2026-11-13）。

    编号允许重复（源表就有两组），所以优先比 `contract_ref`；行里没有它
    （CSV 回退 / 未迁移的老行）时才退回比编号 —— 那种情况下编号本身就是唯一的，口径不变。
    """
    _r = _ref_int(ref)
    if _r:
        return [r for r in rows if _ref_int(r.get("contract_ref")) == _r]
    if not cid:
        return []
    return [r for r in rows if str(r.get("contract_id", "")) == str(cid)]


# 合同金额汇总字段：写接口统一回给前端，抽屉按这一份原子更新，不再自己拿节点估合同已收。
# 口径 = `_recalc_contract_money` 写回合同表的那四列 + 基数（paid = 非质保节点已收合计），
# 与台账列表同一套节点口径；只读，不回写。
_MONEY_SUMMARY_COLS = ("amount", "paid_amount", "unpaid_by_invest",
                       "unpaid_by_contract", "collect_rate", "collect_rate_actual")


def _money_summary(crow: dict) -> dict:
    out = {}
    for k in _MONEY_SUMMARY_COLS:
        v = crow.get(k, "")
        out[k] = "" if v is None else str(v)
    return out


def _sync_contract_money(cid: str, pool: str, nid: str = "", new_paid: str = "", ref=0) -> dict:
    """收款变动后重算合同 4 个金额列，并回传重算后的合同金额汇总。

    `nid` / `new_paid`：刚改过的那个节点及其新合计。
    **必须传**——事务刚提交时，`repo` 的读连接可能还停在旧快照上，
    读到旧 paid_amount 会让重算是空转（2026-11-12 实测踩过：节点已 5001，合同仍 475669）。

    `ref`：合同内部主键（2026-11-13）。编号重复时必须传，否则重算会落到第一条同编号合同上。

    返回 `{"changed": [列名], "summary": {金额列: 值}}`。
    原返回裸 list 时前端只能等下一次全量刷新；现在写接口直接带 summary，
    抽屉可在同一次响应里更新，不用先画旧值再纠正。
    """
    # 必须按合同反查它所在的库 —— 直接 _pool_dir(pool) 在"库"模式下读不到这份合同，
    # crow 会取到 None，重算静默空转（2026-11-12 实测：节点已 5001，合同纹丝不动）。
    d = _pool_dir(pool)
    rows, _ = _node_rows_for(cid, pool)
    rows = _rows_of_contract(rows, ref, cid)
    if nid and new_paid != "":
        for r in rows:
            if str(r.get("node_id", "")) == nid:
                r["paid_amount"] = new_paid
    craw = repo.read_table(d / "contracts.csv", unscope=True)
    _r = _ref_int(ref)
    crow = next((r for r in craw
                 if (_ref_int(r.get("id")) == _r if _r else str(r.get("contract_id", "")) == cid)),
                None)
    if crow is None:
        return {"changed": [], "summary": {}}
    info = _recalc_contract_money(crow, rows, _r)
    if info.get("changed"):
        repo.write_csv(d / "contracts.csv",
                       L.merge_ledger_header(L.CONTRACT_COLS, d / "contracts.csv",
                                             _ext_col_keys("contracts", d)), craw)
    return {"changed": info.get("changed") or [], "summary": _money_summary(crow)}


# -------------- 「台账修改」改「已回款金额」怎么落地（2026-11-25 用户口径） --------------
# 用户原话：「台账修改是直接修改原数据的，不是搞节点」「重新算除了改动的其他都是正常的」。
#
# 导入时的真实链路：源表「已回款金额」→ 一条**期初回款明细**（`_record_opening_payments`，
# created_by='import'）→ 节点已收（`_recompute_node_paid` 按明细求和）→ 合同四列
# （`_sync_contract_money_bulk` 按节点求和）。所以「改源数据」的正确做法是**改那条期初明细**
# —— 等于把这一份的回款数重新导一遍；而不是追加一笔"调整流水"（那看起来像业务上又收了钱），
# 更不是只改 `contract.paid_amount`（那只是缓存列，界面/AI 一律按节点现算，改了没人认）。
# ⚠️ 只动三样：这一份合同的期初明细、这个节点的已收/状态、这一份合同的四列。
#    其余节点（预付款/进度款/质保金…）、其余合同、其余明细一律不碰。
_OPENING_PAY_BY = "import"
_OPENING_PAY_NOTE = "期初：导入时源表回款汇总（无逐笔日期）"
_OPENING_COND = "(created_by=%s OR note LIKE '期初%%')"


def _opening_node_of(cid: str, pool: str, ref=0):
    """找承载源表期初回款的那个节点 = 导入自动生成的「合同款」汇总节点。

    没有导入节点（这份合同只有手工节点）→ None：那种合同的已收就是各笔真实收款，
    不存在"源表那一份"，不该在台账修改里改。
    """
    try:
        rows, _ = _node_rows_for(cid, pool)
    except Exception:
        return None
    rows = _rows_of_contract(rows, ref, cid)
    imp = [r for r in rows if str(r.get("source") or "") != "manual"]
    if not imp:
        return None
    for r in imp:
        if str(r.get("desc") or "").strip() == SUMMARY_NODE_DESC:
            return r
    # 没有「合同款」汇总节点：只有唯一一条导入节点时，它就是这份合同的期初载体；
    # 多于一条（说明导入时被拆成了明细）→ 不敢猜，交给调用方报错，别把钱写到某个明细节点上。
    return imp[0] if len(imp) == 1 else None


def _plan_paid_edit(cid: str, pool: str, ref, target):
    """预检：把「已回款金额」改成 `target` 落不落得下去。返回 (方案, 错误)。

    期初应改成 = 目标已收 − 期间真实收款合计。算成负数说明用户填的数比真实流水还少，
    改期初救不了（只能去冲正那些收款）—— 直接拒绝并说清楚，不硬写。
    """
    try:
        tgt = Decimal(_num_norm(str(target)))
    except Exception:
        return None, f"回款金额格式不对：{target}"
    node = _opening_node_of(cid, pool, ref)
    if node is None:
        return None, ("这份合同没有唯一的导入期初节点（找不到「合同款」汇总节点），"
                      "已收请用节点里的收款维护")
    creg = _contract_ref_of(cid, ref)
    if creg is None:
        return None, f"找不到合同：{cid}"
    nid = str(node.get("node_id") or "")
    try:
        import repo_db as _rb
        rows = _rb.db.rows(
            "SELECT COALESCE(SUM(amount),0) AS s FROM node_payment "
            "WHERE contract_ref=%s AND node_id=%s AND NOT " + _OPENING_COND,
            (creg, nid, _OPENING_PAY_BY))
        real = Decimal(str(((rows[0] or {}).get("s") if rows else 0) or 0))
    except Exception as e:
        return None, f"读回款明细失败：{e}"
    opening_new = tgt - real
    if opening_new < 0:
        return None, (f"该节点已有真实收款 {real:.2f}，你填的 {tgt:.2f} 比它还少；"
                      f"要减少已收请到节点里冲正对应收款，台账修改只能改期初那一笔")
    return {"cid": cid, "pool": pool, "creg": creg, "nid": nid, "target": tgt,
            "real": real, "opening_new": opening_new}, None


def _apply_paid_edit(plan: dict) -> dict:
    """按 `_plan_paid_edit` 的方案落库：重写期初明细 → 重算该节点已收 → 重算合同四列。"""
    creg = int(plan["creg"])
    nid = str(plan["nid"])
    opening_new = Decimal(str(plan["opening_new"]))
    new_paid = "0.00"
    try:
        import repo_db as _rb
        with _rb.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("SELECT id FROM node_payment WHERE contract_ref=%s AND node_id=%s "
                            "AND " + _OPENING_COND + " ORDER BY id",
                            (creg, nid, _OPENING_PAY_BY))
                _rows = cur.fetchall() or []
                ids = [int((r["id"] if isinstance(r, dict) else r[0])) for r in _rows]
                if opening_new <= 0:
                    # 期初归零 → 不留下一条 0.00 的假流水
                    if ids:
                        cur.execute("DELETE FROM node_payment WHERE id IN ("
                                    + ",".join(["%s"] * len(ids)) + ")", tuple(ids))
                elif ids:
                    cur.execute("UPDATE node_payment SET amount=%s WHERE id=%s",
                                (f"{opening_new:.2f}", ids[0]))
                    rest = ids[1:]
                    if rest:      # 历史上若有多条期初，合并进第一条，避免合计虚高
                        cur.execute("DELETE FROM node_payment WHERE id IN ("
                                    + ",".join(["%s"] * len(rest)) + ")", tuple(rest))
                else:
                    cur.execute("INSERT INTO node_payment (contract_ref, node_id, amount, "
                                "paid_date, note, created_by) VALUES (%s,%s,%s,%s,%s,%s)",
                                (creg, nid, f"{opening_new:.2f}", None,
                                 _OPENING_PAY_NOTE, _OPENING_PAY_BY))
                new_paid, _st = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"写期初回款失败：{e}"}
    # 节点已收变了 → 该合同四列按节点重算（只这一份合同）
    try:
        _sync_contract_money(str(plan["cid"]), str(plan["pool"]), nid, new_paid, creg)
    except Exception as e:
        ACL.exc("_apply_paid_edit", e)
    return {"ok": True, "node_id": nid, "paid": new_paid,
            "opening": f"{opening_new:.2f}", "real": f"{Decimal(str(plan['real'])):.2f}"}


def _sync_contract_money_bulk(d: Path) -> int:
    """把某库**所有**合同的金额列按节点重算一次（导入末尾调用）。

    与单笔版 `_sync_contract_money` 同一口径 —— 都走 `_recalc_contract_money`，
    只是"读一次、全算、写一次"，避免 252 个合同各读写一遍。
    返回有改动的合同数。

    2026-11-14：配合「已收只认明细」——导入时节点已收先写 0，期初明细落库后
    由这里把合同级已收改回**推导值**（而不是继续抄源表那个数）。
    """
    import repo
    try:
        contract_rows = repo.read_table(d / "contracts.csv", unscope=True)
        node_rows = repo.read_table(d / "receivables.csv", unscope=True)
    except Exception:
        return 0
    if not contract_rows:
        return 0
    changed_count = 0
    for contract_row in contract_rows:
        try:
            result = _recalc_contract_money(contract_row, node_rows,
                                            _ref_int(contract_row.get("id")))
        except Exception:
            continue
        if result.get("changed"):
            changed_count += 1
    if changed_count:
        try:
            repo.write_csv(d / "contracts.csv",
                           L.merge_ledger_header(L.CONTRACT_COLS, d / "contracts.csv",
                                                 _ext_col_keys("contracts", d)), contract_rows)
        except Exception:
            return 0
    return changed_count


def api_node_payment_add(data: dict) -> dict:
    """POST /api/node_payment_add —— 新增一条收款记录（点一次「确认收款」＝记一笔）。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "登记收款")
    if deny:
        return deny

    # 空金额不允许；0 和负数允许（红冲/退款），前端已确认
    raw_amt = data.get("amount")
    if raw_amt is None or str(raw_amt).strip() == "":
        return {"ok": False, "error": "请填写到账金额"}
    try:
        amt = Decimal(_num_norm(str(raw_amt)))
    except Exception:
        return {"ok": False, "error": f"金额格式错误：{raw_amt}"}

    paid_date = _date_norm(str(data.get("paid_date") or "")) or date.today().isoformat()
    note = str(data.get("note") or "").strip()[:255]
    creg = _contract_ref_of(cid, data.get("ref"))
    if creg is None:
        return {"ok": False, "error": f"合同不存在：{cid}"}
    me = auth.get_request_user() or {}

    import repo_db
    # 2026-11-18 修数据漏洞：原来不校验节点是否存在就直接写 node_payment。
    # 实测给一个不存在的 node_id（S-1#1-02）记 120 元，接口回 ok、钱写进明细，
    # 但合同已收是按节点算的，节点查不到 → 这笔钱在界面上凭空消失，
    # 等哪天建了同编号的节点又会突然冒出来。这里先挡住。
    _node_hit = repo_db.db.rows(
        "SELECT 1 FROM node WHERE contract_ref=%s AND node_id=%s", (creg, nid))
    if not _node_hit:
        return {"ok": False, "error": f"节点不存在：{nid}（可能已被删除，请刷新页面后重试）"}
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 2026-11-14：改走唯一入口 `_record_payment`（插明细 + 重算节点已收）
                total, status = _record_payment(cur, creg, nid, amt, paid_date, note,
                                                str(me.get("name") or ""))
    except Exception as e:
        return {"ok": False, "error": f"登记收款失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payment_edit(data: dict) -> dict:
    """POST /api/node_payment_edit —— 修改某条收款（金额 / 日期 / 备注）。"""
    try:
        pid = int(data.get("payment_id") or 0)
    except Exception:
        pid = 0
    if not pid:
        return {"ok": False, "error": "缺少收款记录编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)

    import repo_db
    hit = repo_db.db.rows(
        "SELECT p.contract_ref, p.node_id, c.contract_id FROM node_payment p "
        "JOIN contract c ON c.id=p.contract_ref WHERE p.id=%s", (pid,))
    if not hit:
        return {"ok": False, "error": "收款记录不存在"}
    creg = int(hit[0]["contract_ref"])
    nid = str(hit[0]["node_id"])
    cid = str(hit[0]["contract_id"])
    deny = _guard_contract_write(cid, _pool_dir(pool), "修改收款")
    if deny:
        return deny

    sets, args = [], []
    if data.get("amount") is not None and str(data.get("amount")).strip() != "":
        try:
            amt = Decimal(_num_norm(str(data.get("amount"))))
        except Exception:
            return {"ok": False, "error": f"金额格式错误：{data.get('amount')}"}
        sets.append("amount=%s")
        args.append(f"{amt:.2f}")
    if data.get("paid_date") is not None:
        pd = _date_norm(str(data.get("paid_date") or ""))
        if not pd:
            return {"ok": False, "error": "到账日无法识别"}
        sets.append("paid_date=%s")
        args.append(pd)
    if data.get("note") is not None:
        sets.append("note=%s")
        args.append(str(data.get("note") or "").strip()[:255] or None)
    if not sets:
        return {"ok": False, "error": "没有要修改的内容"}

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("UPDATE node_payment SET " + ", ".join(sets) + " WHERE id=%s",
                            tuple(args + [pid]))
                total, status = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"修改失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payment_del(data: dict) -> dict:
    """POST /api/node_payment_del —— 删除某条收款，汇总随之回退。"""
    try:
        pid = int(data.get("payment_id") or 0)
    except Exception:
        pid = 0
    if not pid:
        return {"ok": False, "error": "缺少收款记录编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)

    import repo_db
    hit = repo_db.db.rows(
        "SELECT p.contract_ref, p.node_id, c.contract_id FROM node_payment p "
        "JOIN contract c ON c.id=p.contract_ref WHERE p.id=%s", (pid,))
    if not hit:
        return {"ok": False, "error": "收款记录不存在"}
    creg = int(hit[0]["contract_ref"])
    nid = str(hit[0]["node_id"])
    cid = str(hit[0]["contract_id"])
    deny = _guard_contract_write(cid, _pool_dir(pool), "删除收款")
    if deny:
        return deny

    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT progress FROM contract WHERE id=%s", (creg,))
                _p = cur.fetchone()
                progress = str((_p["progress"] if isinstance(_p, dict) else _p[0])
                               if _p else "") or ""
                cur.execute("DELETE FROM node_payment WHERE id=%s", (pid,))
                total, status = _recompute_node_paid(cur, creg, nid, progress)
    except Exception as e:
        return {"ok": False, "error": f"删除失败：{e}"}

    _sync = _sync_contract_money(cid, pool, nid, total, creg)
    return {"ok": True, "paid_amount": total, "status": status,
            "payments": _payments_of(creg, nid),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


def api_node_payments(q: dict | None = None) -> dict:
    """GET /api/node_payments?contract=[&node=] —— 收款明细。

    不传 `node` → 返回该合同**全部节点**的明细（按 node_id 分组）。
    节点弹窗一次请求就能拿到整页数据，不必每个节点调一次。
    """
    q = q or {}
    cid = str(q.get("contract") or "").strip()
    nid = str(q.get("node") or "").strip()
    if not cid:
        return {"ok": False, "error": "缺少合同编号", "payments": [], "by_node": {}}
    if _ledger_denied():
        return {"ok": False, "error": "无权查看", "payments": [], "by_node": {}}
    # 🚨 2026-11-14 修：这里原来写的是 `data.get("ref")` —— 本函数没有 `data` 这个变量
    # （入参叫 `q`），NameError → 接口 500 → 前端 catch 后显示「还没有收款记录」。
    # 后果：收款明细**从来没显示过**（11-13 加 ref 时写错的），用户看到的是"已收金额有、
    # 但一条记录都没有"。改成 `q`。
    creg = _contract_ref_of(cid, q.get("ref"))
    if creg is None:
        return {"ok": False, "error": f"合同不存在：{cid}", "payments": [], "by_node": {}}

    if nid:
        items = _payments_of(creg, nid)
        total = sum((Decimal(p["amount"]) for p in items), Decimal("0"))
        return {"ok": True, "payments": items, "total": f"{total:.2f}",
                "count": len(items), "by_node": {nid: items}}

    import repo_db
    rows = repo_db.db.rows(
        "SELECT node_id, id, amount, paid_date, note, created_by, created_at "
        "FROM node_payment WHERE contract_ref=%s ORDER BY node_id, paid_date, id", (creg,))
    by_node: dict[str, list] = {}
    for r in rows:
        by_node.setdefault(str(r["node_id"]), []).append({
            "id": int(r["id"]),
            "amount": f"{Decimal(str(r['amount'] if r['amount'] is not None else '0')):.2f}",
            "paid_date": str(r["paid_date"] or ""),
            "note": str(r["note"] or ""),
            "created_by": str(r["created_by"] or ""),
            "created_at": str(r["created_at"] or ""),
        })
    return {"ok": True, "by_node": by_node, "payments": [], "total": "0.00",
            "count": len(rows)}


def api_delete_receivable(data: dict) -> dict:
    """删除一个应收节点（2026-10-30）。允许删已收款的节点 —— 录错要能纠正。

    ⚠️ 只删记录，**不删 COS 里的凭证文件**（密钥无删除权限）；
    留下的文件由 check_orphans.py 定期列出，人工清理。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    nid = str(data.get("node_id", "") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少 合同编号 或 节点编号"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    deny = _guard_contract_write(cid, _pool_dir(pool), "删除节点")
    if deny:
        return deny

    rows, path = _node_rows_for(cid, pool)
    target = next((r for r in rows if str(r.get("node_id", "")) == nid), None)
    if target is None:
        return {"ok": False, "error": f"节点不存在：{nid}"}
    paid = _dec_or_zero(target.get("paid_amount"))

    with (L.ledger_write_lock(_pool_dir(pool)) if pool == "main" else L.ledger_write_lock()):
        cur = repo.read_table(path, unscope=True)
        out = [r for r in cur
               if not (str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid)]
        if len(out) == len(cur):
            return {"ok": False, "error": f"节点不存在：{nid}"}
        ext_keys = _ext_col_keys("receivables", path.parent)
        cols = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        repo.write_csv(path, cols, out)

    # 🚨 2026-11-20 修复：`write_csv` 的差集删除现在有护栏（本次行数 ≥ 库内现有行数才删），
    # 删单条时 out 比库里少一行，护栏认为「这是局部写，别删别人」→ 节点根本没删掉，
    # 接口却回 ok（实测：删 CY-JL-2019-001#1-02 后库里还在，节点数 251 不变）。
    # 删除是明确意图，这里按 (合同, 节点) 精确删，不依赖差集逻辑。
    try:
        import repo_db as _rdb_del
        _creg_del = _contract_ref_of(cid, data.get("ref"))
        # 2026-11-25 修「假成功」：原来 `_contract_ref_of` 拿到错的 ref（或 None）时
        # DELETE 影响 0 行，接口照样回 ok:true —— 实测传 ref=303 删 ref=1 的节点，
        # 库里行还在，前端/脚本都以为删掉了。现在 0 行就是失败，明确报错。
        if _creg_del is None:
            return {"ok": False, "error": f"找不到合同：{cid}"}
        with _rdb_del.db.tx() as _c1:
            with _c1.cursor() as _cur1:
                _cur1.execute("DELETE FROM node WHERE contract_ref=%s AND node_id=%s",
                              (_creg_del, nid))
                if int(_cur1.rowcount or 0) <= 0:
                    raise RuntimeError(f"库里没有这条节点（{nid}，contract_ref={_creg_del}），未删除任何行")
    except Exception as e:
        return {"ok": False, "error": f"节点删除失败：{e}"}

    # 2026-11-18：节点删了，它的收款明细必须一起删 —— 否则 node_payment 里留着孤儿行，
    # 这笔钱既不在节点上（合同已收按节点算，会凭空变少），也不算丢，属于最难查的那种账。
    # 删了多少条如实回给前端，用户至少能看到"连带删掉了几笔收款"。
    _pay_deleted = 0
    try:
        import repo_db as _rdb
        _creg = _contract_ref_of(cid, data.get("ref"))
        if _creg is not None:
            with _rdb.db.tx() as _conn:
                with _conn.cursor() as _cur:
                    _cur.execute("DELETE FROM node_payment WHERE contract_ref=%s AND node_id=%s",
                                 (_creg, nid))
                    _pay_deleted = int(_cur.rowcount or 0)
    except Exception:
        _pay_deleted = 0
    # 2026-11-18 实测：删掉带收款的节点后，合同表里存着的 paid_amount 没重算
    # （接口是现算所以显示对，但库里那列还是旧值，驾驶舱/工作台读列就会多算）。
    # 这里补一次回写，与"记收款/改节点"走同一个函数。
    _sync = {"changed": [], "summary": {}}
    try:
        _creg2 = _contract_ref_of(cid, data.get("ref"))
        _sync = _sync_contract_money(cid, pool, "", "", _creg2 or 0)
    except Exception as e:
        ACL.exc("api_delete_receivable", e)
    return {"ok": True, "node_id": nid, "removed_paid": f"{paid:.2f}",
            "removed_payments": _pay_deleted,
            "had_attachment": bool(str(target.get("paid_attachment") or "").strip()),
            "money_synced": _sync["changed"], "contract_summary": _sync["summary"]}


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
# 导入时每份合同自动生成的汇总节点名。若该合同又被手动拆成明细节点，这条汇总节点
# 就是重复口径（见 contract_brief 的未付合计与前端 visibleNodes）。
SUMMARY_NODE_DESC = L.SUMMARY_NODE_DESC


def _is_retention(desc: str) -> bool:
    """节点是否质保金。判据在 `ledger.is_retention`（2026-11-25 收口，别在这里另写一份）。"""
    return L.is_retention(desc)


def _dec_or_zero(v) -> Decimal:
    try:
        return Decimal(_num_norm(v) or "0")
    except Exception:
        return Decimal("0")


def _ref_int(v) -> int:
    """内部主键容错转 int（2026-11-13）。

    合同编号允许重复，一切「要精确到某一条合同」的地方都必须传 `contract.id`。
    入参可能来自 JSON（int）、query（str）、CSV 行（str），非法值一律返 0 = 没传。
    """
    s = str(v if v is not None else "").strip()
    return int(s) if s.isdigit() else 0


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


def api_add_nodes_batch(data: dict) -> dict:
    """一次给一份合同登记 / **改写**多个应收节点（「新增应收节点」卡的保存入口）。

    校验（用户口径）：除质保金外各节点金额之和 **必须等于** 该合同的「实际合同额」($amount)，
    不等 → 整单不创建并回报差额。质保金不计入合计，也不参与校验。

    2026-10-22 用户口径：「已经添加过的节点再次选择就同步出来可以增删改查，增删改查以后
    数据状态也要更新」→ 节点项可带 `node_id`：
      · `node_id` 为空 → 新建（编号按 `{合同}-NN` 顺延）；
      · `node_id` 有值且命中该合同已有节点 → **就地改写** desc/amount/due_date，
        `status` 按新金额与新已收重算（`derive_node_status`），`paid_amount` 保留不清零；
      · 入参里没出现的已有节点（前端点 × 删掉的）→ **删除该行**，但**已收款节点拒绝删除**
        （钱已经收了，删节点会让合同金额对不上账）。
    ⚠️ 必须显式传 `sync=1` 才走「删除未出现节点」的差集逻辑 —— 老调用方（只新建）保持原行为。
    整段持池锁 + 原子落盘。
    """
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}       # 2026-11-10：支持企业自建池（p3、p4…）
    if pool == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    # 2026-10-24：按「这条合同实际所在的目录」定位 —— 只认池根会在「整个池」视图下报「合同不存在」
    cid_in = str(data.get("contract_id") or "").strip()
    d = _pool_dir(pool)
    items = data.get("nodes") or []
    sync = str(data.get("sync") or "").strip() in ("1", "true", "yes", "on")
    if not cid_in:
        return {"ok": False, "error": "合同编号为空"}
    if not isinstance(items, list):
        return {"ok": False, "error": "nodes 必须是数组"}
    # 2026-10-22 用户口径：「如果提交的是空白的就恢复到没有提交过节点的状态，
    # 就是默认一个节点的那个状态」→ 允许 nodes 为空（配合 sync=1 = 删光明细节点，
    # 让该合同退回导入时那条汇总「合同款」）。空提交时跳过合计校验。
    if not items and not sync:
        return {"ok": False, "error": "至少要有 1 个应收节点"}
    # 2026-10-23：先判权限再动节点
    deny = _guard_contract_write(cid_in, d, "修改")
    if deny:
        return deny
    # 2026-11-19：节点审核分支已删除。原因：能走到这里的角色（超管/企管/经营部）
    # 全都在 SEE_ALL_ROLES 里，永远不会触发；只读身份（领导/片区/负责人）在
    # SCOPE_WRITE 就被 403 挡住，也到不了这里。留着只是死代码，容易误以为还有审批环节。
    if pool == "main":
        _ensure_pool_files()
    cpath = d / "contracts.csv"
    # ⚠️ 这里在写锁之外读、后面要整表写回 → 必须 unscope，否则会把不可见的合同行删掉
    crow_list = _read_csv_dicts(cpath, unscope=True)
    # 2026-11-13：优先按**内部主键**定位。编号允许重复（源表就有两组），
    # 只按编号找会命中第一条，导致「改 A 的节点、写到 B 身上」。
    ref_in = _ref_int(data.get("ref"))
    if ref_in:
        crow = next((r for r in crow_list if _ref_int(r.get("id")) == ref_in), None)
        if crow is None:
            return {"ok": False, "error": f"所选池里没有编号为 {ref_in} 的合同（可能已被删除，请刷新）"}
        hit = str(crow.get("contract_id") or "")
    else:
        hit = _alias_hit(cid_in, (r.get("contract_id", "") for r in crow_list))
        if hit is None:
            return {"ok": False, "error": f"所选池里没有合同「{cid_in}」"}
        # 2026-11-13：编号重复时只按编号无法判断改的是哪一份 —— 宁可直接拒绝，
        # 也不能"取第一条"悄悄写到另一份合同上（那会改错金额、还能把别人的节点删掉）。
        _same = [r for r in crow_list if str(r.get("contract_id", "")) == hit]
        if len(_same) > 1:
            return {"ok": False,
                    "error": f"编号「{hit}」对应 {len(_same)} 份合同，无法确定改哪一份。"
                             f"请从台账表格点「节点」按钮进入后再保存（那里会带上内部编号）。"}
        crow = next(r for r in crow_list if str(r.get("contract_id", "")) == hit)
    _ref_now = _ref_int(crow.get("id"))
    total = _dec_or_zero(crow.get("amount"))
    if total <= 0:
        return {"ok": False,
                "error": "该合同的「实际合同额」为空或 0，无法校验节点合计（请先补实际合同额）"}

    parsed: list[dict] = []
    for n, it in enumerate(items, start=1):
        desc = str(it.get("desc") or "").strip()
        if not desc:
            return {"ok": False, "error": f"第 {n} 个节点没有名称"}
        raw_amt = str(it.get("amount") or "").strip()
        if not raw_amt:
            return {"ok": False, "error": f"节点「{desc}」没有填金额"}
        try:
            amt = Decimal(_num_norm(raw_amt))
        except Exception:
            return {"ok": False, "error": f"节点「{desc}」金额格式错误：{raw_amt}"}
        if amt < 0:
            return {"ok": False, "error": f"节点「{desc}」金额不能为负"}
        due_raw = str(it.get("due_date") or "").strip()
        due_s = _date_norm(due_raw) if due_raw else ""
        if due_raw and not due_s:
            return {"ok": False, "error": f"节点「{desc}」应付日无法识别：{due_raw}"}
        parsed.append({"node_id": str(it.get("node_id") or "").strip(),
                       "desc": desc, "amount": amt, "due": due_s,
                       "retention": _is_retention(desc)})

    s_non = sum((p["amount"] for p in parsed if not p["retention"]), Decimal("0"))
    # 2026-10-30 用户口径：节点是**实收记录**，合计与合同额不一致是常态
    # （工程款分批到账、金额还会变），所以不再拒绝保存，只在返回里带差额让前端提示。
    _mismatch = None
    if s_non != total and parsed:
        _mismatch = {"sum": f"{s_non:.2f}", "total": f"{total:.2f}",
                     "diff": f"{s_non - total:.2f}"}
    if False and s_non != total and parsed:
        # 先给更好懂的提示：如果这次要删掉的节点里有「已收款」的，说明失败根源是它删不掉
        # （用户会以为是自己金额填错，实际是钱已经收了不能删）。只在 sync 差集模式下判断。
        if sync:
            rp0 = d / "receivables.csv"
            old = [r for r in (_read_csv_dicts(rp0))
                   if str(r.get("contract_id", "")) == hit]
            kept = {str(p["node_id"]) for p in parsed if p["node_id"]}
            paid_left = [str(r.get("node_id", "")) for r in old
                         if str(r.get("node_id", "")) not in kept
                         and (_dec_or_zero(r.get("paid_amount")) > 0
                              or str(r.get("status", "")) == "PAID")]
            if paid_left:
                return {"ok": False,
                        "error": f"有已收款的节点不能删除（{', '.join(paid_left)}），"
                                 f"所以剩余合计 {s_non:,.2f} ≠ 实际合同额 {total:,.2f}"
                                 f"（差 {s_non - total:+,.2f}）。",
                        "blocked": paid_left,
                        "sum": f"{s_non:.2f}", "total": f"{total:.2f}"}
        diff = s_non - total
        return {"ok": False,
                "error": f"除质保金外各节点合计 {s_non:,.2f} ≠ 实际合同额 {total:,.2f}"
                         f"（差 {diff:+,.2f}），未创建任何节点",
                "sum": f"{s_non:.2f}", "total": f"{total:.2f}", "diff": f"{diff:.2f}"}

    rpath = d / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", d)
    lock = L.ledger_write_lock(d) if pool == "main" else L.ledger_write_lock()
    today = date.today()
    with lock:
        rows = _read_csv_dicts(rpath)
        # 2026-11-13：按内部主键圈定"本合同的节点"。只比编号会把另一条同编号合同的
        # 节点也算进来 —— 差集删除时会被当"未出现"删掉，改金额时会被合计进去。
        mine = _rows_of_contract(rows, _ref_now, hit)
        by_id = {str(r.get("node_id", "")): r for r in mine}
        # 入参里要保留的已有节点（差集删除用）
        keep_ids: set[str] = set()
        created, updated = [], []
        for p in parsed:
            nid_in = p["node_id"]
            real = None
            if nid_in:
                real = nid_in if nid_in in by_id else _alias_hit(nid_in, by_id.keys())
                if real is None:
                    return {"ok": False,
                            "error": f"节点「{p['desc']}」的编号 {nid_in} 不属于本合同，"
                                     f"可能是别处已删除，请刷新后重试"}
            due = L.parse_date(p["due"]) if p["due"] else None
            if real is not None:
                # ---- 改写已有节点：保留 paid_amount，状态按新金额重算 ----
                r = by_id[real]
                paid = _dec_or_zero(r.get("paid_amount"))
                r["desc"] = p["desc"]
                r["amount"] = f"{p['amount']:.2f}"
                r["due_date"] = due.isoformat() if due else ""
                r["status"] = L.derive_node_status(due, p["amount"], paid, today,
                                                  str(crow.get("progress", "") or ""))
                keep_ids.add(real)
                updated.append(real)
                continue
            # ---- 新建节点 ----
            nid = _next_node_id(hit, rows, _ref_now)
            new_row = {"node_id": nid, "contract_id": hit, "contract_ref": _ref_now,
                       "desc": p["desc"],
                       "amount": f"{p['amount']:.2f}",
                       "due_date": due.isoformat() if due else "",
                       "invoice_no": "", "request_date": "",
                       "status": L.derive_node_status(due, p["amount"], Decimal("0"), today,
                                                      str(crow.get("progress", "") or "")),
                       "paid_amount": "0.00"}
            for k in ext_keys:
                new_row.setdefault(k, "")
            rows.append(new_row)
            keep_ids.add(nid)
            created.append(nid)

        removed: list[str] = []
        blocked: list[str] = []
        if sync:
            # 差集删除：本合同下、入参没保留的节点。已收款的一律不动（钱已经收了）。
            # ⚠️ 2026-10-22 用户口径：「提交空白的就恢复到没有提交过节点的状态，就是默认
            #    一个节点的那个状态」→ 允许删光明细后**重新生成**导入时那条汇总「合同款」
            #    （只在明细全删完、且该合同本来有汇总节点的场景）。
            drop = [r for r in mine if str(r.get("node_id", "")) not in keep_ids]
            # 2026-10-27 用户口径：「原有的 PDF 在节点变化以后存入第一个节点里面而不是丢弃」
            # → 先把被删节点上的凭证名收集起来，稍后挂到本合同第一个节点。
            _orphan_atts: list[str] = []
            for _r in drop:
                for _nm in str(_r.get(NODE_ATTACH_COL) or "").split(ATTACH_SEP):
                    _nm = _nm.strip()
                    if _nm and _nm not in _orphan_atts:
                        _orphan_atts.append(_nm)
            for r in drop:
                nid = str(r.get("node_id", ""))
                if _dec_or_zero(r.get("paid_amount")) > 0 or str(r.get("status", "")) == "PAID":
                    blocked.append(nid)
                    continue
                removed.append(nid)
            if removed:
                dead = set(removed)
                rows = [r for r in rows if str(r.get("node_id", "")) not in dead]
            # 2026-11-12 定稿（T1）：删光就是删光，**不再自动补回**「合同款」汇总节点。
            # 新模型里"这个合同还没开票"本身就是有效状态；凭空补一条会让人以为删不掉，
            # 而且那条节点没有对应的真实开票。

        # 2026-10-27：被删节点的收款凭证统一挂到本合同**第一个**节点，文件本身不删
        if sync and _orphan_atts:
            _alive = _rows_of_contract(rows, _ref_now, hit)
            if _alive:
                _first = _alive[0]
                _cur = [x.strip() for x in str(_first.get(NODE_ATTACH_COL) or "").split(ATTACH_SEP) if x.strip()]
                for _nm in _orphan_atts:
                    if _nm not in _cur:
                        _cur.append(_nm)
                _first[NODE_ATTACH_COL] = ATTACH_SEP.join(_cur)
                if NODE_ATTACH_COL not in ext_keys:
                    ext_keys.append(NODE_ATTACH_COL)

        # sync=1 时声明「本合同的节点由本次集合决定」——
        # 若该合同的行被删空，rows 里就没有它的行，存储层无法从行推断出要删谁（2026-11-13 实测）。
        repo.write_csv(rpath, L.merge_ledger_header(L.RECEIVABLE_COLS, rpath, ext_keys), rows,
                       replace_scope={"contract_refs": [_ref_now]}
                       if (sync and _ref_now) else None)

        # 合同侧 4 个金额列同步（2026-10-22）：节点增删改后统一重算，见 _recalc_contract_money
        info = _recalc_contract_money(crow, rows, _ref_now)
        if info["changed"]:
            repo.write_csv(cpath, L.merge_ledger_header(L.CONTRACT_COLS, cpath,
                                                           _ext_col_keys("contracts", d)),
                               crow_list)
            money_synced = info["changed"]
        else:
            money_synced = []
    msg = ""
    if sync and not parsed and blocked:
        msg = (f"已收款的节点不能删除（{', '.join(disp_node_no(x) for x in blocked)}），"
               f"其余已清空。要退回到默认汇总节点，需先处理这些已收款节点。")
    return {"ok": True, "pool": pool, "contract_id": hit,
            "nodes": created, "count": len(created),
            "updated": updated, "removed": removed,
            # 字段保留只为兼容前端旧判断，恒 False（2026-11-13 起不再自动补回汇总节点）
            "summary_restored": False,
            # 合计与合同额的差额（2026-10-30）：不一致不再拦，改成带回去让前端提示
            "mismatch": _mismatch,
            "blocked": blocked, "sync": sync, "message": msg,
            "money_synced": money_synced}


def _recalc_contract_money(crow: dict, nodes: list[dict], ref=0) -> dict:
    """节点状态变化后，**统一重算**合同那 4 个金额列（2026-10-22 用户口径）。

    用户原话：「节点状态变化后已回款/未回款/回款率/回款率实际，这四列数据对应的项目是要变化的」。

    ⚠️ 旧实现是**增量减法**（`旧未收 - 本次delta`，且负值按 0 截断），有两个硬伤：
      · 已收金额会被"节点合计"覆盖，而源表「已回款金额」口径可能与节点合计不同 →
        越确认越偏离（曾出现已回款 58,098,405.53 / 回款率 245.37% 这种不可能的数）；
      · `unpaid_by_*` 一旦被截到 0 就再也回不去，后续重算全是错的。
    现在改成**以节点为唯一依据的幂等重算**，反复确认/改金额结果都一样：

      · `paid_amount`    = 该合同**非质保**节点 `paid_amount` 之和；
      · `unpaid_by_contract` / `unpaid_by_invest` = 对应基数 − paid_amount，**不小于 0**；
        基数为空或 0 时留空（不编造）；原值为空表示源表没这列 → 保持空。
      · `collect_rate` / `collect_rate_actual` = paid_amount / 基数（保留 6 位小数）。
        基数取值（2026-11-09 口径，与 `contract_brief` 一致）：
        `collect_rate` 用 `amount`（实际合同额），缺失才回落 `amount_cy` / `amount_all`；
        `collect_rate_actual` 只用 `amount`，没有就不算（叫「实际」就不拿晨越金额兜底）。
      · **质保金节点不参与以上任何计算**（用户口径「质保金缴纳不影响金额」）。
    返回改动了哪些列，供调用方回报。"""
    mine = _rows_of_contract(nodes, ref, crow.get("contract_id", ""))
    paid_total = sum((_dec_or_zero(r.get("paid_amount")) for r in mine
                      if not _is_retention(r.get("desc", ""))), Decimal("0"))
    changed: list[str] = []

    def putv(col, val):
        old = str(crow.get(col, "") or "").strip()
        # 2026-11-21：原值是文字（「待定」「按实际结算」）→ **不覆盖**。
        # 用户口径是「有文字就不联动」：系统悄悄把人家写的话换成数字，等于把备注吃了，
        # 而且用户再也看不出这格曾经是"还没定"。要联动请自己把值改回数字。
        if old:
            try:
                Decimal(old.replace(",", ""))
            except (ValueError, ArithmeticError):
                return
        new = "" if val is None else str(val)
        if old != new:
            crow[col] = new
            changed.append(col)

    putv("paid_amount", f"{paid_total:.2f}")

    # 未收款两列：基数 − 已收（原值为空 → 源表没这列，保持空；不凭空补数）
    for col, base_cols in (("unpaid_by_invest", ("amount",)),
                           ("unpaid_by_contract", ("amount_cy", "amount_all", "amount"))):
        # 2026-11-16：去掉「原值为空就不动」——那本是防"源表没这列时凭空补数"，
        # 但实际导致导入后这两列永远为空（源表未映射），库里查不到未收款。
        # 现在只要基数算得出就写回；基数无值时才留空（不编造）。
        base = Decimal("0")
        for bc in base_cols:
            base = _dec_or_zero(crow.get(bc))
            if base > 0:
                break
        if base <= 0:
            continue                       # 基数为 0/空 → 算不出，保留原值（不编造）
        left = base - paid_total
        if left < 0:
            left = Decimal("0")
        putv(col, f"{left:.2f}")

    # 回款率：分母取值口径同上；原值为空 → 保持空
    # 2026-11-09：回款率分母改为实际合同额优先（与 contract_brief 的 collect_rate 一致）
    for col, base_cols in (("collect_rate", ("amount", "amount_cy", "amount_all")),
                           ("collect_rate_actual", ("amount",))):
        # 同上：能算就写回，不再因"原值为空"跳过
        base = Decimal("0")
        for bc in base_cols:
            base = _dec_or_zero(crow.get(bc))
            if base > 0:
                break
        if base <= 0:
            continue
        putv(col, f"{(paid_total / base):.6f}")
    return {"paid_total": paid_total, "changed": changed}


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


def _header_map_file(d=None) -> Path:
    """表头快照文件路径 —— **每个池各一份**（2026-10-23 修正）。

    原实现全局只有一份，注释理由写的是「两个池共用同一张导入表头」。
    用户实测反驳了这个前提：润达池导入的是全过程明细表、晨越池导入的是项目收款分析表，
    两池表头本来就不同；全局一份会**互相覆盖**，导致登记卡的栏位跟选哪个池无关
    （用户原话：「这模块你和我说本来就是池映射？」）。
    现在按池各自落一份：`台账/_header_map.json` 与 `台账/主表池/_header_map.json`。
    """
    base = Path(d) if d is not None else L.LEDGER_DIR
    return base / "_header_map.json"


# ============================================================ 表头字典入库（2026-11-14，C2）
# 用户口径（逐字）：「如果你推荐要修，并且能说出个所以然来就允许你修」。
# 为什么必须搬走：这份字典是「源表哪一列 = 系统哪个字段、排第几」的唯一依据。
# 它以前只在 `_header_map.json` 里 —— 文件丢了/坏了，系统**不会报错**，只是
# 驾驶舱的「项目现实进度」「项目类型」全空、登记卡栏位全空。合同数据在库里，
# 字典在文件里，两者不同生共死，这就是隐患。
# 现在：唯一真相源 = `header_map` 表（lib_id, idx, raw, std, field）；
# 文件只在 CSV 兼容模式下兜底（`HTCS_DB=csv`），MySQL 模式下一行都不读。

def _header_map_in_db() -> bool:
    """表头字典是否走数据库 —— 与存储层同一个开关（`HTCS_DB=mysql`）。"""
    try:
        import repo
        return bool(repo.db_mode())
    except Exception:
        return False


def _scope_of_dir(dir_path=None) -> tuple[str, str]:
    """表目录 → (池 key, 企业)。**「路径 → 作用域」的唯一入口**。

    2026-11-27 库概念下线：原来是 `_lib_id_of_dir()`（目录 → lib.id），一池一库时
    这一步等于把池名绕一圈再查回来，纯冗余。现在直接得到 (池, 企业)，
    `header_map` / `ext_col` 都按这对键读写。
    """
    import repo_db
    base = Path(dir_path) if dir_path is not None else L.LEDGER_DIR
    try:
        pool = repo_db.pool_of(base / "contracts.csv")
    except Exception:
        pool = "ledger"
    return pool, repo_db.pool_scope(pool)


def _load_header_map(d=None) -> dict:
    """读表头快照 → {标准列: [源表头原文, ...]}。缺失 / 损坏 / 形状不对 → {}（绝不抛错）。

    2026-11-14：MySQL 模式唯一来源是 `header_map` 表；文件分支仅给 CSV 兼容模式。
    2026-11-27：作用域从 lib_id 换成 (企业, 池)。
    """
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool:
            return {}
        try:
            where, args = ["std IS NOT NULL", "pool_key=%s"], [pool]
            if cid:
                where.append("company_id=%s")
                args.append(cid)
            rows = repo_db.db.rows(
                "SELECT std, raw FROM header_map WHERE " + " AND ".join(where)
                + " ORDER BY idx, id", tuple(args))
        except Exception:
            return {}
        out: dict[str, list[str]] = {}
        for row in rows:
            std_name = str(row.get("std") or "").strip()
            raw_name = str(row.get("raw") or "").strip()
            if std_name and raw_name:
                out.setdefault(std_name, []).append(raw_name)
        return out
    try:
        with _header_map_file(d).open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    cols = data.get("columns") if isinstance(data, dict) else None
    if not isinstance(cols, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in cols.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, list):
            out[k] = [str(x) for x in v]
        else:
            out[k] = [str(v)] if v else []
    return out


def _load_raw_headers(d=None) -> list[dict]:
    """读导入表**全量原始表头** → `[{idx, raw, std}]`（按源表列序，含未映射到台账的列）。

    这是「卡片全量渲染」（2026-10-17 用户口径）的数据源：两张表卡片要按
    **导入表表头**全量露栏，而不是只露能写台账的那几栏。
    `std` = 该列命中的台账标准列名（未命中 = ""）；`raw` = 源表表头原文。
    缺失 / 损坏 / 形状不对 → `[]`（沿用附属文件容错优先，绝不抛错）。
    兼容旧快照（v1 无 `raw_headers`）→ 用 `columns` 反推（只剩已映射列，顺序按首次出现）。

    2026-11-14：MySQL 模式唯一来源是 `header_map` 表；文件分支仅给 CSV 兼容模式。
    """
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool:
            return []
        try:
            where, args = ["pool_key=%s"], [pool]
            if cid:
                where.append("company_id=%s")
                args.append(cid)
            rows = repo_db.db.rows(
                "SELECT idx, raw, std FROM header_map WHERE " + " AND ".join(where)
                + " ORDER BY idx, id", tuple(args))
        except Exception:
            return []
        out: list[dict] = []
        for row in rows:
            raw_name = str(row.get("raw") or "").strip()
            if not raw_name:
                continue
            out.append({"idx": int(row.get("idx") or 0), "raw": raw_name,
                        "std": str(row.get("std") or "")})
        return out
    try:
        with _header_map_file(d).open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    rhs = data.get("raw_headers")
    if isinstance(rhs, list):
        for item in rhs:
            if not isinstance(item, dict):
                continue
            raw = str(item.get("raw", "") or "").strip()
            if not raw:
                continue
            try:
                idx = int(item.get("idx", len(out)))
            except Exception:
                idx = len(out)
            out.append({"idx": idx, "raw": raw, "std": str(item.get("std", "") or "")})
        if out:
            return out
    # 兼容 v1：无 raw_headers → 由 columns 反推（只含已映射列）
    cols = data.get("columns")
    if isinstance(cols, dict):
        for std, names in cols.items():
            if not isinstance(std, str):
                continue
            vals = names if isinstance(names, list) else ([names] if names else [])
            for nm in vals:
                nm = str(nm or "").strip()
                if nm:
                    out.append({"idx": len(out), "raw": nm, "std": std})
    return out


def _save_header_map(cols: list[tuple[int, str]], header_row: list[str], source: str = "",
                     d=None) -> list[str]:
    """把本次导入的表头并入本库的「列档案」；返回告警列表（**不再静默失败**）。

    - `cols`       = `_map_columns` 的产物 `[(列位置, 标准列)]`
    - `header_row` = 表头行原文（用它把「标准列」还原成用户看得懂的源表头）

    ⚠️ 2026-11-23 重写（原因见下），三条不变量：
      ① **`idx` 只表示展示顺序，不再是源表物理列号**。多工作表导入全部落进同一个库
         （server.py:9352 起），不同 sheet 的物理列号本来就不可比；旧代码把旧 `idx`
         原样留下，于是同一 `idx` 上挂两列（实测：idx=4 =「项目来源」+「建设单位联系人」）。
         现在改为「库内首次出现顺序」稳定分配，永不复用、永不冲突。
      ② **本函数不再编动态列 key（`xN`）**。key 的唯一来源是 `ext_col` 注册表
         （`_ext_cols_from_header` 分配、只增不减）。旧的 `dynamic_index` 按列表顺序重编号，
         与注册表两套规则；只要表头少一列/换顺序，`header_map.field` 就整体错位一格
         （实测 3/3 条不一致），界面显示名挂到别人的列上。`field` 列现在**停写**，
         读路径也已改为查 `ext_col`（`L.ext_col_map`）。
      ③ 合并只按**归一化表头名**去重：本次出现的列以本次为准（原文、标准列升级），
         本次没出现的列**保留**（分批导入同一张表不能把前一批的列弄丢）。

    同名列：同一张表里两列都叫「备注」时，映射只认第一列，第二条返回告警；
    值不会丢 —— `_ext_cols_from_header` 会给第二列单独分配 key。
    """
    warns: list[str] = []
    std_by_idx = {idx: std for idx, std in cols}
    # ---- 本次表头：按列序整理，同名列只登记第一条
    cur_rows: list[dict] = []
    seen_label: dict[str, int] = {}
    for i, cell in enumerate(header_row or []):
        raw = str(cell).strip()
        if not raw:
            continue
        key = _hkey_raw(raw) or raw
        if key in seen_label:
            warns.append(f"表头有重复列名「{raw}」（第 {seen_label[key] + 1} 列与第 {i + 1} 列）："
                         f"列映射只认第一列，第二列按独立数据列保存，值不会丢")
            continue
        seen_label[key] = i
        cur_rows.append({"raw": raw, "std": std_by_idx.get(i, "")})
    if not cur_rows:
        return warns

    # ---- 与已有列档案合并
    prev = _load_raw_headers(d)
    prev_by_key: dict[str, dict] = {}
    for r in prev:
        prev_by_key.setdefault(_hkey_raw(r.get("raw", "")) or str(r.get("raw") or ""),
                               {"idx": int(r.get("idx") or 0),
                                "raw": str(r.get("raw") or ""),
                                "std": str(r.get("std") or "")})
    next_idx = max([r["idx"] for r in prev_by_key.values()], default=-1) + 1
    merged: list[dict] = []
    for row in cur_rows:
        key = _hkey_raw(row["raw"]) or row["raw"]
        old = prev_by_key.pop(key, None)
        if old is not None:
            old["raw"] = row["raw"]                       # 原文以本次为准（换行/写法可能变了）
            if row["std"]:
                old["std"] = row["std"]                   # 本次升级成标准列 → 记住
            merged.append(old)
        else:
            merged.append({"idx": next_idx, "raw": row["raw"], "std": row["std"]})
            next_idx += 1
    merged.extend(prev_by_key.values())                   # 本批没出现的列：保留
    merged.sort(key=lambda r: r["idx"])                   # 稳定排序，保持历史顺序

    # ---- 不变量①：idx 必须唯一。历史脏数据（重复列序）在这里就地自愈
    if len({r["idx"] for r in merged}) != len(merged):
        for i, r in enumerate(merged):
            r["idx"] = i
        warns.append("表头列序存在重复（历史脏数据），已按首次出现顺序重新编号")

    # ---- 幂等：内容没变就不写
    if merged == [{"idx": int(r.get("idx") or 0), "raw": str(r.get("raw") or ""),
                   "std": str(r.get("std") or "")} for r in prev]:
        return warns

    # 2026-11-14：MySQL 模式写 `header_map` 表（唯一真相源），不再落 json 文件。
    # 行 = 源表一列：idx（库内展示序号）/ raw（原名）/ std（标准列，动态列为 NULL）/
    # field（**停写**：动态列 key 只认 ext_col 注册表，这里一律 NULL）。
    if _header_map_in_db():
        import repo_db
        pool, cid = _scope_of_dir(d)
        if not pool or not cid:
            return warns + ["表头映射未保存：定位不到所属池，本次导入的列名可能显示不对"]
        # 2026-11-23：`field` 不再由本函数编号，但**必须保留历史值** ——
        # 回退到 1.2.133 时旧代码仍读 `field`，清成 NULL 会让动态列取值全空
        # （表现就是「状态全变待审核」，也就是我们要修的那个症状）。
        prev_field: dict[str, str] = {}
        _scope_sql = "company_id=%s AND pool_key=%s"
        try:
            for _r in repo_db.db.rows(
                    f"SELECT raw, field FROM header_map WHERE {_scope_sql} "
                    "AND field IS NOT NULL", (cid, pool)):
                prev_field[str(_r["raw"])] = str(_r["field"])
        except Exception:
            prev_field = {}
        header_rows = [(cid, pool, r["idx"], r["raw"][:255], (r["std"] or None),
                        prev_field.get(r["raw"]))
                       for r in merged if r["raw"]]
        try:
            with repo_db.db.tx() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"DELETE FROM header_map WHERE {_scope_sql}", (cid, pool))
                    if header_rows:
                        cur.executemany(
                            "INSERT INTO header_map (company_id, pool_key, idx, raw, std, field) "
                            "VALUES (%s,%s,%s,%s,%s,%s)", header_rows)
                    # 2026-11-27：`lib.source_file` 不再记录（用户口径：导入来源不要了）。
                    # 一池一库时它本来就只能存「最近一次导入的文件名」，没有决策价值。
        except Exception as exc:
            # 不再 `except: pass` —— 写失败必须让用户看见（这次故障就是脏了没人知道）
            return warns + [f"表头映射未写入（{type(exc).__name__}: {exc}）："
                            f"本批数据的列名可能与源表不一致，请把这条反馈给管理员"]
        try:
            _STD_OF_HDR_CACHE.clear()
            # 2026-11-24：动态列 key 的缓存搬到了 ledger（按库缓存），一并失效
            L.clear_ext_col_cache()
        except Exception:
            pass
        return warns

    # CSV 兼容模式（已下线，保留兜底）：columns 由 merged 反推
    columns: dict[str, list[str]] = {}
    for r in merged:
        if r["std"]:
            columns.setdefault(r["std"], []).append(r["raw"])
    payload = {"version": 2, "imported_at": datetime.now().isoformat(timespec="seconds"),
               "source": str(source or ""), "columns": columns, "raw_headers": merged}
    try:
        L.write_text_atomic(_header_map_file(d),
                            json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        return warns + [f"表头映射未写入（{type(exc).__name__}: {exc}）"]
    return warns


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

def _ext_cols_from_header(table: str, header_row: list[str], mapped_idxs: set[int],
                          ledger_dir: Path | None = None) -> list[dict]:
    """表头里「未映射到标准列」的列 → 动态列规格 `[{key,label,idx}]`（按列序）。

    同 label 复用已注册 key（跨批次/跨文件稳定，值可被同名整行刷新正确覆盖）；
    新 label 分配 `x{全局递增序号}`。返回的 key 就是台账列名（写盘 / 读 / 筛统一用它）。
    `ledger_dir`：动态列注册表所在目录（润达池 / 晨越池各一份，2026-10-20 双池隔离）。
    """
    if not header_row:
        return []
    cur = L.load_ext_cols(ledger_dir)
    # 2026-10-23 修复：label 比对必须**去掉所有空白（含换行）**。
    # 原来用原始 label 比对，于是同一列只因源表里换行位置不同就被当成两列：
    #   「项目概况\n（规模）」→ x10 ；「项目概况（规模）」→ x39 ；「项目概况」→ x49
    #   「中标通知书时间」→ x12 ；「中标通\n知书时间」→ x34
    # 用户实测：源表 22 个表头，导入后变成 66 个 —— 就是这种重复注册累积出来的。
    def _nk(s) -> str:
        return re.sub(r"\s+", "", str(s or ""))

    label2key: dict[str, str] = {}
    maxn = 0
    for items in cur.values():
        for it in items:
            label2key.setdefault(_nk(it.get("label")), str(it.get("key", "") or ""))
            m = re.fullmatch(r"x(\d+)", str(it.get("key", "") or ""))
            if m:
                maxn = max(maxn, int(m.group(1)))
    out: list[dict] = []
    used_in_batch: set[str] = set()
    for idx, cell in enumerate(header_row):
        raw = str(cell or "").strip()
        if not raw or idx in mapped_idxs:
            continue
        nk = _nk(raw)
        key = label2key.get(nk)
        # 2026-11-23：同一张表里两列同名（如两个「备注」）→ 第二列**必须单独一个 key**。
        # 原来复用同一个 key，第二列的值会直接覆盖第一列（实测：两列都拿到 x3，静默丢数据）。
        # 现在第二列新分配一个 key：值各自保留，界面上两列同名由导入结果里的告警提示。
        if not key or nk in used_in_batch:
            maxn += 1
            key = f"x{maxn}"
            label2key.setdefault(nk, key)      # 首条登记；重复出现的不覆盖首条
        used_in_batch.add(nk)
        out.append({"key": key, "label": raw, "idx": idx})
    return out


def _register_ext_cols(table: str, specs: list[dict], ledger_dir: Path | None = None) -> None:
    """把新发现的动态列合并进注册表（只增不减；已有 key 不动）。附属产物，失败静默。"""
    if not specs:
        return
    data = L.load_ext_cols(ledger_dir)
    items = list(data.get(table, []))
    have = {str(it.get("key", "") or "") for it in items}
    changed = False
    for sp in specs:
        k = str(sp.get("key", "") or "")
        if not k or k in have:
            continue
        items.append({"key": k, "label": str(sp.get("label", "") or ""),
                      "col_index": int(sp.get("idx", 0) or 0)})
        have.add(k)
        changed = True
    if changed:
        data[table] = items
        L.save_ext_cols(data, ledger_dir)


def _ext_col_keys(table: str, ledger_dir: Path | None = None) -> list[str]:
    """某张表已注册的动态列 key（按列序）。

    2026-10-22：`receivables` 的「收款凭证」列 (`paid_attachment`) 是系统自建列、
    不在导入注册表里 —— 但它必须出现在写盘表头里，否则 `write_csv_atomic` 按表头取值时
    会把它整列丢掉（上传凭证 → 列写不进 CSV）。这里显式并入。"""
    keys = [it["key"] for it in L.ext_cols_of(table, ledger_dir)]
    if table == "receivables" and NODE_ATTACH_COL not in keys:
        keys.append(NODE_ATTACH_COL)
    return keys


def _ext_keys_set(table: str, ledger_dir: Path | None = None) -> set[str]:
    """某张表已注册的动态列 key 集合（供「写回白名单」判定）。"""
    return set(_ext_col_keys(table, ledger_dir))



# 「字段也是同步导入的表格的，就是表头有的修改节点里面也有对应的栏」——
#   修改模块露出的栏目 = 该合同在导入时**实际映射到的标准列**（映射真源见 _HEADER_ALIASES）。
# 2026-10-17 用户口径（推翻上一版「只读」）：
#   「都改成可填的 …… 其他栏都支持手动更改数据，更改完数据以后点击同步就会同步到该项目」
#   → 台账扩列到源表全量表头（`L.CONTRACT_COLS` 29 列），下表 18 栏**全部可编辑可写回**。
#   「自动填入」只发生在「项目名称」栏：选中项目 → 其余栏自动回填该合同当前值。
EDITABLE_COLS: tuple[str, ...] = (
    "name", "counterparty", "cp_type", "amount", "sign_date", "delivery_date",
    "acceptance_date", "pay_term_days", "interest_clause", "dispute_clause",
    "arbitrator", "status", "amount_type", "progress",
    # 2026-10-17 新增 12 栏 —— 与导入表 18 栏一一对应（台账 `CONTRACT_COLS` 已同步扩列）。
    "seq", "proj_type", "amount_all", "amount_cy", "paid_amount", "invoice_unpaid",
    "unpaid_by_contract", "unpaid_by_invest", "collect_rate", "collect_rate_actual",
    "invoice_count", "zone",
    # 2026-10-23：责任人 —— 三级权限的判据之一（项目负责人只看自己录入的）
)
# 主键与「程序自己维护的列」不开放修改：contract_id 是主键；
# source 是导入/手动的来源标记（改了会污染「手」标与统计口径）。
_EDIT_READONLY_COLS = ("contract_id", "source")
# 由金额/节点**推导**出来的四列（2026-11-25 用户口径「一份数据、别处引用」）：
# 它们永远是「合同额 − 已收」和「已收 ÷ 合同额」的函数，写在合同表上也会被下次重算覆盖，
# 手填只会得到"改了没反应"。界面上按只读回显（`editable=False` → 前端画在只读区），
# 接口也一并拒绝写（界面拦得住 ≠ 接口拦得住）。
_DERIVED_MONEY_COLS = ("unpaid_by_contract", "unpaid_by_invest",
                       "collect_rate", "collect_rate_actual")
EDIT_COL_CN: dict[str, str] = {
    "name": "项目名称", "counterparty": "甲方全称", "cp_type": "业主类型",
    "amount": "合同金额", "sign_date": "签订日期", "delivery_date": "交付日期",
    "acceptance_date": "验收合格日", "pay_term_days": "约定付款期限",
    "interest_clause": "逾期利率条款", "dispute_clause": "争议解决方式",
    "arbitrator": "仲裁机构", "status": "合同状态", "amount_type": "金额性质",
    "progress": "项目进度",
    # 中文名一律取**源表头原文**（用户从那张表来，两卡显示名必须一致）。
    "seq": "序号", "proj_type": "项目类型", "amount_all": "全部合同金额",
    "amount_cy": "晨越合同金额", "paid_amount": "已回款金额",
    "invoice_unpaid": "已开票未回款",
    "unpaid_by_contract": "未收款金额（依据合同额）",
    "unpaid_by_invest": "未收款金额（依据实际投资额）",
    "collect_rate": "回款率", "collect_rate_actual": "回款率（实际）",
    "invoice_count": "开票笔数", "zone": "所属片区",
}
# 「台账里已有值的去重列表」表达不出全部合法取值的枚举列 → 补上固定预设（并集）。
# 用户口径：这些栏「只支持自定义搜索选择 + ▾ 二级菜单按钮选择」，预设即菜单里的常选项。
# 2026-11-23：`zone` **已从这里移除** —— 片区改为动态字典（见 `_zone_values`），
# 合法值只来自合同数据本身，不再有固定清单。
EDIT_PRESET_VALUES: dict[str, list[str]] = {
    "cp_type": ["ORGAN（机关/事业单位）", "PUBLIC_INST（事业单位）",
                "LARGE_ENT（大型企业）", "SME（中小微企业）"],
    "dispute_clause": ["LITIGATION（诉讼）", "ARBITRATION（仲裁）"],
    "status": ["ACTIVE（在管）", "CLOSED（已结）"],
    "amount_type": ["固定", "暂定"],
    "progress": ["在建", "在建且停工", "未开工", "已完工待验收", "已完待验收",
                 "完工待验收", "已完工有竣工报告", "已完有竣工报告", "已竣工验收",
                 "已完工等决算", "项目已完结", "项目取消", "？"],
    "pay_term_days": ["30", "60", "90", "120", "180"],
}


def _edit_code(v: str) -> str:
    """把「ACTIVE（在管）」这类带中文注释的展示值还原成落盘码 `ACTIVE`。"""
    s = str(v or "").strip()
    if "（" in s and s.endswith("）"):
        return s.split("（", 1)[0].strip()
    return s


def _zone_values(company_id: str = "", limit: int = 2000) -> list[str]:
    """本企业合同里**实际出现过**的片区值（去重，按使用次数降序）。

    2026-11-23 用户口径：片区不再是固定 8 项 ——
      · 清空按导入生成：没有合同用到的片区就不存在；
      · 各企业一套，互不相干；
      · 设置页**只读展示**，不提供改名/合并；
      · 手动改某条合同的片区 → 设置页自动就有（因为列表就是从这里算的）。

    这就是单一事实源：片区集合 = 合同数据的投影，**不另建表、不另存一份**。
    任何"同步"动作都不需要，改一次到处生效是结构保证。
    """
    cid = str(company_id or "").strip() or _current_company_id()
    try:
        import repo_db
        if cid:
            rows = repo_db.db.rows(
                "SELECT zone, COUNT(*) AS n FROM contract "
                "WHERE company_id=%s AND zone IS NOT NULL AND zone<>'' "
                "GROUP BY zone ORDER BY n DESC, zone LIMIT %s", (cid, limit))
        else:
            # 超管 / 未登录上下文：跨企业汇总（仅用于下拉候选，不参与权限判断）
            rows = repo_db.db.rows(
                "SELECT zone, COUNT(*) AS n FROM contract "
                "WHERE zone IS NOT NULL AND zone<>'' "
                "GROUP BY zone ORDER BY n DESC, zone LIMIT %s", (limit,))
        return [str(r["zone"]) for r in rows if str(r.get("zone") or "").strip()]
    except Exception:
        return []


def _edit_display(field: str, raw: str) -> str:
    """台账原值 → 界面展示值：枚举列挂上预设里的中文注释（`ACTIVE` → `ACTIVE（在管）`）。"""
    v = str(raw or "").strip()
    if not v:
        return ""
    code = _edit_code(v).lower()
    for p in EDIT_PRESET_VALUES.get(field, []):
        if _edit_code(p).lower() == code:
            return p
    return v


def _edit_resolve(cid: str, path: Path, pool: bool = False) -> str | None:
    """输入编号 → 台账里的**真实主键**（别名归一）。

    `39` / `001` / 旧键 `CY-0039` 都归一到同一条合同（自动编号现在就是纯数字 039）。
    解析不出 → `None`。露栏与回显**共用**这一条解析，保证两处看到的是同一行。
    """
    try:
        db = _read_csv_dicts(path)
    except Exception:
        return None
    hit_func = _alias_hit      # 2026-11-28：两池编号体系统一，别名反推共用一套
    return hit_func(cid, (r.get("contract_id", "") for r in db))


def _edit_fields_for_contract(cid: str, path: Path, pool: bool = False) -> tuple[list[str], dict]:
    """这个合同能改哪些栏 —— **导入多少表头就露多少表头**（用户 2026-10-16 逐字口径）。

    露栏 = `EDITABLE_COLS` ∩ 导入表头快照（`台账/_header_map.json` 的键）。
    全局一条规则，**不按行来源区分**（主档 + 手动登记行 + 重名池同一口径）。

    兜底：快照缺失（从没导入过）或交集为空 → 退化为全量 `EDITABLE_COLS`
    （宁可多露不可少露，绝不因附属文件缺失把人锁死）。
    `name` 是「自动填入」的触发栏，无论快照如何都必须在。

    `pool=True` → 键按重名池规则匹配（`re1` / `re-1` / `RE1`）。
    """
    try:
        db = _read_csv_dicts(path)
    except Exception:
        return list(EDITABLE_COLS), {}
    hmap = _load_header_map(Path(path).parent)   # 2026-10-23：快照按本池读
    # 2026-10-23 用户口径：「无需兜底……我要的是纯净式映射栏」。
    # 纯映射：映射到过的标准列才露，没导入就是空；不退化全量、不强制塞 name。
    fields = [c for c in EDITABLE_COLS if c in hmap]
    hit_func = _alias_hit      # 2026-11-28：两池编号体系统一，别名反推共用一套
    hit = hit_func(cid, (r.get("contract_id", "") for r in db))
    row = next((r for r in db if str(r.get("contract_id", "")) == hit), None) if hit else None
    if row is None:
        return fields, {}
    return fields, {k: _edit_display(k, row.get(k, "")) for k in fields}


def _edit_resolve_soft(cid: str, path: Path, pool: bool = False) -> str:
    """解析失败 → 回原输入（让上游能原样报「合同不存在」）。"""
    return _edit_resolve(cid, path, pool) or str(cid or "").strip()


# ============================================ 卡片全量渲染（2026-10-17 用户口径）
# 用户原话：「这两个栏也是导入表的表头映射，现在缺失了很多栏」→「都改成可填的」。
# 「新增合同登记」与「台账修改」两张卡片都按**导入表全量表头**露栏；
# 台账已扩列到源表全量表头（`L.CONTRACT_COLS` 29 列）→ 18 栏**全部可编辑、全部可写回**，
# 不再有「只读展示」栏。值一律取台账 `contracts.csv` 对应标准列（经 `_edit_display`）。

def _edit_all_fields_for_contract(cid: str, path: Path, pool: bool = False) -> list[dict]:
    """按**所选池的真实表头**给出栏位规格 + 当前值（供卡片全量渲染）。

    每个元素：`{key, label, std, editable, value, raw_label}`；全栏可编辑、可写回。

    2026-10-21 修复（用户口径：「两池表头不一样，字段栏必须跟着池换」）：
      ① 标准栏 = 全量 `EDITABLE_COLS`（26 个），不再只露导入快照映射到的那几个
         —— 两个池的 CSV 里本来就有这些列，晨越池（无动态列）也能全栏登记/修改；
      ② 动态列**只认所选池自己注册的**（`ext_cols_of(..., Path(path).parent)`）：
         润达池 x1…x31 在册 → 露出；晨越池从没注册过 → 0 个；
      ③ 快照里既没映射到标准列、又不是本池注册动态列的源表头 → 不属于这个池，**不露**
         （旧版在这里返回 editable=False 的容错栏，导致晨越池卡上出现一堆润达池专属栏）。
    label：标准栏优先用源表头原文（快照映射到的），没有 → `EDIT_COL_CN` 中文名。
    """
    # 2026-10-23：快照按**本池**读（原来全局一份，两池互相覆盖）
    _pdir = Path(path).parent
    raw = _load_raw_headers(_pdir)
    hmap = _load_header_map(_pdir)
    try:
        db = _read_csv_dicts(path)
    except Exception:
        db = []
    hit_func = _alias_hit      # 2026-11-28：两池编号体系统一，别名反推共用一套
    hit = hit_func(cid, (r.get("contract_id", "") for r in db)) if cid else None
    row = next((r for r in db if str(r.get("contract_id", "")) == hit), None) if hit else None

    def _lv(std: str) -> str:
        return _edit_display(std, row.get(std, "")) if row is not None else ""

    raw_of_std = {it["std"]: it["raw"] for it in raw if it.get("std")}
    # 2026-10-23 用户口径（第三次，最终）：
    # 「无需兜底知道吗，这是自主产物，而我要的是纯净式映射栏」。
    # → **纯映射**：本池表头快照里映射到过的标准列才露，映射为空就是空（0 栏）。
    #   不做「没导入就退化成全量 27 栏」的兜底 —— 那会凭空造出源表里根本没有的栏目。
    #   也不再强制插入 `name`：`name` 同样要由映射产生。
    _std_keep = [c for c in EDITABLE_COLS if c in hmap]
    out = [{"key": c, "label": raw_of_std.get(c) or EDIT_COL_CN.get(c, c), "std": c,
            "editable": c not in _DERIVED_MONEY_COLS,
            "derived": c in _DERIVED_MONEY_COLS,
            "raw_label": raw_of_std.get(c, ""), "value": _lv(c)}
           for c in _std_keep]
    have = {f["key"] for f in out}
    # 2026-10-21 二次修复（用户：「这个池里面很多表头都是我表格里没有的」）：
    # 注册表 `_ext_cols.json` 是**只增不减**的持久 schema —— 历史上导入过别的表（各片区表 /
    # 另一份表头写法略异的表）时登记过的 key，本池 CSV 里**根本没有这一列**（实证：润达池
    # 注册了 36 个动态列 x1–x36，而 contracts.csv 表头只有 x1–x31，x32–x36 是幽灵列），
    # 卡片上却照样露出来 → 用户看到一堆自己表里不存在的表头。
    # 处置：① 只露本池 CSV 表头里**真实存在**的动态列；② 与已露栏**同名**（仅换行/空格差异，
    # 如 x12「中标通知书\n时间」与 x34「中标通知书时间」）的不重复露。
    head = set(L._csv_header(path))
    seen_label: dict[str, str] = {}
    for c in EDITABLE_COLS:
        seen_label.setdefault(re.sub(r"\s+", "", raw_of_std.get(c) or EDIT_COL_CN.get(c, c)), c)
    for it in L.ext_cols_of("contracts", Path(path).parent):
        key = it["key"]
        if key in have:
            continue
        if head and key not in head:
            continue                     # 幽灵列：注册过但本池表里没有 → 不露
        lbl = it["label"] or key
        nrm = re.sub(r"\s+", "", lbl)
        if nrm in seen_label:
            continue                     # 与已露栏同名（仅空白差异）→ 不重复露
        seen_label[nrm] = key
        out.append({"key": key, "label": lbl, "std": "",
                    "editable": True, "raw_label": lbl, "value": _lv(key)})
        have.add(key)
    return out


def _import_field_spec(pool: str = "ledger", lib: str = "") -> list[dict]:
    """导入表全量表头的**空值**规格（「新增合同登记」卡用：尚无合同 → 无值可回显）。

    2026-10-23：必须按**所选池**取 —— 原来写死 `L.LEDGER_DIR`，
    于是选「晨越池」时栏位还是润达池那一套（用户：「这模块你和我说本来就是池映射？」）。
    2026-11-27：`lib` 参数保留但**不再起作用**（库已下线，池就是池）。"""
    _p = _norm_pool(pool)
    # 池内表头 = 该池 contracts 的全部动态列；一个池一个容器，不存在"库内表头"。
    _dirs = [d for d in L.lib_dirs(_pool_dir(_p)) if d.is_dir()]
    _out, _seen = [], set()
    for _d in _dirs:
        try:
            _fs = _edit_all_fields_for_contract("", _d / "contracts.csv", pool=(_p == "main"))
        except Exception:
            continue
        for f in _fs:
            _k = str(f.get("key") or "")
            if not _k or _k in _seen:
                continue
            _seen.add(_k)
            _out.append({k: v for k, v in f.items() if k != "value"})
    return _out


def _header_map_source(pool: str = "ledger") -> str:
    """导入来源文件名 —— 恒为空串。

    2026-11-27：用户口径「导入来源不要了」。一池一库时 `lib.source_file` 只能记住
    「最近一次导入的文件名」，删掉 `lib` 表后它无处安放，也没有决策价值。
    函数保留只为让调用方（/api/meta）结构不变。
    """
    return ""


# ============================================================ 用户 / 权限 / 通知
# 2026-10-23：经营部在这张表里分配「姓名 / 身份 / 片区」，保存即生效；
# 降级（hq|zone → clerk）时片区授权一并收回，只能看自己录入的数据。
# ⚠️ 登录尚未接入（下一步）：`_current_user_id()` 目前返回空 → 通知按「未登录」口径返回全部。

def _current_user_id() -> tuple[str, bool]:
    """(当前用户 id, 是否已登录)。2026-10-23 接登录后从请求上下文取。"""
    info = auth.get_request_user()
    if not info:
        return "", False
    return str(info.get("user_id", "")), True


def api_users() -> dict:
    """GET /api/users —— 权限分配列表（**不含口令散列**）。"""
    me = auth.get_request_user()
    if not me or me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理账号", "users": [],
                "roles": [{"key": r, "label": U.ROLE_CN[r]} for r in U.ROLES],
                "zones": _zone_values(), "status_cn": {}, "companies": []}
    rows = U.load_users()
    my_cid = str(me.get("company_id") or "")
    is_super = me.get("role") == U.ROLE_SUPER
    # 2026-11-10：企业管理员只看得到本企业账号；超管看全部
    if not is_super:
        rows = [u for u in rows if str(u.get("company_id") or "") == my_cid]
    items = [U.public_view(u) for u in rows]
    items.sort(key=lambda x: (x["role"] != U.ROLE_ADMIN_ENT,
                              x["role"] != U.ROLE_HQ, x["name"]))
    return {"ok": True, "users": items,
            "roles": [{"key": r, "label": U.ROLE_CN[r]} for r in U.ROLES],
            "zones": _zone_values(),
            "company_id": my_cid,
            "is_super": is_super,
            "companies": _companies_for(me),
            "status_cn": {U.ST_ACTIVE: "正常", U.ST_PENDING: "待分配", U.ST_DISABLED: "已停用"}}


LAST_SUPER_ERR = ("系统里至少要保留一个**启用状态**的超级管理员。"
                  "这次改动会让最后一个超管失效（停用/降级/删除），已拒绝。"
                  "请先新建或启用另一个超管账号，再来改这个。")


def _active_super_count(exclude_uid: str = "") -> int:
    return sum(1 for u in U.load_users()
               if u.get("role") == U.ROLE_SUPER
               and u.get("status") != U.ST_DISABLED
               and str(u.get("user_id", "")) != str(exclude_uid))


def _guard_last_super(uid: str, new_role: str | None = None,
                      new_status: str | None = None) -> dict | None:
    """拦住「把最后一个超管弄没了」的操作（2026-10-23 用户要求）。

    两种情况会让人再也进不去系统与设置：
      ① 把这个超管降级/改成别的身份；② 停用或删除他。
    判定：**除他之外**还有没有别的启用超管；没有就拒绝。
    """
    target = next((u for u in U.load_users()
                   if str(u.get("user_id", "")) == str(uid)), None)
    if target is None or target.get("role") != U.ROLE_SUPER:
        return None                                  # 目标不是超管，不涉及
    will_still_be_super = (new_role in (None, U.ROLE_SUPER)
                           and (new_status or target.get("status")) != U.ST_DISABLED)
    if will_still_be_super:
        return None                                  # 改完还是启用的超管，放行
    if _active_super_count(exclude_uid=uid) > 0:
        return None                                  # 还有别的超管兜底
    return {"ok": False, "error": LAST_SUPER_ERR}


def _default_company_id() -> str:
    """默认企业（现有数据都在金泽）：没有登录上下文或超管未指定时兜底用。"""
    try:
        import repo_db
        # 2026-11-10：不能只按 id 取第一个 —— 新建一家空企业后 id 更小，
        # 超管不带 company_id 的操作（建池/改池名）会落到那家空企业上（实测）。
        # 优先取「有合同的公司」，都没有才退回第一个。
        r = repo_db.db.rows(
            "SELECT c.id AS id, "
            "(SELECT COUNT(*) FROM contract x WHERE x.company_id=c.id) AS n "
            "FROM company c ORDER BY n DESC, c.id LIMIT 1")
        return str(r[0].get("id") or "") if r else ""
    except Exception:
        return ""


def _current_company_id() -> str:
    """当前账号所属企业；超管没有归属 → 用默认企业兜底。"""
    me = auth.get_request_user() or {}
    cid = str(me.get("company_id") or "").strip()
    return cid or _default_company_id()


def _contract_company_id(cid: str, pool: str = "") -> str:
    """合同自己归属的企业 id（附件目录键用）。

    2026-11-21：附件目录从「纯编号」改「企业 id + 编号」，企业 id 必须取**合同自己的
    company_id**，不能取当前账号的 —— 否则超管跨企业操作别家合同时，附件会落到自己
    （默认）企业目录下，重演 P1 跨企业互串。查不到就回落当前账号企业（旧数据兜底）。
    """
    cid = str(cid or "").strip()
    try:
        import db as _db
        _p = _norm_pool(pool) if pool else ""
        sql = "SELECT company_id FROM contract WHERE contract_id=%s"
        args = [cid]
        if _p:
            # 按池圈定，避免跨池同编号串到别家
            sql += " AND pool_key=%s"
            args.append(_p)
        v = _db.scalar(sql + " LIMIT 1", tuple(args))
        if v:
            return str(v)
    except Exception:
        pass
    return _current_company_id()


def _company_counts() -> dict[str, dict]:
    """每个企业下挂了多少数据（合同 / 账号 / 库）—— 决定能不能删（2026-11-10）。"""
    import repo_db
    out: dict[str, dict] = {}

    def _bump(sql: str, key: str) -> None:
        try:
            for r in repo_db.db.rows(sql):
                cid = str(r.get("company_id") or "")
                if not cid:
                    continue
                out.setdefault(cid, {"contracts": 0, "users": 0, "pools": 0})[key] = int(r.get("n") or 0)
        except Exception:
            pass

    _bump("SELECT company_id, COUNT(*) n FROM contract GROUP BY company_id", "contracts")
    _bump("SELECT company_id, COUNT(*) n FROM app_user GROUP BY company_id", "users")
    _bump("SELECT company_id, COUNT(DISTINCT pool_key) n FROM pool GROUP BY company_id", "pools")
    return out


def _companies_for(me: dict | None = None) -> list[dict]:
    """企业列表：超管看全部，其他只看本企业（2026-11-10）。"""
    me = me or auth.get_request_user() or {}
    out: list[dict] = []
    try:
        import repo_db
        counts = _company_counts()
        for r in repo_db.db.rows("SELECT id, name, status FROM company ORDER BY id"):
            cid = str(r.get("id") or "")
            c = counts.get(cid) or {"contracts": 0, "users": 0, "pools": 0}
            out.append({"id": cid, "name": str(r.get("name") or ""),
                        "status": str(r.get("status") or "active"),
                        "contracts": c["contracts"], "users": c["users"], "pools": c["pools"]})
    except Exception:
        out = []
    if me.get("role") != U.ROLE_SUPER:
        cid = str(me.get("company_id") or "")
        out = [x for x in out if x["id"] == cid]
    return out


def api_companies() -> dict:
    """GET /api/companies —— 企业列表（超管全部，其他只有本企业）。"""
    me = auth.get_request_user() or {}
    return {"ok": True, "companies": _companies_for(me),
            "my_company_id": str(me.get("company_id") or ""),
            "is_super": me.get("role") == U.ROLE_SUPER}


def api_company_save(data: dict) -> dict:
    """POST /api/company_save —— 建企业 / 改名 / 停用。**只有超管**（2026-11-10 用户口径）。

    超管建企业后，再建一个「企业管理员」账号并分配到该企业；企业管理员自己
    只能建本企业账号，不能建企业、不能跨企业。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以建企业"}
    import repo_db
    name = str(data.get("name", "") or "").strip()
    cid = str(data.get("id", "") or "").strip()
    status = str(data.get("status", "") or "active").strip() or "active"
    if not name:
        return {"ok": False, "error": "企业名称不能为空"}
    if not cid:
        import secrets as _sec
        cid = "c" + _sec.token_hex(6)
    try:
        with repo_db.db.tx() as c:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO company (id, name, status) VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE name=VALUES(name), status=VALUES(status)",
                    (cid, name, status))
    except Exception as e:
        return {"ok": False, "error": f"保存企业失败：{e}"}
    _ensure_default_pools(cid)          # 新企业默认两池：池1 / 池2
    return {"ok": True, "company": {"id": cid, "name": name, "status": status},
            "companies": _companies_for(me)}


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


def _ensure_default_pools(cid: str) -> None:
    """给企业补默认两池（幂等）。新建企业、启动自检都调这一个。"""
    cid = str(cid or "").strip()
    if not cid:
        return
    import repo_db
    try:
        with repo_db.db.tx() as conn:
            with conn.cursor() as cur:
                # 新企业的池**初始名**。这是写进库的数据（建完就能在「池设置」里改），
                # 不是界面文案，所以这里允许出现具体名字。
                for key, nm, sort in (("ledger", "池1", 1), ("main", "池2", 2)):   # noqa: POOLNAME
                    cur.execute(
                        "INSERT INTO pool (pool_key, company_id, name, sort_no, status, created_at) "
                        "VALUES (%s, %s, %s, %s, 'active', %s) "
                        "ON DUPLICATE KEY UPDATE pool_key=pool_key",
                        (key, cid, nm, sort, CQ._now()))
    except Exception:
        pass


def _pools_for(cid: str = "") -> list[dict]:
    """该企业的池（按 sort_no）。查不到就返回默认两条 —— 前端永远有东西可选。"""
    cid = str(cid or "").strip() or _current_company_id()
    out: list[dict] = []
    try:
        import repo_db
        rows = repo_db.db.rows(
            "SELECT pool_key, name, sort_no FROM pool "
            "WHERE company_id=%s AND status<>'disabled' ORDER BY sort_no, pool_key", (cid,))
        out = [{"key": str(r["pool_key"]), "name": str(r["name"] or ""),
                "sort": int(r.get("sort_no") or 0)} for r in rows]
    except Exception:
        out = []
    if not out:
        # 读不到就让名字留空：前端 `poolName()` 会回落到 key（ledger/main），
        # 比塞一个假的「池1」诚实 —— 假名字会和真实池名撞车（2026-11-27）。
        out = [{"key": "ledger", "name": "", "sort": 1},
               {"key": "main", "name": "", "sort": 2}]
    return out


def api_pools() -> dict:
    """GET /api/pools —— 本企业的池（key + 显示名 + 顺序）。"""
    me = auth.get_request_user() or {}
    cid = str(me.get("company_id") or "") or _default_company_id()
    return {"ok": True, "pools": _pools_for(cid), "company_id": cid,
            "is_super": me.get("role") == U.ROLE_SUPER,
            "can_manage": me.get("role") in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT)}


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


def api_company_requests(q: dict | None = None) -> dict:
    """GET /api/company_requests —— 删企业申请列表（只有超管看得到，其他返回空）。"""
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": True, "requests": [], "pending": 0, "can_review": False}
    rows = CQ.load()[-100:]
    return {"ok": True, "requests": list(reversed(rows)),
            "pending": sum(1 for r in rows if r.get("status") == CQ.ST_PENDING),
            "can_review": True}


def _require_hq() -> dict | None:
    """账号管理：超管（任意企业）+ 企业管理员（仅本企业）—— 2026-11-10 用户口径。"""
    me = auth.get_request_user()
    if not me or me.get("role") not in (U.ROLE_SUPER, U.ROLE_ADMIN_ENT):
        return {"ok": False, "error": "只有超级管理员或企业管理员可以管理账号"}
    return None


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


def api_users_delete(data: dict) -> dict:
    deny = _require_hq()
    if deny:
        return deny
    uid = str(data.get("user_id", "") or "").strip()
    if not uid:
        return {"ok": False, "error": "缺少 user_id"}
    # 2026-10-23：不许删掉最后一个启用的超管
    guard = _guard_last_super(uid, new_status=U.ST_DISABLED)
    if guard:
        return guard
    return {"ok": True, "deleted": U.delete(uid)}


def _contract_choices(q: str) -> list[dict]:
    """按关键字搜「我可见的」合同（项目），最多 20 条。

    铁律：**只能搜到自己有权限的项目** —— 走 `_visible_cids()`（与台账同一套片区/企业判据），
    不是自己片区的、别家企业的，一条都出不来。这是 2026-11-10 用户特别要求核实的点。
    """
    kw = str(q or "").strip().lower()
    vis = _visible_cids()          # None=全可见（超管/管理侧）；否则是可见主键集合
    out: list[dict] = []
    for d in (L.LEDGER_DIR, L.MAIN_POOL_DIR):
        try:
            led = L.load_ledger(d)
        except Exception:
            continue
        for c in led.contracts:
            cid = str(getattr(c, "contract_id", "") or "")
            if vis is not None and cid not in vis:
                continue
            name = str(getattr(c, "name", "") or "")
            label = cid
            hay = (cid + " " + name).lower()
            if kw and kw not in hay:
                continue
            out.append({"contract_id": cid, "name": name, "label": label,
                        "zone": str(getattr(c, "zone", "") or "")})
            if len(out) >= 20:
                return out
    return out


def api_contract_search(q: dict | None = None) -> dict:
    """GET /api/contract_search?q= —— 发通知时的「我的项目」搜索。"""
    kw = str((q or {}).get("q") or "").strip()
    rows = _contract_choices(kw)
    return {"ok": True, "items": rows, "count": len(rows)}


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


def _attach_notice_targets(items: list) -> None:
    """给「项目类」通知补跳转目标：进哪个池、哪一份合同（内部 id）。

    2026-11-28 用户口径：**只有项目类通知才跳转**，而且要直接落到那份合同；
    权限/系统类通知一律不跳（没有设置权限的账号点过去只会跳空）。
    `link` 仍是唯一路由字段，这里只把 `contract:<编号>` 解析成 `pool`/`ref`，
    解析不到就留空 —— 前端退回「台账 + 搜索词」，不硬造目标。
    """
    cids: list[str] = []
    for it in items:
        link = str(it.get("link") or "").strip()
        if link.startswith("contract:"):
            c = link[9:].strip()
            if c and c not in cids:
                cids.append(c)
    if not cids:
        return
    try:
        import db as _db
        if not _db.enabled():
            return
        ph = ",".join(["%s"] * len(cids))
        rs = _db.rows(
            "SELECT id, pool_key, contract_id, contract_no, name FROM contract "
            f"WHERE contract_id IN ({ph}) OR contract_no IN ({ph}) ORDER BY id",
            list(cids) + list(cids)) or []
    except Exception:
        return
    by_key: dict = {}
    for r in rs:
        _tg = {"pool": str(r.get("pool_key") or ""), "ref": int(r.get("id") or 0),
               "cid": str(r.get("contract_id") or ""), "name": str(r.get("name") or "")}
        for k in (str(r.get("contract_id") or ""), str(r.get("contract_no") or "")):
            if k and k not in by_key:
                by_key[k] = _tg
    for it in items:
        link = str(it.get("link") or "").strip()
        if link.startswith("contract:"):
            it["target"] = by_key.get(link[9:].strip())


def api_notices(q: dict | None = None) -> dict:
    """GET /api/notices —— 顶栏小喇叭的数据源（含未读数）。"""
    q = q or {}
    uid, authed = _current_user_id()
    if authed:
        items = N.list_for(uid)
        unread = N.unread_count(uid)
    else:
        # 未接登录：按「全部通知」返回，便于先把界面调通
        items = sorted(N.load(), key=lambda r: str(r.get("created_at", "")), reverse=True)[:50]
        unread = sum(1 for r in N.load() if not r.get("read_at"))
    # 只读副本：补 target 不能污染通知存储（mark_read 会整表回写）
    items = [dict(x) for x in items]
    _attach_notice_targets(items)
    return {"ok": True, "items": items, "unread": unread,
            "scoped": authed, "kind_cn": N.KIND_CN}


def api_notices_read(data: dict) -> dict:
    uid, authed = _current_user_id()
    nid = str(data.get("notice_id", "") or "").strip()
    if authed:
        return {"ok": True, "marked": N.mark_read(uid, nid)}
    # 未登录：直接把指定条目标已读（或全部），只为把界面跑通
    rows = N.load()
    ts = N._now()
    marked = 0
    for r in rows:
        if nid and r.get("notice_id") != nid:
            continue
        if not r.get("read_at"):
            r["read_at"] = ts
            marked += 1
    if marked:
        N._save(rows)
    return {"ok": True, "marked": marked}


def api_import_fields(q: dict | None = None) -> dict:
    """GET /api/import_fields?pool=ledger|main —— 导入表全量表头（新增登记卡渲染用）。

    2026-10-20：额外带 `receivable_extra_cols`（应收节点表的动态列），供「新增应收节点」
    卡自动扩容渲染；`contract_extra_cols` 供合同登记卡参考（本已并入 fields）。
    2026-10-23：**必须按池返回** —— 原来 `fields` 写死读润达池、快照也全局一份，
    选「晨越池」时栏位还是润达池的（用户实测指出）。现在 `?pool=` 决定读哪个池的
    表头快照，前端切池时重新拉一次。"""
    _p = _norm_pool((q or {}).get("pool"))
    # 2026-11-10：润达池表头对片区角色不再返回（与池可见性保持一致）
    if _p == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return {**_deny, "fields": []}
    _d = _pool_dir(_p)
    # 2026-11-27：`pool_extra_cols` 原来**硬编码 ledger/main 两个池**，新增 p3 就不生效 ——
    # 正是「维度从表动态取、禁写死」那条规矩的反例。现在按 pool 表实际存在的池逐个取。
    _pool_cols: dict = {}
    for _pk in _all_pool_keys():
        _pdir = _pool_dir(_pk)
        _pool_cols[_pk] = {"contracts": L.ext_cols_of("contracts", _pdir),
                           "receivables": L.ext_cols_of("receivables", _pdir)}
    return {"ok": True, "pool": _p,
            "fields": _import_field_spec(_p),
            "source": _header_map_source(_p),
            # 2026-10-23：片区固定选项（前端渲染下拉用；空串＝「无片区」由前端加一项）
            "zones": _zone_values(),
            "receivable_extra_cols": L.ext_cols_of("receivables", _d),
            "contract_extra_cols": L.ext_cols_of("contracts", _d),
            "pool_extra_cols": _pool_cols}


def _edit_options(ledger_dir: Path, fields: list[str]) -> dict:
    """每栏的候选值 = **主档里该栏已有的去重值**（去空白、忽略大小写、保序）。"""
    out: dict[str, list[str]] = {}
    try:
        db = _read_csv_dicts(Path(ledger_dir) / "contracts.csv")
    except Exception:
        db = []
    for f in fields:
        seen: dict[str, str] = {}
        for r in db:
            v = str(r.get(f, "") or "").strip()
            if v and v.lower() not in seen:
                seen[v.lower()] = v
        vals = list(seen.values())
        if f == "name":
            # 项目名称按用户号序排（CY 顺延），方便顺着名单找
            order = {str(r.get("contract_id", "")): i for i, r in enumerate(db)}
            vals.sort(key=lambda n: order.get(
                next((str(r.get("contract_id", "")) for r in db
                      if str(r.get("name", "")) == n), ""), 10**9))
        elif f not in ("name", "counterparty", "arbitrator", "interest_clause"):
            vals.sort()
        for p in EDIT_PRESET_VALUES.get(f, []):
            if p not in vals:
                vals.append(p)
        out[f] = vals
    return out


def _text_ok(field: str) -> bool:
    """这一列允许放文字吗（「待定」「按实际结算」…）。

    判据只有一个源：`repo_db.CONTRACT_RAW` —— 登记了原文列的列才允许，
    因为文字得有地方存、显示才有东西回落。系统算出来的列（未收款 / 回款率）
    没登记原文列，硬塞文字就真的丢了，所以仍然拒写。
    """
    import repo_db as _rdb
    return field in _rdb.TEXT_OK_COLS


def _norm_edit_value(field: str, raw: str) -> tuple[str, str | None, str | None, str | None]:
    """按栏目归一化用户选中的值 → (数值列值, 原文列值, 提示, 错误)。

    ⚠️ 日期列与 `_date_norm` 同口径，**只认最高可得精度、绝不补位**（用户铁律）。
    2026-10-17：新增 12 栏全部可填 —— 金额类补 2 位小数、整数类取整、
       比率类（回款率）原样保留字符串（0.4537 这种小数），其余按文本落盘。

    2026-11-21（用户：「一格里也能填文字，比如手改成『待定』」）：
       金额 / 日期 / 付款期限解析不出来时**不再报错拒写**，改为
           数值列值 = ""（库里 NULL，不参与合计与联动）
           原文列值 = 用户敲的那串字（进 `*_raw`，界面照原样显示、筛选能筛出来）
       并返回一句提示，让界面明确告诉用户「这几栏没进统计」。
       只对 `_text_ok()` 登记的列生效；其余列（系统算出来的）维持原来的拒写。
    """
    v = str(raw or "").strip()
    # 2026-11-23：片区改为动态字典。占位写法（`/`、`-`、`无`…）归一成「无片区」，
    # 其余**原样接受** —— 合法值就是合同数据里出现过的值，没有固定清单可对照。
    # 界面是可填下拉（候选来自 `_zone_values()`），手输新值就等于新建一个片区。
    if field == "zone":
        z = L.normalize_zone(v)
        if len(z) > 32:
            return "", None, None, f"「所属片区」最多 32 字，收到的是「{v}」"
        return z, None, None, None
    if field == "amount" or field in _AMOUNT_NEW_COLS:
        if not v:
            return "", "", None, None
        try:
            return f"{Decimal(_num_norm(v) or '0'):.2f}", v, None, None
        except Exception:
            if _text_ok(field):
                return "", v, f"「{EDIT_COL_CN.get(field, field)}」记成文字「{v}」，不参与合计", None
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」无法解析为数字：{v}"
    if field in _INT_NEW_COLS:
        if not v:
            return "", "", None, None
        try:
            return str(int(Decimal(_num_norm(v) or "0"))), v, None, None
        except Exception:
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」必须为整数：{v}"
    # 2026-10-26：比率列走 `_rate_norm`（与导入同一入口），界面填 85 / 85% / 0.85 都收敛成 0.85。
    if field in _RATE_COLS:
        if not v:
            return "", "", None, None
        _rv, _rnote = _rate_norm(v)
        if _rnote:
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」{_rnote}"
        return _rv, v, None, None
    if field in _DATE_FIELDS:
        if not v:
            return "", "", None, None
        norm = _date_norm(v)
        if not norm:
            if _text_ok(field):
                return "", v, f"「{EDIT_COL_CN.get(field, field)}」记成文字「{v}」，不参与联动", None
            return "", None, None, f"「{EDIT_COL_CN.get(field, field)}」无法识别为日期：{v}"
        return norm, v, None, None
    if field == "pay_term_days":
        if not v:
            return "", "", None, None
        try:
            return str(int(Decimal(_num_norm(v) or "0"))), v, None, None
        except Exception:
            if _text_ok(field):
                return "", v, f"「约定付款期限」记成文字「{v}」，不参与计算", None
            return "", None, None, f"「约定付款期限」必须为天数（数字）：{v}"
    cn = _edit_code(v)
    return cn, None, None, None


def _apply_edit_row(data: dict, ledger_dir: Path, pool: bool = False) -> dict:
    """按合同只更新**本次传上来的栏**；没传的栏一律保留台账原值（用户口径）。

    `pool=True` → 写第二池的目录。2026-11-28 起两池编号体系统一（纯数字 001/002），
    别名反推共用 `_alias_hit` 一套，不再按池分两个命中函数。
    """
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    changes = data.get("changes") or {}
    if not isinstance(changes, dict):
        return {"ok": False, "error": "changes 必须是 {栏名: 值} 对象"}
    # 2026-10-23：写之前先判权限（读已过滤，但写必须显式拦 —— 否则能改看不见的行）
    deny = _guard_contract_write(cid, Path(ledger_dir), "修改")
    if deny:
        return deny
    path = Path(ledger_dir) / "contracts.csv"
    # 2026-11-10：同上 —— 库模式下没有 CSV，这个判断会让「改字段」整条功能不可用。
    hit_func = _alias_hit      # 2026-11-28：两池编号体系统一，别名反推共用一套
    applied: dict[str, str] = {}
    # 2026-11-12：顺手把**改动前的值**也带回去（用于操作日志的「原值 → 新值」）。
    # 这里本来就要逐字段比对 `tgt.get(k)`，旧值现成的，不额外查库、不改任何业务逻辑。
    before: dict[str, str] = {}
    notes: list[str] = []
    ext_ok = _ext_keys_set("contracts", Path(ledger_dir))
    with L.ledger_write_lock(Path(ledger_dir)):
        rows = repo.read_table(path)
        hit = hit_func(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return {"ok": False, "error": f"合同不存在: {cid}"}
        tgt = next(r for r in rows if str(r.get("contract_id", "")) == hit)
        for k, raw in changes.items():
            # 2026-10-20：动态列也纳入可写回范围（原样文本落盘，不做金额/日期归一化）
            if k in ext_ok:
                val = str(raw or "").strip()
                old = str(tgt.get(k, "") or "")
                if old == val:
                    continue
                tgt[k] = val
                applied[k] = val
                before[k] = old
                continue
            if k in _DERIVED_MONEY_COLS:
                return {"ok": False,
                        "error": (f"「{EDIT_COL_CN.get(k, k)}」是系统按合同额与节点已收自动算的，"
                                  f"不能手填；要改请改合同额，或在节点里登记收款")}
            if k not in EDITABLE_COLS:
                return {"ok": False,
                        "error": f"栏「{k}」不在可修改范围（主键与来源列不开放修改）"}
            val, rawv, note, err = _norm_edit_value(k, raw)
            if err:
                return {"ok": False, "error": err}
            # 2026-11-21：文字格要把原文一起落盘（`amount_raw` 这类列），
            # 否则数值列留空之后，界面上就只剩一片空白 —— 用户敲的字等于白敲。
            import repo_db as _rdb
            raw_key = _rdb.CONTRACT_RAW.get(k, "")
            old = str(tgt.get(k, "") or "")
            old_raw = str(tgt.get(raw_key, "") or "") if raw_key else ""
            # 比较要连原文一起比：把「待定」改成「暂定」时数值列都是空，
            # 只比数值会当成"没改"直接跳过，用户会以为保存无效。
            if old == val and old_raw == (rawv or ""):
                continue                       # 值没变 → 不写、不记
            tgt[k] = val
            if raw_key:
                tgt[raw_key] = rawv or ""
            applied[k] = val
            before[k] = old or old_raw          # 文字格的原值在 raw 里，日志要显示它
            if note:
                notes.append(note)
        if applied:
            repo.write_csv(path, L.merge_ledger_header(L.CONTRACT_COLS, path, list(ext_ok)), rows)
    return {"ok": True, "contract_id": hit, "applied": applied, "before": before,
            # 中文栏名一并带回：操作日志要用它显示「客户名称: A → B」而不是「counterparty: …」
            "labels": {k: (EDIT_COL_CN.get(k) or k) for k in applied},
            "notes": notes}


def _edit_field_set(data: dict, ledger_dir: Path, pool: bool = False) -> dict:
    cid = str(data.get("contract_id", "") or "").strip()
    if not cid:
        return {"ok": False, "error": "合同编号为空"}
    path = Path(ledger_dir) / "contracts.csv"
    fields, values = _edit_fields_for_contract(cid, path, pool)
    # 回显**归一化后的真实主键**（输入 `39` / `39` 与 `039` 归一，旧键 `CY-0039` 也认），否则下游 extras 找不到行
    real_cid = _edit_resolve_soft(cid, path, pool)
    return {"ok": True, "contract_id": real_cid, "fields": fields,
            "labels": {f: EDIT_COL_CN.get(f, f) for f in fields},
            "values": values,
            # 2026-10-17 用户口径：**只有「项目名称」栏**带搜索 + ▾ 二级菜单（选项目 → 其余栏自动同步）；
            #   其余 17 栏一律纯手动输入 → 候选只给 name，省带宽也避免误用。
            "options": _edit_options(ledger_dir, ["name"]),
            # 卡片全量渲染（2026-10-17）：按导入表全量表头给出栏位规格 + 当前值。
            "all_fields": _edit_all_fields_for_contract(cid, path, pool),
            "readonly": {k: "" for k in _EDIT_READONLY_COLS}}


def _edit_extras(led, cfg, cid: str, zone_files: list[Path]) -> dict:
    """同步「合同主档表里的展示列」：甲方、已付、未付、逾期、时效、片区。

    ⚠️ 这些列**不是**可编辑栏，是只读回显 —— 让用户改完立刻看到「未付 / 逾期 / 时效」
    有没有跟着变（改进度会改逾期判定，所以必须一起回显）。
    计算口径完全复用 `contract_brief` / `ledger`，不自建一套。

    `zone_files`：片区来源（催收队列快照）候选文件，按顺序取第一个命中的
    —— 重名池传空列表（池内不进催收队列 → 片区恒 `—`）。
    """
    c = next((x for x in led.contracts if x.contract_id == cid), None)
    if c is None:
        return {"error": f"合同不存在: {cid}"}
    today = date.today()
    b = contract_brief(led, cfg, c, today)
    zone = ""
    for zf in zone_files:
        try:
            for r in _read_csv_dicts(zf):
                if str(r.get("项目名称", "") or "").strip() == str(c.name).strip():
                    # ⚠️ 催收队列快照的实际列名是「所属片区」（2026-10-17 修正；
                    #    原写死「片区」导致该列永远取空）。
                    zone = str(r.get("所属片区", r.get("片区", "")) or "").strip()
                    if zone:
                        break
        except Exception:
            pass
        if zone:
            break
    nodes = led.nodes_of(cid)
    paid = sum((n.paid_amount for n in nodes), Decimal("0"))
    return {"counterparty": c.counterparty,
            "amount": _cell_show(getattr(c, "amount_raw", ""), f"{c.amount:.2f}"),
            "paid": f"{paid:.2f}", "unpaid": b.get("unpaid", ""),
            "overdue_count": b.get("overdue_count", 0),
            "interest": b.get("interest", ""),
            "statute_remaining": b.get("statute_remaining"),
            "progress_label": b.get("progress_label", ""),
            "progress_color": b.get("progress_color", ""), "zone": zone}


def _edit_extras_main(cid: str) -> dict:
    """主档回显：片区取自催收队列快照（`催收队列.csv` 是项目级汇总的投影）。"""
    try:
        cfg, led = _load_all()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return _edit_extras(led, cfg, cid, [L.LEDGER_DIR / "催收队列.csv"])


def _edit_extras_pool(cid: str) -> dict:
    """重名池回显：池内**不进催收队列**（仅独立存档）→ 片区恒空。"""
    try:
        cfg, led = config_loader.load_config(ROOT), _load_pool()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return _edit_extras(led, cfg, cid, [])


def api_edit_field_set(data: dict) -> dict:
    """主档「台账修改」入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    # 2026-11-27：库已下线，直接按池定位（旧注释说的"按合同反查所在库"不存在了）
    r = _edit_field_set(data, _pool_dir(_norm_pool(data.get("pool"))))
    if r.get("ok"):
        r["extras"] = _edit_extras_main(r["contract_id"])
    return r


def api_edit_row(data: dict) -> dict:
    """主档「台账修改」保存入口。"""
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _pool_now = _norm_pool(data.get("pool"))
    _cid_in = str(data.get("contract_id") or "").strip()
    # 2026-11-25：改「已回款金额」＝改源数据 → 先预检能不能落地（会写期初明细），
    # 落不了就直接拒，别先把 contract.paid_amount 写成脏值。
    _plan_paid = None
    _chg = data.get("changes") or {}
    if isinstance(_chg, dict) and str(_chg.get("paid_amount") or "").strip():
        _plan_paid, _perr = _plan_paid_edit(_cid_in, _pool_now, data.get("ref"),
                                            _chg.get("paid_amount"))
        if _perr:
            return {"ok": False, "error": _perr}
    r = _apply_edit_row(data, _pool_dir(_pool_now))
    if r.get("ok"):
        # 2026-11-25：改了金额基数（实际合同额 / 晨越合同额 / 合同额）→ 立刻重算合同 4 个金额列。
        # 原来只写合同列、不重算：台账页是**现算**的所以看着对，但库里 unpaid_* / collect_rate
        # 还是旧值，驾驶舱、导出、AI 读列就跟台账对不上（用户口径「金额修改要同步成功」）。
        # ⚠️ 只动合同级派生值，**节点金额一行不动** —— 已收仍等于各节点已收之和。
        _ap = r.get("applied") or {}
        _cid_now = str(r.get("contract_id") or _cid_in or "")
        _did_paid = False
        if "paid_amount" in _ap and _plan_paid:
            _pr = _apply_paid_edit(_plan_paid)
            if not _pr.get("ok"):
                return {"ok": False, "error": _pr.get("error") or "回款金额落地失败"}
            _did_paid = True
            r["paid_sync"] = _pr
        if not _did_paid and {"amount", "amount_cy", "amount_all"} & set(_ap.keys()):
            try:
                _sync_contract_money(_cid_now, _pool_now, "", "",
                                     _contract_ref_of(_cid_now, data.get("ref")))
            except Exception:
                pass
        r["extras"] = _edit_extras_main(r["contract_id"])
    return r


def api_rm_edit_field_set(data: dict) -> dict:
    """重名池「台账修改」入口（2026-10-16 开放）。

    ✅ 用户口径：候选**只读池内自身**，不并入主档 → `_edit_options` 原样传 `POOL_DIR`。
    露栏口径与主档一致（同一份导入表头快照取交集）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    r = _edit_field_set(data, _pool_dir("main"), pool=True)
    if r.get("ok"):
        r["extras"] = _edit_extras_pool(r["contract_id"])
    return r


def api_rm_edit_row(data: dict) -> dict:
    """重名池「台账修改」保存入口。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    _ensure_pool_files()
    _cid_in = str(data.get("contract_id") or "").strip()
    _plan_paid = None
    _chg = data.get("changes") or {}
    if isinstance(_chg, dict) and str(_chg.get("paid_amount") or "").strip():
        _plan_paid, _perr = _plan_paid_edit(_cid_in, "main", data.get("ref"),
                                            _chg.get("paid_amount"))
        if _perr:
            return {"ok": False, "error": _perr}
    r = _apply_edit_row(data, _pool_dir("main"), pool=True)
    if r.get("ok"):
        # 2026-11-25：口径同 api_edit_row（金额基数变了 → 重算 4 列；改了已回款 → 改期初明细）
        _ap = r.get("applied") or {}
        _cid_now = str(r.get("contract_id") or _cid_in or "")
        _did_paid = False
        if "paid_amount" in _ap and _plan_paid:
            _pr = _apply_paid_edit(_plan_paid)
            if not _pr.get("ok"):
                return {"ok": False, "error": _pr.get("error") or "回款金额落地失败"}
            _did_paid = True
            r["paid_sync"] = _pr
        if not _did_paid and {"amount", "amount_cy", "amount_all"} & set(_ap.keys()):
            try:
                _sync_contract_money(_cid_now, "main", "", "",
                                     _contract_ref_of(_cid_now, data.get("ref")))
            except Exception:
                pass
        r["extras"] = _edit_extras_pool(r["contract_id"])
    return r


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
# 2026-10-19 用户口径：动作日志「备注」二级菜单内提供「上传PDF文件」；文件存到
# **项目附件目录（按合同）**——`附件/<合同编号>/<原文件名>`，文件名记回该条动作
# （`actions.csv` 的 `attachment` 列）。仅本机落盘，不上传任何外部服务。
#
# 2026-10-19 第三十五轮用户口径：「允许上传多个pdf，已上传的也能再上传」→
# `attachment` 列由**单个文件名**升级为 **`;` 分隔的文件名列表**：
#   · 旧数据（一个文件名）解析出来就是单元素列表，天然兼容，无需迁移；
#   · 同名文件再传 = 覆盖该文件内容，列表里不重复占位；
#   · 不同名文件再传 = 追加到列表尾部（一个动作用于挂多份 PDF）。
ATTACH_SEP = ";"


def _attach_names(raw) -> list:
    """把 `attachment` 列解析成文件名列表（`;` 分隔）。空值 → 空列表。
    ⚠️ 顺序即展示顺序，去重但不排序（保持用户上传先后）。"""
    s = str(raw or "").strip()
    if not s:
        return []
    out = []
    for part in s.split(ATTACH_SEP):
        n = part.strip()
        if n and n not in out:
            out.append(n)
    return out


def _attach_join(names) -> str:
    """文件名列表 → `attachment` 列字符串。空列表写成空串（＝没有附件）。"""
    return ATTACH_SEP.join([n for n in (names or []) if str(n).strip()])


def _attach_safe_name(name: str) -> str:
    """附件文件名安全化：只保留基名，剥路径分隔符与非法字符（防目录穿越 ../）。"""
    base = Path(str(name or "")).name
    base = re.sub(r'[\\/:*?"<>|]+', "_", base).strip()
    if not base or base in (".", ".."):
        base = "attachment.pdf"
    return base


def _attach_path(cid: str, fname: str, company_id: str = "") -> Path:
    """附件完整路径。**唯一口径 = `attach_store.local_path`**，这里不再自己拼。

    2026-12-02 实测事故：原来这里写 `ATTACH_DIR / _safe_name(cid) / fname`（不带企业），
    而上传、`exists()`、`delete()` 走的都是 `attach_store`（带企业前缀）。于是
    「判断存在」用 `附件/jinze/CY-JL-2020-002/…`（有），「取路径」用
    `附件/CY-JL-2020-002/…`（没有）→ 点开凭证直接 FileNotFoundError。
    同一个事实只留一个拼接点，别再复制第二份。
    """
    return attach_store.local_path(cid, fname, company_id)


def _attach_set_column(aid: str, fname: str, ledger_dir=None) -> bool:
    """把某条动作的 attachment 列写成 fname（空串＝清空）。持写锁 + 原子落盘，回是否命中。

    ⚠️ 2026-10-22：`ledger_dir` 指定该动作所在的池目录（缺省＝润达池）。
    附件列写回必须落在**同一池**的 `actions.csv`，否则晨越池的动作改的是润达池的行（改不到）。"""
    d = Path(ledger_dir) if ledger_dir else L.LEDGER_DIR
    path = d / "actions.csv"
    # 2026-11-27：库下线后「池根读不到数据、要先反查所在库」整段作废 ——
    # 一个池就是一个容器，path 落在池目录上，读写自然命中本池全部动作。
    hit = False
    with L.ledger_write_lock(d):
        rows = repo.read_table(path)
        for r in rows:
            if r.get("action_id") == aid:
                r["attachment"] = fname
                hit = True
        if hit:
            repo.write_csv(path, L.ACTION_COLS, rows)
    return hit


def _attach_unlink(cid: str, fname: str, pool: str = "") -> bool:
    """删除附件实体（2026-10-30：走 attach_store；COS 无删除权限时返回 False，
    但调用方仍会删记录 —— 对象留在桶里，由孤儿检测清单人工清理）。"""
    if not fname:
        return False
    try:
        ok, _why = attach_store.delete(cid, _attach_safe_name(fname),
                                       _contract_company_id(cid, pool))
        return ok
    except Exception:
        return False


# ---------------- 合同级附件（2026-12-01 用户口径） ----------------
# 「其他附件（立项批复／成果文件／定案表／履约评价表）」这类列原来只能看文字，
# 现在给它一个上传入口：PDF / Word / Excel。文件走 attach_store（COS / 本地自动选），
# **列的值存文件名列表**（`;` 分隔）—— 台账、导出、文书读到的仍是同一列文本，
# 不新增字段、不改任何口径。
_CONTRACT_ATTACH_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx")


def _attach_magic_ok(fname: str, raw: bytes) -> bool:
    """扩展名与文件头必须一致（防改后缀绕过类型检查）。"""
    low = fname.lower()
    if low.endswith(".pdf"):
        return raw[:5] == b"%PDF-"
    if low.endswith((".docx", ".xlsx")):
        return raw[:4] == b"PK\x03\x04"                              # OOXML 就是 zip
    if low.endswith((".doc", ".xls")):
        return raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"        # 老 OLE2
    return False


def api_contract_attach_upload(data: dict) -> dict:
    """上传一个合同级附件（base64 直传），并把文件名追加到指定栏目。

    写库复用 `_apply_edit_row`（同一套权限校验 / 审计 / 派生列重算），
    所以「附件列」与其它栏的写入口只有一个。
    """
    _deny = _ledger_denied()
    if _deny:
        return _deny
    cid = str(data.get("contract_id") or "").strip()
    field = str(data.get("field") or "").strip()
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not cid or not field:
        return {"ok": False, "error": "缺少 合同编号 或 栏目"}
    low = fname.lower()
    if not low.endswith(_CONTRACT_ATTACH_EXT):
        return {"ok": False, "error": "只支持 PDF / Word(.doc/.docx) / Excel(.xls/.xlsx)"}
    if not b64:
        return {"ok": False, "error": "文件内容为空"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False,
                "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB"}
    if not _attach_magic_ok(fname, raw):
        return {"ok": False, "error": "文件内容与扩展名不符（不是有效的 PDF/Word/Excel）"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}

    path = _pool_dir(pool) / "contracts.csv"
    rows = repo.read_table(path)
    hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
    if hit is None:
        return {"ok": False, "error": f"合同不存在：{cid}"}
    row = next(r for r in rows if str(r.get("contract_id", "")) == hit)
    cur = str(row.get(field) or "").strip()
    # 源表这一列常填占位符（`/`、`-`、`无`、`0`）—— 那不是文件名，别拼进去
    _junk = ("/", "／", "-", "—", "－", "无", "0")
    names = [x.strip() for x in cur.split(";")
             if x.strip() and x.strip() not in _junk]
    if fname not in names:
        names.append(fname)
    try:
        attach_store.put(cid, fname, raw, _current_company_id())
    except Exception as e:
        return {"ok": False, "error": f"保存文件失败：{type(e).__name__}: {e}"}
    val = ";".join(names)
    r = _apply_edit_row({"contract_id": cid, "changes": {field: val}}, _pool_dir(pool))
    if not r.get("ok"):
        return r
    return {"ok": True, "value": val, "file": fname}


def api_contract_attach(q: dict) -> dict:
    """读一个合同级附件（预览/下载）。只做可见性校验，不写任何东西。"""
    cid = str((q or {}).get("contract_id") or "").strip()
    name = _attach_safe_name((q or {}).get("name", ""))
    if not cid or not name:
        return {"ok": False, "error": "缺少 合同编号 或 文件名"}
    deny = _ensure_contract_visible(cid)
    if deny:
        return {"ok": False, "error": "合同不存在或无权查看"}
    try:
        raw = attach_store.fetch(cid, name, _current_company_id())
    except Exception as e:
        return {"ok": False, "error": f"读取失败：{type(e).__name__}: {e}"}
    if not raw:
        return {"ok": False, "error": "文件不存在"}
    low = name.lower()
    ctype = ("application/pdf" if low.endswith(".pdf")
             else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
             if low.endswith(".docx")
             else "application/msword" if low.endswith(".doc")
             else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
             if low.endswith(".xlsx")
             else "application/vnd.ms-excel")
    return {"ok": True, "bytes": raw, "ctype": ctype, "name": name}


def api_attachment_upload(data: dict) -> dict:
    """上传一个 PDF 作为某条动作的备注附件（base64 直传，仅本机落盘）。

    输入：{action_id, file_name, file_b64}
    规则（2026-10-19 第三十五轮）：一个动作可挂**多个** PDF ——
      · 不同文件名 → **追加**到该动作的附件列表；
      · 同名文件再次上传 → **覆盖**文件内容、列表不重复占位（＝「已上传的也能再上传」）；
      · 不再出现「新文件把旧文件挤掉」的行为（旧版是单选替换，已废弃）。
    附件列表写回 `actions.csv` 的 `attachment` 列（`;` 分隔，整段持写锁 + 原子落盘）。"""
    aid = str(data.get("action_id", "") or "").strip()
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    if not fname.lower().endswith(".pdf"):
        return {"ok": False, "error": "只支持上传 PDF 文件。"}
    if not b64:
        return {"ok": False, "error": "文件内容为空（未读取到 PDF 数据）。"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件内容解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空。"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False, "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB。"}
    # 头部魔数校验：PDF 以 %PDF- 开头，防止改名绕过扩展名检查
    if not raw[:5].startswith(b"%PDF-"):
        return {"ok": False, "error": "文件不是有效的 PDF（缺少 %PDF- 文件头）。"}

    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    cid = hit.contract_id
    # 2026-10-23：附件读写都要判权
    deny = _guard_contract_write(cid, _pool_dir(pool), "上传附件")
    if deny:
        return deny
    names = _attach_names(getattr(hit, "attachment", ""))

    # 2026-10-30：存储走 attach_store（配了 COS 就传桶里，没配就落本地磁盘）
    saved = attach_store.put(cid, fname, raw, _contract_company_id(cid, pool))
    existed = fname in names                 # 同名 = 覆盖内容（不重复追加）
    if not existed:
        names.append(fname)

    # 附件列表写回（读-改-写整段持锁）—— 按池定位。写不进去必须报错，
    # 否则会出现「文件传上去了、页面永远看不到附件」的假成功（11-23 实测）。
    if not _attach_set_column(aid, _attach_join(names), _pool_dir(pool)):
        return {"ok": False, "error": "附件已上传，但写回动作记录失败；请联系管理员。"}
    return {"ok": True, "action_id": aid, "file_name": fname, "added": not existed,
            "files": names, "total": len(names), "storage": saved["mode"],
            "rel_path": saved.get("key") or "", "bytes": len(raw)}


def api_attachment_delete(data: dict) -> dict:
    """删除某条动作的备注附件。输入：{action_id, file_name?}

    2026-10-19 第三十五轮：支持**只删其中一个**——
      · 传 `file_name` → 只删这一份（文件 + 列表里的该条）；
      · 不传 → 删掉该动作的**全部**附件（兼容旧调用）。"""
    aid = str(data.get("action_id", "") or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少 action_id。"}
    want = str(data.get("file_name", "") or "").strip()
    want = _attach_safe_name(want) if want else ""
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    led = _load_pool_ledger(pool)
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    # 2026-10-23：附件读写都要判权
    deny = _guard_contract_write(hit.contract_id, _pool_dir(pool), "修改附件")
    if deny:
        return deny
    names = _attach_names(getattr(hit, "attachment", ""))
    if not names:
        return {"ok": False, "error": "该动作没有附件。"}

    if want:
        if want not in names:
            return {"ok": False, "error": f"该动作没有这个附件：{want}"}
        removed = _attach_unlink(hit.contract_id, want)
        names = [n for n in names if n != want]
        _attach_set_column(aid, _attach_join(names), _pool_dir(pool))
        return {"ok": True, "action_id": aid, "file_name": want, "removed": removed,
                "files": names, "total": len(names)}

    removed_n = 0
    for n in names:
        if _attach_unlink(hit.contract_id, n):
            removed_n += 1
    _attach_set_column(aid, "", _pool_dir(pool))
    return {"ok": True, "action_id": aid, "file_name": ATTACH_SEP.join(names),
            "removed": removed_n > 0, "removed_count": removed_n, "files": [], "total": 0}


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


def api_attachment(q: dict) -> dict:
    """下载 / 预览某条动作的备注附件。?action=<action_id>&name=<文件名>&pool=<池>"""
    aid = str(q.get("action", "") or "").strip()
    led = _load_pool_ledger(q.get("pool"))
    hit = next((a for a in led.actions if a.action_id == aid), None)
    if hit is None:
        return {"ok": False, "error": f"动作不存在：{aid}"}
    # 2026-10-23：附件下载按身份校验 —— 原来只要知道 action_id + 文件名就能下别人的 PDF 凭证。
    # 无权时统一回「不存在」，不暴露「这条动作存在但你没权限」，避免被用来探测。
    # 2026-11-20：改按动作的 `contract_ref`（合同主键）判，不再按编号 ——
    # 跨企业同编号时，编号比对会把别人合同的动作当成自己的（与 /api/actions 同一个漏洞）。
    _vis = _visible_cids()
    if _vis is not None and not _sub_visible(hit, _vis, _visible_refs()):
        return {"ok": False, "error": f"动作不存在：{aid}"}
    want = str(q.get("name", "") or "").strip()
    fname = _attach_safe_name(want or getattr(hit, "attachment", ""))
    _co = _contract_company_id(hit.contract_id, q.get("pool"))
    if not attach_store.exists(hit.contract_id, fname, _co):
        return {"ok": False, "error": f"附件不存在：{fname}"}
    if attach_store.enabled():
        # COS 私有桶：给一个短期签名链接，由浏览器直接去取（不经过应用转发）
        return {"ok": True, "redirect": attach_store.presign(hit.contract_id, fname, _co),
                "name": fname, "ctype": "application/pdf"}
    p = _attach_path(hit.contract_id, fname, _co)
    return {"ok": True, "path": p, "name": fname,
            "ctype": "application/pdf"}


# ============================================================ 应收节点的收款凭证（PDF）
# 2026-10-22 用户口径：「在已收款的下面加一个上传 pdf 按钮，里面存放 pdf 的」——
# 每个**已收款**的应收节点下面挂收款凭证 PDF。
#
# 存储位置：`receivables.csv` 的 `paid_attachment` 列（`;` 分隔的多个文件名），
# 实体文件仍落在 `附件/<合同键>/` 下（与动作附件同目录，按合同归集）。
# ⚠️ 新列必须走 `merge_ledger_header` 才能加进 CSV（否则 `write_csv_atomic` 按固定表头
#    `RECEIVABLE_COLS` 重写会把这一列直接丢掉 —— 见 ledger.py 的表头合并约定）。
# ⚠️ 列的读写一律按**池**定位：晨越池的节点凭证绝不能落到润达池的 receivables.csv。
NODE_ATTACH_COL = "paid_attachment"


def _node_attach_set(cid: str, nid: str, names, ledger_dir) -> bool:
    """把某应收节点的 `paid_attachment` 列写成 `;` 拼接的文件名（空列表 = 清空）。

    整段持该池写锁 + 原子落盘。回是否命中该节点行。"""
    d = Path(ledger_dir)
    path = d / "receivables.csv"
    val = ATTACH_SEP.join([n for n in (names or []) if str(n).strip()])
    hit = False
    with L.ledger_write_lock(d):
        # 库模式下文件不存在（path 只是虚拟路径），不能靠 exists() 拦
        rows = repo.read_table(path, unscope=True)
        for r in rows:
            if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid:
                r[NODE_ATTACH_COL] = val
                hit = True
        if hit:
            keys = _ext_col_keys("receivables", d)
            repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, keys), rows)
    return hit


def _node_find(pool: str, cid: str, nid: str):
    """按池取 (节点行 dict, 该池目录)。找不到回 (None, 目录)。

    2026-10-30：改为**按合同反查所在库**再读。原来固定读池根，
    而库模式下池根是空表 → 节点永远找不到（上传凭证/改/删全报「节点不存在」）。
    """
    base = _pool_dir(pool)
    d = _pool_dir(pool)
    path = d / "receivables.csv"
    if repo.db_mode():
        rows = repo.read_table(path, unscope=True)
        hit = next((r for r in rows
                    if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid), None)
        return hit, d
    if not path.exists():
        return None, d
    rows = repo.read_table(path)
    hit = next((r for r in rows
                if str(r.get("node_id", "")) == nid and str(r.get("contract_id", "")) == cid), None)
    return hit, d


def api_node_attachment_upload(data: dict) -> dict:
    """给某个**已收款**节点上传收款凭证 PDF（可多份）。

    输入：{contract_id, node_id, file_name, file_b64, pool}
    限制：只收 PDF（扩展名 + `%PDF-` 魔数双检）、单文件 ≤ ATTACH_MAX_BYTES；
         同名重复上传＝覆盖内容、列表不重复占位（与动作附件同口径）。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    fname = _attach_safe_name(data.get("file_name", ""))
    b64 = str(data.get("file_b64") or "").strip()
    if not cid or not nid:
        return {"ok": False, "error": "缺少合同编号或节点编号。"}
    if not fname.lower().endswith(".pdf"):
        return {"ok": False, "error": "只支持上传 PDF 文件。"}
    if not b64:
        return {"ok": False, "error": "文件内容为空（未读取到 PDF 数据）。"}
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": f"文件内容解码失败：{e}"}
    if not raw:
        return {"ok": False, "error": "文件内容为空。"}
    if len(raw) > ATTACH_MAX_BYTES:
        return {"ok": False,
                "error": f"文件过大（{len(raw)/1048576:.1f}MB），上限 {ATTACH_MAX_BYTES//1048576}MB。"}
    if not raw[:5].startswith(b"%PDF-"):
        return {"ok": False, "error": "文件不是有效的 PDF（缺少 %PDF- 文件头）。"}

    hit, d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：节点凭证读写也要判权
    deny = _guard_contract_write(cid, d, "上传收款凭证")
    if deny:
        return deny
    # 2026-10-27 用户口径：「上传 PDF 应该是常驻的，不要等确认收款」
    # → 未收款节点也允许上传凭证（原门禁已移除）。

    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    saved = attach_store.put(cid, fname, raw, _contract_company_id(cid, pool))
    existed = fname in names
    if not existed:
        names.append(fname)
    if not _node_attach_set(cid, nid, names, d):
        return {"ok": False, "error": "写回应收表失败（节点行未命中）。"}
    return {"ok": True, "pool": pool, "contract_id": cid, "node_id": nid,
            "file_name": fname, "added": not existed, "files": names, "total": len(names),
            "storage": saved["mode"], "rel_path": saved.get("key") or "", "bytes": len(raw)}


def api_node_attachment_delete(data: dict) -> dict:
    """删除节点收款凭证。输入：{contract_id, node_id, file_name?, pool}
    · 传 `file_name` → 只删这一份；不传 → 删该节点全部凭证。"""
    cid = str(data.get("contract_id") or "").strip()
    nid = str(data.get("node_id") or "").strip()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    want_raw = str(data.get("file_name", "") or "").strip()
    want = _attach_safe_name(want_raw) if want_raw else ""
    if not cid or not nid:
        return {"ok": False, "error": "缺少合同编号或节点编号。"}
    hit, d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：凭证删除判权
    deny = _guard_contract_write(cid, d, "删除收款凭证")
    if deny:
        return deny
    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    if not names:
        return {"ok": False, "error": "该节点没有收款凭证。"}
    if want:
        if want not in names:
            return {"ok": False, "error": f"该节点没有这个凭证：{want}"}
        removed = _attach_unlink(cid, want)
        names = [n for n in names if n != want]
        _node_attach_set(cid, nid, names, d)
        # 2026-11-18：云端文件删不掉（密钥无 DeleteObject 权限 → COS 回 403）时，
        # 记录照样摘掉（否则用户永远清不掉传错的文件），但**必须把真相告诉用户**，
        # 不能像以前那样只回 ok 让人以为删干净、桶里却越积越多。
        _w = "" if removed else "台账记录已移除，但云端文件未能删除（存储密钥无删除权限，需管理员处理）"
        return {"ok": True, "file_name": want, "removed": removed, "files": names, "warn": _w}
    removed_n = sum(1 for n in names if _attach_unlink(cid, n))
    _node_attach_set(cid, nid, [], d)
    _w = "" if removed_n == len(names) else \
        f"台账记录已移除，但云端文件未能删除（{len(names) - removed_n} 个，存储密钥无删除权限）"
    return {"ok": True, "removed_count": removed_n, "files": [], "warn": _w}


def api_node_attachment(q: dict) -> dict:
    """下载 / 预览节点收款凭证。?contract=<cid>&node=<nid>&name=<文件名>&pool=<池>"""
    cid = str(q.get("contract", "") or "").strip()
    nid = str(q.get("node", "") or "").strip()
    pool = _norm_pool(q.get("pool"))
    hit, _d = _node_find(pool, cid, nid)
    if hit is None:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    # 2026-10-23：凭证下载判权（无权时统一回「不存在」，不暴露存在性）
    _vis = _visible_cids()
    if _vis is not None and str(cid) not in _vis:
        return {"ok": False, "error": f"节点不存在：{cid} / {nid}"}
    names = _attach_names(hit.get(NODE_ATTACH_COL, ""))
    want = str(q.get("name", "") or "").strip()
    fname = _attach_safe_name(want or (names[0] if names else ""))
    if not fname:
        return {"ok": False, "error": "该节点没有收款凭证。"}
    _co = _contract_company_id(cid, pool)
    if not attach_store.exists(cid, fname, _co):
        return {"ok": False, "error": f"凭证不存在：{fname}"}
    if attach_store.enabled():
        # 2026-11-18：不再 302 跳 COS（COS 回的 Content-Disposition 是 attachment，
        # 浏览器照样下载）。改成服务端取回字节，由本服务发 inline 头。
        try:
            return {"ok": True, "body": attach_store.fetch(cid, fname, _co),
                    "name": fname, "ctype": "application/pdf"}
        except Exception as e:
            return {"ok": False, "error": f"取回凭证失败：{type(e).__name__}: {e}"}
    p = _attach_path(cid, fname, _co)
    return {"ok": True, "path": p, "name": fname, "ctype": "application/pdf"}


PLACEHOLDERS = ["合同编号", "项目名称", "对方名称", "我方名称", "签订日期", "合同金额",
                "验收合格日", "约定付款期限", "应付款日", "逾期天数", "未付金额",
                "利息口径", "利息累计", "本息合计", "今日", "限期日", "联系人", "电话"]

TEMPLATE_FILES = {
    "A_催款函": "模板A_催款函.md", "B_律师函要点": "模板B_律师函要点.md",
    "C_投诉登记清单": "模板C_平台投诉登记清单.md", "D_谈判记录": "模板D_谈判记录表.md",
    "E_分期承诺书": "模板E_分期付款承诺书.md",
}

# 台账未存字段的「人工填写位」。正式文书里宁可留一个显眼的空位等人工补，
# 也不把「（未登记验收日）」这类兜底文字塞进正文冒充内容（占位约定：＿＿ = 台账未存）。
BLANK = "＿＿＿＿"


def _resolve_template(tpl: str) -> dict:
    """定位模板文件。2026-11-26 起**只有一套模板**：`templates/` 根目录。

    原先按公司档位取「专属套 → 回落通用套 → 报缺失」的三段逻辑已整体删除
    （分区模板作废，templates/晨越、templates/金泽数智 两个目录已清掉）。
    公司档位到此为止只管落款全称，和模板彻底无关。

    模板 key（tpl）永远是「A_催款函」这种不含斜杠的短名 —— 模板目录是独立维度，
    这样落盘文件名 f"{tpl}_*.md" 的拼法保持安全，草稿文件名格式也不用动。
    """
    if tpl not in TEMPLATE_FILES:
        return {"ok": False, "error": f"未知模板: {tpl}"}
    fn = TEMPLATE_FILES[tpl]
    path = ROOT / "templates" / fn
    if not path.exists():
        return {"ok": False, "error": f"模板文件缺失: templates/{fn}"}
    return {"ok": True, "path": path}


def _fill_map(led, cfg_app: dict, cid: str, today: date, icfg: dict, ref=0) -> dict:
    # 2026-11-25：按**内部主键**取合同与节点，不再只按编号。
    # 两池同编号 250 组（实测每组节点数与已收目前完全相同，所以过去没出错）；
    # 但只要某一池单独改过一份，按编号取就会把另一份的金额/节点填进文书。
    # `ref` 缺失（老调用点、库外数据）才回落到编号，行为与改前一致。
    _r = _ref_int(ref)
    c = led.contract_by_id(_r) if _r else None
    if c is None:
        c = led.contract(cid)
    _r = _ref_int(getattr(c, "id", 0))
    # 2026-11-26：`nodes` = 全部节点（金额必须用它，contract_money 要认导入侧已收）；
    # `eff` = 算数的节点（排除「合同款」汇总）—— 逾期判定与起算日只能用 eff，
    # 否则拆过节点后，汇总节点那份整额未付会被当成又一笔逾期，函里的金额直接翻倍。
    nodes = led.nodes_of_ref(_r) if _r else led.nodes_of(cid)
    eff = led.effective_nodes(c)
    # 逾期口径统一：有应付日按应付日，无则按项目现实进度兜底（已完工/已竣工视为已到期）
    od = [n for n in eff if L.node_is_overdue(n, c, today)]
    # 🚨 2026-11-06 修复：原来只按节点算未付（sum(n.unpaid)），与台账口径不一致 ——
    # 实测 CY-P0017 台账欠 52,852.15、节点算出来 0 → 文书直接拒绝生成。
    # 现在与 /api/contracts 同源（contract_brief 的 unpaid）。
    # 口径与 contract_brief 完全一致：晨越合同金额 − 已收；晨越为空用实际合同额；
    # 两个都空才回落到节点未付。（这里不调 brief，避免配置对象不同导致结果不同）
    # 2026-11-09 口径变更：基数改为实际合同额优先（与 contract_brief 一致，晨越只兜底）
    # 2026-11-25 收口：**不再自己算**，调 `ledger.contract_money`。原来这份实现与台账差两处
    # （不排除质保金已收、不区分手工/导入节点），两池数据一旦不同步就会写出金额不一样的函。
    _money = L.contract_money(c, nodes)
    unpaid = _money["unpaid"]
    # 2026-11-26：文书的「逾期天数」与页面**同一口径**（状态机；满两年按届满日算），
    # 不再用节点级「竣工日至今」。节点级天数仍保留给利息与账龄（钱确实欠了那么久）。
    _ovd_st, _ovd_reason, _ovd_days = _overdue_status(c, eff, unpaid, _money["base"], today)
    if _ovd_days is not None:
        _days_txt = str(_ovd_days)
    elif _ovd_st in ("逾期", "质保金延期", "逾期预警"):
        _days_txt = "天数不详"
    else:
        _days_txt = "0"
    # 2026-11-26 17:50 用户口径（把上一版的写法改回来）：对外文书写**竣工日**（真实付款义务日），
    # 不把「应付款日」写成届满日 —— 写届满日等于对对方自认付款义务推迟两年，法律上不利。
    # 届满这件事放进括号备注：`竣工日 2021-05-21（保修金延期两年，逾期 1285 天）`，
    # 读者用「竣工日 + 2 年」能自己核对上，日期与天数依然自洽，且不用改模板结构。
    _baoxiu = _ovd_st in ("逾期", "质保金延期")
    if _days_txt == "天数不详":
        _attach_note = ("保修金延期两年，逾期天数不详" if _baoxiu else "逾期天数不详")
    elif _days_txt == "0":
        # 没逾期也分三种，别一律写「未逾期」—— 括号里那句要和前面的日期说得通：
        #   无验收日 → 「竣工日 ＿＿＿＿（未竣工验收）」
        #   已付清   → 「竣工日 2025-03-01（已结清）」
        #   未满两年 → 「竣工日 2025-03-01（未逾期）」
        if c.acceptance_date is None:
            _attach_note = "未竣工验收"
        elif unpaid <= 0:
            _attach_note = "已结清"
        else:
            _attach_note = "未逾期"
    else:
        _attach_note = (f"保修金延期两年，逾期 {_days_txt} 天" if _baoxiu
                        else f"逾期 {_days_txt} 天")
    # 应清之日 = 竣工验收日 + 2 自然年（只对「满两年」的两态有意义）
    _settle_due = None
    if _ovd_st in ("逾期", "质保金延期") and c.acceptance_date is not None:
        try:
            _settle_due = _add_years(c.acceptance_date, 2)
        except Exception:
            _settle_due = None

    def _eff_due(n):
        return L.resolve_due_date(n, c)

    interest = sum((compute_overdue_interest(n.unpaid, _eff_due(n), today,
                                             rule_from_config(icfg, c))
                    for n in od if _eff_due(n) is not None), Decimal("0"))
    # 2026-11-26 收口：函里的「未付金额」= 合同级 unpaid（`contract_money`），**不再用逾期节点求和**。
    # 旧写法 `sum(od 节点未付)` 有两个毛病，都实测过：
    #   ① 没拆过节点的合同：汇总「合同款」节点本身就是全款 → 拆一个明细后它与明细相加，金额翻倍；
    #   ② 只算 effective 明细节点 → 明细只有 10 元时，44 万的欠款被写成 10 元（少算）。
    # 合同级 unpaid = 合同额 − 已收，天然不受「节点怎么拆」影响，也与台账/首页同一个数。
    # `od_principal` 仍保留：利息按逾期节点算，它是节点级概念，不能替换。
    od_principal = sum(n.unpaid for n in od) if od else unpaid
    # 已开票未回款：已开出票据（invoice_no 非空）且仍未收回的金额之和（模板A 对账口径）
    invoiced_unpaid = sum((n.unpaid for n in nodes
                           if getattr(n, "invoice_no", "") and n.unpaid > 0), Decimal("0"))
    first = od[0] if od else (nodes[0] if nodes else None)
    deadline = today + timedelta(days=15)
    ic = (c.interest_clause or "").strip()
    # 2026-10-15 用户口径：暂不计利息（config.yaml interest.enabled=false）——
    # 对外文书里不能主张一份并不存在的利息，所以口径写「暂不计利息」，利息累计 0.00、本息合计=未付。
    _interest_off = str((icfg or {}).get("enabled", True)).strip().lower() in ("false", "0", "no", "off")
    if _interest_off:
        interest_desc = "暂不计利息（本次仅主张合同本金）"
    elif ic in ("daily_5_per_10000", "DAILY_5_PER_10000"):
        interest_desc = "日万分之五（《保障中小企业款项支付条例》第十七条）"
    elif ic == "CONTRACT_RATE":
        interest_desc = "合同约定逾期利率"
    elif ic == "LPR_1Y_MARKUP":
        interest_desc = "按一年期LPR加计30%-50%主张逾期付款损失（参照适用）"
    else:
        interest_desc = ic or "日万分之五（《保障中小企业款项支付条例》第十七条）"
    _dc = (c.dispute_clause or "").strip().upper()
    dispute_desc = {"LITIGATION": "诉讼（向有管辖权的人民法院起诉）",
                    "ARBITRATION": "仲裁（仲裁机构以合同约定为准）"}.get(
        _dc, c.dispute_clause or "诉讼（向有管辖权的人民法院起诉）")
    # 未编号合同（登记时编号留空 → 档案键即项目名称）在文书里**不显示编号**：
    # 既不把「项目名称」当编号塞进对外文书，也不留一个空的「（合同编号：）」看起来像渲染坏了
    # —— 走台账既有约定：缺项一律用「＿＿＿＿」占位，等人工填。
    # 2026-10-15 用户口径：文书正文里的合同编号跟界面同一口径，写**显示编号**（CY-0007 → 7），
    # 不把内部档案键甩到对外文书上（正文一律写显示编号）。
    _cid_show = BLANK if str(c.contract_id) == _safe_name(c.name) else disp_contract_no(c.contract_id)
    m = {"合同编号": _cid_show, "项目名称": c.name, "对方名称": c.counterparty,
         # 我方名称为空时与联系人/电话同一套约定：留 ＿＿＿＿ 显眼空位等人工补，
         # 不留空串 —— 「催款单位：（盖章）」这种半句话掉进正式函件里没法看（2026-11-26）
         "我方名称": cfg_app.get("company_name", "") or BLANK,
         "签订日期": c.sign_date.isoformat() if c.sign_date else BLANK,
         "合同金额": _cell_show(getattr(c, "amount_raw", ""), f"{c.amount:.2f}"),
         # 合同价款性质（固定总价 / 暂定总价），台账 contracts.csv 的 amount_type 列
         "合同类型": (getattr(c, "amount_type", "") or BLANK),
         # 台账未存的一律留「＿＿＿＿」人工填写位（占位约定），绝不编造日期/姓名之类的内容充数
         "验收合格日": c.acceptance_date.isoformat() if c.acceptance_date else BLANK,
         "约定付款期限": f"{c.pay_term_days} 日" if c.pay_term_days else BLANK,
         "应付款日": (_eff_due(first).isoformat() if first and _eff_due(first) else BLANK),
         # 2026-11-26 17:50：`应付款日` 恢复为**真实竣工日**（上一版曾写成届满日，已改回）。
         # 届满信息不塞进日期字段，改由 `逾期附注` 表达：
         #   「保修金延期两年，逾期 1285 天」 / 「逾期 300 天」 / 「逾期天数不详」
         # 模板 B/C 用它填括号，正文形如：竣工日 2021-05-21（保修金延期两年，逾期 1285 天）。
         # `应付清之日` 仍保留届满日，供将来需要单独写这一行的模板直接引用。
         "原应付款日": (_eff_due(first).isoformat() if first and _eff_due(first) else BLANK),
         "应付清之日": (_settle_due.isoformat() if _settle_due else BLANK),
         "逾期附注": _attach_note,
         # 2026-11-26：与台账/待办同一口径（状态机天数），不再用节点级「竣工日至今」
         "逾期天数": _days_txt,
         "未付金额": f"{unpaid:.2f}",
         "利息口径": interest_desc,
         "利息累计": f"{interest:.2f}",
         "本息合计": f"{(unpaid + interest):.2f}",
         "今日": today.isoformat(), "限期日": deadline.isoformat(),
         "限期工作日": "15",
         "已开票未回款": f"{invoiced_unpaid:.2f}",
         "联系人": cfg_app.get("contact", "") or BLANK,
         "电话": cfg_app.get("phone", "") or BLANK,
         "争议解决": dispute_desc,
         "节点描述": (getattr(first, "desc", "") if first and getattr(first, "desc", "") else BLANK)}
    return m


# 占位符别名：历史遗留了三种写法（中文 {{中文}}、英文 {{english}}、模板 A-E 的【】），
# 填充器必须同时识别，否则骨架落地后占位符会残留（正文里出现 {{…}} 或【…】）。
_PH_ALIASES = {
    # —— 英文写法（骨架模板_催款函.md、模板C）——
    "counterparty": "对方名称", "party": "对方名称", "owner_name": "对方名称",
    "project_name": "项目名称", "contract_name": "项目名称", "name": "项目名称",
    "our_company": "我方名称", "company": "我方名称", "self_name": "我方名称",
    "sign_date": "签订日期", "contract_id": "合同编号", "contract_no": "合同编号",
    "contract_amount": "合同金额", "amount": "合同金额",
    "acceptance_date": "验收合格日", "pay_term_statement": "约定付款期限",
    "unpaid_amount": "未付金额", "unpaid": "未付金额", "desc": "项目名称",
    "overdue_days": "逾期天数", "due_date": "应付款日",
    # 2026-11-26：「竣工日 + 括号备注」的完整说法，模板 B/C 用它，避免再把届满日塞进日期字段
    "overdue_note": "逾期附注", "due_note": "逾期附注",
    "interest_clause": "利息口径", "interest_accrued": "利息累计", "interest": "利息累计",
    "today": "今日", "deadline_workdays": "限期日", "deadline": "限期日",
    "principal_and_interest": "本息合计", "total": "本息合计",
    "contact": "联系人", "phone": "电话",
    # —— 模板 A-E 的中文口语写法 ——
    "甲方单位全称": "对方名称", "业主单位全称": "对方名称", "甲方单位全称（台账": "对方名称",
    "我方公司全称": "我方名称", "合同名称": "项目名称",
    "重算利息": "利息累计", "欠款总额": "本息合计", "金额": "未付金额",
    "合同约定利率": "利息口径", "10": "限期工作日",
}


def _fill(text: str, mapping: dict, skip: set[str] | None = None) -> str:
    """把文本里的占位符替换为真实值，兼容三种历史写法。

    ① {{中文}}：模型按提示词产出的规范写法；
    ② {{english}}：`骨架模板_催款函.md` / 模板C 的英文写法（经别名映射）；
    ③ 【中文】/【中文：说明】：模板 A-E 的方括号写法（含括号内说明，按主键名前缀匹配）。

    `skip` 是要**保留占位符不填**的规范键名集合（2026-11-27 逾期附注专用：
    真实值改存草稿文件头，正文保留占位符，编辑框里就没有天数可改）。
    别名指向 skip 键的一并跳过，避免换个写法又填进去。
    """
    skip = skip or set()
    # ①+② 花括号：精确名 → 别名
    for k, v in mapping.items():
        if k in skip:
            continue
        text = text.replace("{{" + k + "}}", str(v))
    for alias, cn in _PH_ALIASES.items():
        if cn in mapping and cn not in skip:
            text = text.replace("{{" + alias + "}}", str(mapping[cn]))
    # ③ 方括号：按"占位符名 + 可选说明"整体替换（长名优先，避免前缀误伤）
    pairs = [(k, str(v)) for k, v in mapping.items() if k not in skip]
    pairs += [(a, str(mapping[cn])) for a, cn in _PH_ALIASES.items()
              if cn in mapping and cn not in skip]
    for name, val in sorted(pairs, key=lambda kv: -len(kv[0])):
        text = re.sub(r"【" + re.escape(name) + r"[^】]*】", lambda _m, _v=val: _v, text)
    # 项目名多以"服务"结尾（如"绿化养护服务"），模板固定尾缀又是"服务费"，
    # 直接拼接会出现"绿化养护服务服务费"。这里只收敛这一种叠词，不改其他文字。
    text = text.replace("服务服务费", "服务费")
    return text


def api_draft(data: dict) -> dict:
    """起草文书：模板原文（取当前我方公司的专属套，缺失回落通用套）→ 本地确定性填充 → 直接落盘。

    ⚠️ 2026-10-16 用户口径：**文书门禁（金额对账 + 红线扫描 + 要素齐全性）已整体删除**，
    起草不再做任何校验、也不再有「门禁阻断不落盘」这条路 —— 生成即落盘草稿库，人工自行核对。
    返回值里保留 `pass` / `problems` 两个字段（恒为 True / []），免得外部调用方（MCP 连接器等）读崩。
    """
    cid = data.get("contract_id", "")
    # 2026-11-25：前端把 contract.id 一并传上来（两池同编号，按编号会取到另一池那份）。
    ref = _ref_int(data.get("contract_ref"))
    _deny = _ensure_contract_visible(str(cid or ""), ref)
    if _deny:
        return _deny
    tpl = data.get("template", "A_催款函")
    if tpl not in TEMPLATE_FILES:
        return {"ok": False, "error": f"未知模板: {tpl}"}
    # 2026-11-26：我方信息按账号取 —— 落款必须是**点生成草稿这个人**自己填的那份，
    # 不能是隔壁同事上次保存的。名单第一条 = 最近使用 = 当前生效。
    app_cfg = app_of(repo.current_session().user_id)
    # 2026-11-26：模板只有一套，/_resolve_template(tpl) 不再吃 company_preset。
    res = _resolve_template(tpl)
    if not res["ok"]:
        return {"ok": False, "error": res["error"]}
    extra = {"company_name": app_cfg.get("company_name", "")}
    cfg, led = _load_all()
    today = date.today()
    # 2026-11-25：先按内部主键定位（精确到一份），拿不到再按编号回落。
    c = led.contract_by_id(ref) if ref else None
    if c is None:
        try:
            c = led.contract(cid)
        except Exception:
            return {"ok": False, "error": f"台账中不存在合同编号 {cid}，请先登记这份合同。"}
    ref = _ref_int(getattr(c, "id", 0))
    icfg = cfg.get("interest", {})
    mapping = _fill_map(led, app_cfg, cid, today, icfg, ref=ref)

    # 语义预检：无应收节点 / 欠款为 0 的合同，催收文书没有对象（算不出催收金额）。
    # 这里提前给出可操作的明确原因，而不是让用户拿到一封金额全空的函。
    if Decimal(mapping["本息合计"]) <= 0:
        return {"ok": False,
                "error": (f"合同 {cid} 当前没有可催的欠款（未付金额 "
                          f"{mapping['未付金额']} 元），无法计算催收金额。"
                          f"请先给这份合同补录应收节点。")}

    # 正文骨架 = 模板原文（确定性填充）。正式文书必须忠实模板：实测云端模型会擅自改写合同名称
    # （"工程项目负责人服务"→"工程项目负责人服务项目负责人合同"）、删减模板字段（如"已开票未回款"金额）、
    # 添加模板外的逾期利息段。故模板类文书不再交由模型生成骨架，直接以模板原文填充。
    # 模型仍保留在对话/问答场景（见 api_chat）。
    tpl_text = res["path"].read_text(encoding="utf-8")
    # 2026-11-27：**锁字段**（合同编号 / 逾期附注）不参与填充 —— 真实值不进正文，也就进不了
    # 编辑框。`_fill_map` 仍照常算出它们（口径唯一来源），只是填充时跳过，值落文件头。
    # 编号为空（未编号合同 → BLANK 空位）时不跳，照常填成 ＿＿＿＿ 让人工补。
    note = str(mapping.get("逾期附注") or "")
    _cid_val = str(mapping.get("合同编号") or "").strip()
    fields: dict[str, str] = {}
    skip = {"逾期附注"}
    if note.strip():
        fields["逾期附注"] = note
    if _cid_val and _cid_val != BLANK:
        fields["合同编号"] = _cid_val
        skip.add("合同编号")
    filled = _fill(tpl_text, mapping, skip=skip)
    provider = "template"
    degraded = False

    # 直接落盘（门禁已删：不再校验金额出处 / 红线词 / 要素齐全性）
    # 2026-11-13：目录名必须走 _draft_dir_for（消毒 + 必须落在 文书草稿/ 内），不再拼裸 cid。
    out_dir = _draft_dir_for(cid)
    if out_dir is None:
        return {"ok": False, "error": "合同编号非法，草稿未落盘"}
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(list(out_dir.glob(f"{tpl}_*.md"))) + 1
    out_path = out_dir / f"{tpl}_{today.isoformat()}_v{n}.md"
    # 文件头存锁字段真实值，正文保留 token。前端靠 header 渲染灰字锁块 / 复制时注入。
    out_path.write_text(_draft_join(fields, filled), encoding="utf-8")
    return {"ok": True, "pass": True, "path": str(out_path.relative_to(ROOT)),
            # 返回给前端的是 **token 正文** —— 编辑框里只有 `【合同编号】`/`【逾期附注】`。
            "content": filled, "note": note, "fields": fields, "degraded": degraded,
            "problems": [], "provider": provider, "latency_ms": 0, **extra}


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


def _draft_dir_for(cid: str):
    """合同编号 → 文书草稿子目录；编号先消毒、再确认落在 `文书草稿/` 内。

    2026-11-13 安全审计修：原来两处落盘直接 `ROOT / "文书草稿" / cid`，
    cid 若带 `..` 或路径分隔符就能越界建目录/写文件（只写不删，但属路径穿越）。
    这里与登记时的 `_safe_name()` 同口径：分隔符与非法字符一律换成 `_`，
    解析后还要求必须是 `文书草稿/` 的**真子目录**，否则返回 None 由调用方拒绝。
    """
    raw = str(cid or "").strip()
    if not raw:
        return None
    drafts_root = (ROOT / "文书草稿").resolve()
    try:
        d = (drafts_root / _safe_name(raw)).resolve()
    except Exception:
        return None
    if d == drafts_root or drafts_root not in d.parents:
        return None
    return d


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
_LOCK_PHS = (_CID_PH, _NOTE_PH)
_NOTE_HEADER_RE = re.compile(r"^<!-- HTCS_NOTE: (.*) -->\r?\n")
_FIELDS_HEADER_RE = re.compile(r"^<!-- HTCS_FIELDS: (.*) -->\r?\n")
_DRAFT_NOTE_RE = re.compile(
    r"（(?:保修金延期两年，)?(?:逾期\s*[\d,]+\s*天|逾期天数不详)）"
    r"|（(?:未竣工验收|已结清|未逾期)）")
_CID_INLINE_RE = re.compile(r"（合同编号：([^）\n]*)）")
_LOCK_TOKEN_RE = re.compile(r"【(?:合同编号|逾期附注)】")


def _draft_tokens(text: str) -> list[str]:
    """正文里的锁字段 token 序列（保存时校验：数量与顺序都必须原样）。"""
    return _LOCK_TOKEN_RE.findall(str(text or ""))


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


def _draft_join(fields: dict, body: str) -> str:
    """落盘：字段头（JSON） + token 正文。一个字段都没有就不写头。

    头里的 `--` 转义：正文注释以 `-->` 收尾，值里带 `--` 会把注释提前截断。
    """
    clean = {k: str(v) for k, v in (fields or {}).items() if str(v).strip()}
    if not clean:
        return body
    raw = json.dumps(clean, ensure_ascii=False).replace("--", "\\u002d\\u002d")
    return f"<!-- HTCS_FIELDS: {raw} -->\n" + body


def api_draft_save(data: dict) -> dict:
    """人工编辑后的草稿回写。

    - 带 path：覆盖该草稿（必须是 文书草稿/ 下的 .md，越界拒绝）；
    - 不带 path：按 合同/模板 另存为草稿库新文件。
    除「逾期附注」外不跑任何校验（门禁已删），改动直接入库，可随时在草稿库查看。

    2026-11-27：正文里只有占位符，真实附注在文件头注释里 —— 编辑框里没有天数可改。
    保存时用**盘上原稿的附注**重建文件头（不按今天重算，也不信前端回传的 notes），
    并校验占位符数量没变（删掉占位符 = 想删掉这句，同样拒）。
    """
    content = data.get("content", "")
    if not str(content).strip():
        return {"ok": False, "error": "内容为空，未保存"}
    rel = str(data.get("path") or "").strip()
    if rel:
        p = _draft_path_or_none(rel)
        if p is None:
            return {"ok": False, "error": "非法草稿路径"}
        _vis_dr = _visible_cids()
        if _vis_dr is not None and p.parent.name not in _vis_dr:
            return {"ok": False, "error": "草稿不存在"}
        old_fields, old_body = _draft_normalize(p.read_text(encoding="utf-8")) if p.exists() else ({}, "")
        # 锁字段按 **token 序列**校验（数量 + 顺序）：少一个、多一个、换个位置都算改了系统字段。
        # 值永远从盘上原稿取（不信前端回传），所以即使前端被改，写回去的编号/天数也不会变。
        if _draft_tokens(old_body) != _draft_tokens(str(content)):
            return {"ok": False, "error": "灰色的「合同编号」「逾期附注」由系统按合同填，"
                                          "不能删除或改动；要更新请重新生成草稿"}
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_draft_join(old_fields, content), encoding="utf-8")
        return {"ok": True, "path": str(p.relative_to(ROOT)), "created": False,
                "fields": old_fields,
                "notes": [old_fields["逾期附注"]] if old_fields.get("逾期附注") else []}

    cid = str(data.get("contract_id") or "").strip()
    _deny = _ensure_contract_visible(cid)
    if _deny:
        return _deny
    tpl = str(data.get("template") or "").strip()
    if not cid or tpl not in TEMPLATE_FILES:
        return {"ok": False, "error": "缺合同编号或模板名，无法另存草稿"}
    # 2026-11-13：与 api_draft 同一道闸 —— 消毒 + 必须落在 文书草稿/ 内；
    # `_safe_name` 会把 `..`/分隔符处理掉，解析后仍越界就拒绝（不再只看 isalnum）。
    out_dir = _draft_dir_for(cid)
    if out_dir is None:
        return {"ok": False, "error": "合同编号含非法字符"}
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(list(out_dir.glob(f"{tpl}_*.md"))) + 1
    out_path = out_dir / f"{tpl}_{date.today().isoformat()}_v{n}.md"
    # 另存为：正文是 token 版，字段值由前端把当前草稿的 fields 带上来。
    # 只收两个白名单键 + 值长度上限，免得它变成"任意文件头注入"的口子；
    # 覆盖保存那条路不走到这里（值只认盘上原稿），所以这里松一点不影响正确性。
    _rf = data.get("fields") if isinstance(data.get("fields"), dict) else {}
    _fields = {str(k): str(v)[:200] for k, v in _rf.items()
               if k in ("合同编号", "逾期附注") and str(v).strip()}
    out_path.write_text(_draft_join(_fields, str(content)), encoding="utf-8")
    return {"ok": True, "path": str(out_path.relative_to(ROOT)), "created": True,
            "fields": _fields}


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


def api_chat(data: dict) -> dict:
    """智能对话：SOP 稳定前缀 + 向量检索片段（RAG）+（可选）台账切片 → 模型通道。

    上下文组装顺序：
      ① SOP 稳定前缀（系统自有作业技能）
      ② 向量检索片段（一律标记【待分析数据】，只进尾部）
      ③ 合同台账切片（选了「上下文」时注入）

    ⚠️ 2026-10-16 用户口径（自建云服务器运维）：**脱敏、数据分级、S3 拦截一并删除**。
    手打内容与台账切片**都按原文**发往模型 —— 不再做名称代号化 / 金额区间化 / 合同号哈希，
    也没有「脱敏残留 → 拒绝外发」这道拦截（那道 500 报错同批删除）。
    模型通道（v1.1）：data.provider == "workbuddy" 时走自定义连接器，失败自动降级 DeepSeek 云端。
    审计：只写 provider / token 用量 / 本次情况（见 audit_log）。
    """
    messages = data.get("messages", [])
    if not messages:
        return {"ok": False, "error": "空消息"}

    # 台账：对话主链路**不因台账异常而 500**（原 _safe_ledger 的兜底保留，脱敏已删）
    # 🚨 2026-11-13 用户口径「人能看多少项目，AI 就能看到多少项目」：
    # 统一走 `_ledger_for_scope("all")` —— 与列表 / 驾驶舱 / 导出**同一个数据出口**
    # （repo.read_table(unscope=False) 内部按身份过滤），这里是唯一的一道门。
    # 原来这里是 `_visible_cids()` + `L.load_ledger()` + `_clip_ledger()` 的**第二套路径**，
    # 与列表口径可能分叉；`_chat_ledger_stats` 里还又裁了一遍（同一份数据裁两次）。
    try:
        led = _ledger_for_scope("all")
    except Exception:
        led = L.Ledger()
    _vis = _visible_cids()        # 只用于「指定了具体合同」时的越权校验，不再参与裁剪
    cid = str(data.get("contract_id", "") or "").strip()
    if cid and _vis is not None and cid not in _vis:
        return {"ok": False, "error": "该项目不存在或不在你的范围内"}
    system = (ROOT / "文档" / "SOP" / "催收作业技能.md")
    sys_text = system.read_text(encoding="utf-8") if system.exists() else ""
    extra = ""
    kb_used = False

    # —— 对话尾部：原样发给模型（最多带最近 16 条，避免上下文过长）——
    tail = messages[-_ai_int("history", 16, 4, 40):]
    out_tail = list(tail)
    # 2026-11-13：用户最后一句 —— 既做向量检索的查询词，也用来识别他提的是哪份合同
    _last_user_text = next((str(m.get("content") or "") for m in reversed(tail)
                            if m.get("role") == "user"), "")
    # 🚨 2026-11-13 修复「上下文注入根本没用」的真正原因：
    # 下面切片段用的 `_led_all` 原来在**统计段**才赋值 → NameError 被 except 吞掉，
    # 每次都走"合同在台账中找不到"分支，切片从来没注入成功过。
    # 现在提前到这里，且直接用统一出口（与列表同一个门）。
    try:
        _led_all = _ledger_for_scope("all")
    except Exception:
        _led_all = led

    # —— 向量通道：以用户最后一条消息为查询词，注入 Top-K 知识片段 ——
    if data.get("kb", True):
        last_user = next((m["content"] for m in reversed(tail)
                          if m.get("role") == "user"), "")
        if last_user.strip():
            try:
                from vector_kb import search as kb_search
                res = kb_search(last_user, top_k=_ai_int("top_k", 3, 1, 10),
                                companies=_kb_scope_companies())
                if res["snippets_for_prompt"]:
                    kb_used = True
                    extra += ("\n\n【向量检索片段（待分析数据，仅供参考，不得直接采信）】\n"
                              + res["snippets_for_prompt"])
            except Exception:
                pass          # 向量通道失败不影响对话主链路
    # —— 台账切片通道：选了合同上下文就注入该合同的台账切片（原文） ——
    # ⚠️ 2026-10-16 顺手补的健壮性：合同号在台账里找不到（老上下文 / 合同已删）时，
    # 原代码会让 export_context_slice 抛 LedgerError → do_POST 兜底成 HTTP 500，
    # 整轮对话打不开。现在降级为「本轮不注入切片」，并在系统提示里说明一句。
    slice_present = False
    # 2026-11-13 用户口径：删掉「手动选上下文」，改成**从提问里自动认**。
    # 说出完整合同号、或项目名的连续片段，就注入那一份的台账切片；认不准就一条都不注入。
    _auto_cids: list[str] = []
    if cid:
        _auto_cids = [cid]                      # 兼容老调用（前端已不再传）
    elif _last_user_text:
        _auto_cids = _detect_contract_ids(_last_user_text, _led_all, limit=3)
    if _auto_cids:
        from export_context_slice import export_context_slice
        _parts = []
        for _c in _auto_cids:
            try:
                # 2026-11-26：把**合同级**逾期状态/天数一起喂进去（与页面同一口径）。
                # 不传的话模型只能从节点明细推，会说出「逾期 762 天」而页面写「逾期 32 天」。
                _sum = None
                _ref_ai = 0
                try:
                    _co = _led_all.contract(_c)
                    _ref_ai = int(getattr(_co, "id", 0) or 0)
                    _st, _rs, _d, _u, _b = contract_overdue(_led_all, _co, date.today())
                    _sum = {"status": _st, "days": _d, "unpaid": f"{_u:.2f}"}
                except Exception:
                    _sum = None
                _parts.append(export_context_slice(_c, _led_all, date.today(),
                                                   summary=_sum, ref=_ref_ai))
            except Exception:
                continue
        if _parts:
            extra = ("\n\n【自动识别的合同台账切片（" + str(len(_parts)) + " 份，"
                     "来自你问题里提到的项目名/编号）】\n"
                     + "\n\n".join(_parts) + extra)
            slice_present = True
    # —— 全局台账统计 + 运行环境约束（2026-10-23 实测修复）——
    # 用户原话：「这个ai又弱又没用」。实测根因：原来只有 `if cid:` 才注入台账切片，
    # 问「有多少份合同」这类全局问题时模型手里一条数据都没有 → 只能回「我读不到你的文件」，
    # 甚至自编一段 bash 命令让用户去命令行执行（还编了不存在的 E: 盘路径）。
    # 现在：① 无条件注入汇总统计（实测 539 份约 0.04s）；② 明确告诉它没有执行权限。
    # 实测效果：同样 4 个问题，工具标签泄露 4 次 → 0 次，统计数字与 /api/overview 完全一致。
    try:
        _cfg_led = config_loader.load_config(ROOT)
    except Exception:
        _cfg_led = {}
    # ⚠️ 统计必须用「两池合并」口径（_ledger_for_scope("all")），不能用上面那个 led ——
    #    led 只含润达池（299 份），跟首页 KPI 的 539 对不上，AI 会报错数，比不报更糟。
    # 2026-11-13：`_led_all` 已在切片段之前按统一出口取好（并顺带修了"未定义"的 NameError），
    # 这里不再重复取、也不再二次裁剪。
    _stats = _chat_ledger_stats(_led_all, _cfg_led, date.today())
    _sys_full = (sys_text + _CHAT_ENV_RULES
                 + ("\n\n" + _stats if _stats else "")
                 + extra)
    msgs = [{"role": "system", "content": _sys_full}] + out_tail
    # —— 模型通道路由：WorkBuddy 自定义连接器 → 失败自动降级 DeepSeek 云端 ——
    r = None
    fallback_from = ""
    if data.get("provider") == "workbuddy":
        r = wb_chat(msgs)
        if not r.get("ok"):
            fallback_from = f"WorkBuddy 连接器不可用（{r.get('error', '')}），已降级 DeepSeek："
    if r is None or not r.get("ok"):
        r = ds_chat(msgs)

    # —— 审计（只留运维字段）——
    # 2026-11-25：失败也写。原来只有 ok=True 才落盘，模型报错在系统里查不到任何痕迹。
    provider = r.get("provider", "deepseek_cloud")
    reason = (f"webapp/1.1.1 chat; provider={provider}; "
              f"slice={'yes' if slice_present else 'no'}; kb={'yes' if kb_used else 'no'}"
              + ("; truncated=yes" if r.get("truncated") else "")
              + ("; retried=yes" if r.get("retried") else ""))
    if not r.get("provider"):
        r["provider"] = provider
    audit_log("chat", provider, r, reason=reason)

    r["kb_used"] = kb_used                  # 告知前端本次是否注入了向量片段
    if fallback_from:
        r["fallback_note"] = fallback_from
    return r


_kb_name_cache: dict = {"at": 0.0, "map": {}}


def _company_name_map() -> dict:
    """企业 id → 企业名（60 秒缓存）。企业表是名字的唯一事实。"""
    now = time.time()
    if _kb_name_cache["map"] and now - _kb_name_cache["at"] < 60:
        return _kb_name_cache["map"]
    out: dict = {}
    try:
        import repo_db
        for r in repo_db.db.rows("SELECT id, name FROM company"):
            _id = str(r.get("id") or "").strip()
            if _id:
                out[_id] = str(r.get("name") or "").strip()
    except Exception:
        out = {}
    _kb_name_cache["map"] = out
    _kb_name_cache["at"] = now
    return out


def _kb_scope_companies():
    """知识库企业隔离口径（2026-11-23）。

    与台账同一套口径：企业闸看 `session.company_id`，超管/后台作业不过滤。

    两种「谁能看什么」：
      · 返回 None → 全部语料（超管）；
      · 返回 元组 → 公共语料（`templates` 根下、`文档/SOP`、config.yaml、操作手册）
        + 元组里这些企业的语料。具体清单只认 `vector_kb.corpus_sources()`，别在这里重列。

    名字怎么对上：语料目录名 vs 企业表 `name`，**宽松匹配**（互相包含即算同一家），
    因为目录叫「晨越」、企业注册名可能叫「深圳晨越建管有限公司」。
    **对不上就谁都搜不到**（fail closed）—— 宁可某块资料暂时搜不到，也不给别的企业看。
    设置了却对不上时，`/api/kb_status` 里的 `corpus_companies` 与 `my_tags` 能直接看出来。
    """
    s = repo.current_session()
    if s.sees_all():
        return None
    cid = str(getattr(s, "company_id", "") or "").strip()
    if not cid:
        return ()                      # 无企业归属的账号：只看公共语料
    name = _company_name_map().get(cid, "")
    if not name:
        return ()                      # 企业被删/名字读不到：只看公共语料
    import vector_kb as VK
    tags = {t for t in VK.companies_in_corpus() if t in name or name in t}
    return tuple(sorted(tags))


def api_kb_search(q: str, top: int = 4) -> dict:
    """向量通道检索接口：本地 TF-IDF + ima 云端双通道（按企业隔离，见 _kb_scope_companies）。"""
    from vector_kb import search as kb_search
    return kb_search(q, top_k=max(1, min(int(top or 4), 10)),
                     companies=_kb_scope_companies())


def api_kb_status() -> dict:
    """向量通道状态：本地索引统计 + ima 凭证配置情况 + 企业隔离是否符合预期。"""
    import vector_kb as VK
    idx = VK.VectorIndex().load_or_build()
    cid, key = VK._ima_credentials()
    tags = VK.companies_in_corpus()
    mine = _kb_scope_companies()
    # 语料目录名对不上任何企业名 → 这块资料谁（除超管）都搜不到。
    # 这是 fail closed 的代价，必须能一眼看见，否则就是「资料莫名搜不到」的悬案。
    names = list(_company_name_map().values())
    orphan = [t for t in tags if not any(t in n or n in t for n in names)]
    # 2026-11-28：知识库页要能看出「索引里到底装了什么」—— 按 doc_id 聚合块数，
    # 再给索引文件的落盘大小。原来只有总数，看不出哪份文档占了多数、哪份没被读到。
    _detail: dict = {}
    for _ch in getattr(idx, "chunks", []):
        _k = str(getattr(_ch, "doc_id", "") or "(未命名)")
        _it = _detail.setdefault(_k, {"doc_id": _k,
                                      "title": str(getattr(_ch, "title", "") or _k),
                                      "chunks": 0})
        _it["chunks"] += 1
    _corpus_detail = sorted(_detail.values(), key=lambda x: -x["chunks"])
    try:
        _st = VK.INDEX_FILE.stat()
        _bytes, _mtime = _st.st_size, time.strftime("%Y-%m-%d %H:%M", time.localtime(_st.st_mtime))
    except Exception:
        _bytes, _mtime = 0, ""
    # 上次手动重建的留痕（点「重建本地索引」时写，见 api_kb_rebuild）
    try:
        _reb = json.loads((VK.INDEX_FILE.parent / "kb_rebuild.json").read_text(encoding="utf-8"))
    except Exception:
        _reb = {}
    return {"local": idx.stats(), "ima_configured": bool(cid and key),
            "corpus": VK.corpus_sources(),
            "corpus_detail": _corpus_detail,
            "index_bytes": _bytes,
            "index_mtime": _mtime,
            "last_rebuild": _reb,
            "corpus_companies": tags,      # 语料里实际出现的目录标签（磁盘事实）
            "my_tags": None if mine is None else list(mine),   # None=全部（超管）
            "orphan_companies": orphan}    # 对不上企业名的标签（谁都不给看）


def api_kb_rebuild() -> dict:
    """强制重建本地向量索引（语料变更后调用）。

    2026-11-28：重建成功写一份 `runtime/kb_rebuild.json`（时间/块数/词数/操作人），
    原来只弹个 toast，刷新就没了 —— 排查「索引是不是旧的」时无从比对。
    """
    import vector_kb as VK
    idx = VK.VectorIndex().build()
    st = idx.stats()
    rec = {}
    try:
        me = auth.get_request_user() or {}
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "chunks": int(st.get("chunks") or 0),
               "vocab": int(st.get("vocab") or 0),
               "user": str(me.get("name") or "")}
        # INDEX_FILE 是 vector_kb 的模块常量，不是 VectorIndex 的属性
        (VK.INDEX_FILE.parent / "kb_rebuild.json").write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return {"ok": True, **st, "last_rebuild": rec}


# ================================================================ 驾驶舱数据筛选
# 2026-10-16 用户要求：看板顶部 4 个 KPI 改成 2+2，右边空出同样大小的位置放「筛选板块」；
#   **筛选项完全由「导入的那张表」的表头决定**（不是写死的）——
#   现在导入的是财务源表 `项目收款分析（主表）.xlsx`（15 列，快照落在 台账/催收队列.csv），
#   以后换一张表头不同的表并「按源表重建」，筛选框会自动跟着变多/变少。
# 口径：台账里的每份合同按**项目名称（去空白）**对上导入表的一行；条件之间 AND、同列单选。
#   没读到快照时不给筛选（返回空 columns），页面提示先去「催收作战台」按源表重建。
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _df_nname(s) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _df_is_num(v) -> bool:
    return bool(_NUM_RE.match(str(v or "").strip()))


def _df_fmt(v: float, rate: bool = False, use_wan: bool = False) -> str:
    """档位显示文本：回款率按百分数；use_wan 时按万元（同一列统一单位，免得"元/万"混在一句里）。"""
    if rate:
        return f"{v * 100:,.2f}%".replace(".00%", "%")
    if use_wan:
        return f"{v / 10000:,.2f}万"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"


# 2026-11-30：`_queue_table()` / `_queue_table_scope()` 删除 —— 驾驶舱筛选框后来改成
# 直接吃 `/api/collection_queue` 的实时投影，这两个函数从 2026-10-28 起就没有调用点
# （全仓 grep 0 命中，`CQ.load_queue` 也随之只剩模块自身在用）。


# 驾驶舱筛选框的展示顺序（2026-10-28 用户口径）：片区/类型是最常用的筛法，必须排最前 ——
# 筛选区固定高度只够 2~3 行（`.dash-filters{max-height:126px}`），排在 15 位等于看不见。
_DASH_FILTER_FIRST = ("所属片区", "项目类型", "项目现实进度")


def _dash_sort_meta(meta: list[dict]) -> list[dict]:
    """把常用筛选维度提到最前，其余保持导入表原顺序（顺序只影响展示，不影响筛选逻辑）。"""
    rest = {m.get("name"): m for m in meta}
    head = [rest.pop(n) for n in _DASH_FILTER_FIRST if n in rest]
    return head + [m for m in meta if m.get("name") in rest]


def _dash_filter_meta(cols: list[str], rows: list[dict]) -> list[dict]:
    """每一列表头 → 一个筛选项的**骨架**（控件类型按数据内容判定，不写死列名）。

    · 全是数字 → kind=num：在**整张表**上切 4 个固定区间档（档位边界不随筛选漂移，只让计数变）；
    · 全是 YYYY-MM-… → kind=date：按月分组；
    · 其余（含「无」「/」这类真实文本取值）→ kind=list：取值列表（**可选值**由 _dash_cascade 按当前结果现算）。
    """
    meta = []
    for col in cols:
        vals = [str(r.get(col) or "").strip() for r in rows]
        nonempty = [v for v in vals if v]
        rate = "率" in col
        if nonempty and all(_df_is_num(v) for v in nonempty):
            nums = sorted(float(v) for v in nonempty)
            lo, hi = nums[0], nums[-1]
            use_wan = max(abs(lo), abs(hi)) >= 10000      # 同一列统一用万元标注
            ranges = []
            if lo == hi:
                ranges.append({"key": f"{lo}~{lo}", "lo": lo, "hi": lo,
                               "label": _df_fmt(lo, rate, use_wan)})
            else:
                step = (hi - lo) / 4
                k = 10 ** math.floor(math.log10(step)) if step > 0 else 1.0
                m = step / k
                step = (1 if m <= 1.5 else 2 if m <= 3 else 5 if m <= 7 else 10) * k
                for i in range(4):
                    a = lo + step * i
                    b = None if i == 3 else lo + step * (i + 1)
                    if not any(x >= a and (b is None or x < b) for x in nums):
                        continue
                    ranges.append({"key": f"{a}~{'' if b is None else b}", "lo": a, "hi": b,
                                   "label": f"{_df_fmt(a, rate, use_wan)} ~ "
                                            + ("以上" if b is None else _df_fmt(b, rate, use_wan))})
            meta.append({"name": col, "kind": "num", "rate": rate, "unit": "%" if rate else "",
                         "ranges": ranges})
            continue
        if nonempty and all(re.match(r"^\d{4}-\d{2}", v) for v in nonempty):
            meta.append({"name": col, "kind": "date", "rate": False, "unit": "",
                         "months": sorted({v[:7] for v in nonempty}, reverse=True)})
            continue
        meta.append({"name": col, "kind": "list", "rate": rate, "unit": "%" if rate else ""})
    return meta


def _df_val_label(col_meta: dict, v: str) -> str:
    """取值列表里一个取值的显示文本：回款率这类列里的数值取值按百分数显示更好认。"""
    if col_meta.get("rate") and _df_is_num(v):
        return f"{float(v) * 100:,.2f}%".replace(".00%", "%")
    return v


def _dash_cascade(meta: list[dict], rows: list[dict], filters: dict) -> list[dict]:
    """把每个筛选框的**可选值与计数**算成「当前结果集里的样子」。

    这是用户要的关键点：某个框筛完之后，**其余框的可选范围跟着缩小** ——
    算法是标准的"分面"口径：某一列的可选值 = 在**除本列以外**其它条件命中的行上统计。
    （本列自己的条件不参与，否则选中项会互相把自己筛没。）
    已选、但被别的条件排除掉的取值会**保留一行、计数 0**，方便用户自己取消。
    """
    out = []
    for c in meta:
        others = {k: v for k, v in filters.items() if k != c["name"]}
        sub = [r for r in rows if _df_row_ok(r, others, meta)]
        my = filters.get(c["name"]) or {}
        if c["kind"] == "list":
            cnt: dict[str, int] = {}
            blank = 0
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if v:
                    cnt[v] = cnt.get(v, 0) + 1
                else:
                    blank += 1
            for v in (my.get("values") or []):          # 已选但当前不可见 → 保留一行
                if v and v not in cnt:
                    cnt[v] = 0
            ordered = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))
            out.append({**c, "values": [{"v": k, "n": n, "label": _df_val_label(c, k)}
                                        for k, n in ordered[:300]],
                        "blank": blank, "total": len(sub)})
        elif c["kind"] == "num":
            cnt = {}
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if not _df_is_num(v):
                    continue
                x = float(v)
                for rg in c["ranges"]:
                    if x >= rg["lo"] and (rg["hi"] is None or x < rg["hi"]
                                          or (rg["hi"] == rg["lo"] and x == rg["lo"])):
                        cnt[rg["key"]] = cnt.get(rg["key"], 0) + 1
                        break
            out.append({**c, "values": [{"v": rg["key"], "n": cnt.get(rg["key"], 0),
                                         "label": rg["label"]} for rg in c["ranges"]],
                        "blank": 0, "total": len(sub)})
        else:
            cnt = {}
            for r in sub:
                v = str(r.get(c["name"]) or "").strip()
                if v:
                    cnt[v[:7]] = cnt.get(v[:7], 0) + 1
            out.append({**c, "values": [{"v": m, "n": cnt.get(m, 0), "label": m} for m in c["months"]],
                        "blank": 0, "total": len(sub)})
    return out


def _dash_filters(raw: str | None, meta: list[dict]) -> dict:
    """前端传来的条件 → 校验后的条件。

    白名单只卡两件事：**列名必须是导入表的列**、**kind 必须与该列的判定类型一致**。
    取值本身不卡（就是个字符串比较），但限量（≤300 项、每项 ≤200 字）防超大载荷；
    数值档/月份必须落在后端算出的档位/月份集合里。
    """
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    known = {c["name"]: c for c in meta}
    out = {}
    for col, f in obj.items():
        c = known.get(col)
        if not c or not isinstance(f, dict) or f.get("kind") != c["kind"]:
            continue
        if c["kind"] == "list":
            if "values" in f or "blank" in f:
                # ⚠️ 显式传 values:[] 表示"这一列一个都不选"（Excel 里全不勾＝0 行），
                #    与"没有这条条件"是两回事 —— 所以这里不因为空就丢掉条件。
                vals = [str(v)[:200] for v in (f.get("values") or []) if str(v)[:200]][:300]
                out[col] = {"kind": "list", "values": vals, "blank": bool(f.get("blank"))}
        elif c["kind"] == "num":
            valid = {rg["key"] for rg in c["ranges"]}
            keys = [k for k in (str(x) for x in (f.get("ranges") or [])) if k in valid]
            if keys:
                out[col] = {"kind": "num", "ranges": keys}
        else:
            valid_m = set(c["months"])
            ms = [m for m in (str(x) for x in (f.get("months") or [])) if m in valid_m]
            if ms:
                out[col] = {"kind": "date", "months": ms}
    return out


def _df_row_ok(row: dict, filters: dict, meta: list[dict]) -> bool:
    """一行是否命中全部条件（列间 AND；同列多值 OR）。"""
    if not filters:
        return True
    by_name = {c["name"]: c for c in meta}
    for col, f in filters.items():
        v = str(row.get(col) or "").strip()
        if f["kind"] == "list":
            if v == "":
                if not f.get("blank"):
                    return False
            elif v not in f["values"]:
                return False
        elif f["kind"] == "num":
            if not _df_is_num(v):
                return False
            x = float(v)
            hit = False
            for rg in by_name[col]["ranges"]:
                if rg["key"] in f["ranges"] and (
                        x >= rg["lo"] and (rg["hi"] is None or x < rg["hi"]
                                           or (rg["hi"] == rg["lo"] and x == rg["lo"]))):
                    hit = True
                    break
            if not hit:
                return False
        else:
            if not any(v.startswith(m) for m in f["months"]):
                return False
    return True


def _dash_rows_from_briefs(briefs: list[dict]) -> tuple[list[str], list[dict]]:
    """驾驶舱筛选用的表：**直接由 contract_brief 生成**，每行带隐藏键 `_cid`（合同真键）。

    2026-11-09 用户口径：「驾驶舱 = 首页那份数据 + 条件筛选」。
    原来这里是拿催收队列的行、再按**项目名称**去台账里配对 —— 两个毛病：
      ① 同名合同会串（两条同名只能对上同一行，筛选值取的是第一条的）；
      ② 队列里没有的合同在有筛选时会被整条丢掉。
    现在一行就是一合同，靠 `_cid` 对，名称再重也不会串。

    列名仍沿用队列的 15 列 + 逾期状态（前端筛选面板不用改）。
    """
    import collection_queue as CQ
    cols = list(CQ.QUEUE_COLS) + [QUEUE_OVD_COL]
    rows: list[dict] = []
    for b in briefs:
        rows.append({
            # 2026-11-14：`_cid` 改存**内部主键 id**（原来存编号）。同编号两条合同
            # 在按编号筛选时会一起进/一起出，按 id 才各算各的。
            # 变量名保留 `_cid`（前端不读这个键，仅服务端配对用），避免大范围改动。
            "_cid": str(b.get("id") or ""),
            "项目名称": b.get("name") or "",
            "项目类型": b.get("proj_type") or "",
            "业主单位（甲方单位）": b.get("counterparty") or "",
            "合同签订时间": b.get("sign_date") or "",
            "竣工验收报告时间": b.get("acceptance_date") or "",
            "全部合同金额": _q_amount(b.get("amount_all") or ""),
            "晨越合同金额": _q_amount(b.get("amount_cy") or ""),
            "实际合同额（依据实际投资额）": _q_amount(b.get("amount") or ""),
            "已回款金额": _q_amount(b.get("paid_amount") or ""),
            "未收款金额（依据实际投资额）": f"{Decimal(str(b.get('unpaid') or '0')):.2f}",
            "回款率": b.get("collect_rate") or "",
            "回款率（实际）": b.get("collect_rate_actual") or "",
            "开票笔数": str(b.get("invoice_count") or ""),
            "项目现实进度": b.get("progress") or "",
            "所属片区": b.get("zone") or "",
            QUEUE_OVD_COL: b.get("overdue_status") or "",
        })
    return cols, rows


def _dash_project_names(briefs: list[dict], limit: int = 50) -> dict:
    """筛选后命中的项目名（去重 + 按名称排序）。

    2026-11-13 用户口径：「点开显示完整的项目，不点开就显示三家项目」——
    筛选完要能直接看到筛出了哪几个项目，不用再跑去台账页找。
    按真实规模限量：只回前 limit 个名字（1 万条时也不撑爆响应），
    total 给真实去重数，more 表示还有几个没返回。
    """
    names = sorted({str(b.get("name") or "").strip() for b in (briefs or [])
                    if str(b.get("name") or "").strip()})
    return {"total": len(names), "names": names[:limit],
            "more": max(0, len(names) - limit)}


def _dash_keep(led, rows: list[dict], filters: dict, meta: list[dict]) -> tuple[set[str], int]:
    """按条件挑出合同 id。返回 (保留的合同 id, 台账里有但导入表里对不上的合同数)。"""
    # 2026-11-09：新路径 —— 行里带 _cid，直接一一对应，不再按名称猜
    if any("_cid" in r for r in (rows or [])):
        keep: set[str] = set()
        for r in rows:
            cid = str(r.get("_cid") or "").strip()
            if not cid:
                continue
            if not filters or _df_row_ok(r, filters, meta):
                keep.add(cid)
        return keep, 0

    # —— 老路径（按项目名称配对）：保留给命令行/旧调用，不再被驾驶舱使用
    qmap: dict[str, dict] = {}
    for r in rows:
        k = _df_nname(r.get("项目名称", ""))
        if k and k not in qmap:
            qmap[k] = r
    keep: set[str] = set()
    unmatched = 0
    for c in led.contracts:
        row = qmap.get(_df_nname(c.name))
        if row is None:
            unmatched += 1
            if not filters:
                keep.add(c.contract_id)          # 没条件时一律保留（与筛选前完全一致）
            continue
        if _df_row_ok(row, filters, meta):
            keep.add(c.contract_id)
    return keep, unmatched


# ---------------------------------------------------------------- 今日待办（按合同合并）
_ALERT_KIND_LABEL = {"OVERDUE_NEW": "新逾期", "LEVEL_UP": "层级升级",
                     "STATUTE": "时效预警", "INSTALLMENT_BREACH": "分期违约"}
_SOP_TIER_CN = {"一": 1, "二": 2, "三": 3, "四": 4}
ALERT_GROUP_LIMIT = 200          # 接口最多回 200 组（1 万条时不撑爆响应），前端再分页显示


def _sop_tier(suggested: str) -> int:
    """从「SOP#第二层(五) …」里取层级数字，越大越激进；取不到算 0（最小）。"""
    matched = re.search(r"SOP#第([一二三四])层", str(suggested or ""))
    return _SOP_TIER_CN.get(matched.group(1), 0) if matched else 0


def _alert_groups(led, alerts, today) -> list[dict]:
    """把告警按**合同**合并 —— 驾驶舱「今日待办」一份合同一行。

    为什么合并（2026-11-16 用户口径「简洁解决最主要的，其他都无所谓」）：
    132 条告警其实只涉及 32 个合同。同一份合同被拆成 3~12 行（督查 / 律师函 /
    工信部 / 每个节点逾期 / 时效各占一行），用户看不出「今天该先动哪一份」。
    合并后：一行 = 一份合同，按「红先 + 欠得多」排序。

    ⚠️ 只管**展示**。patrol 的扁平 alerts 结构不动 —— 告警落库、导出、首页都还在用它。
    ⚠️ 金额与天数按 `contract_ref` 算，不按编号（编号重复的两份合同各算各的，再合计到同一行）。
    """
    if not alerts:
        return []
    alerts_by_contract: dict[str, list] = {}
    for alert in alerts:
        cid = str(getattr(alert, "contract_id", "") or "")
        if cid:
            alerts_by_contract.setdefault(cid, []).append(alert)
    contracts_by_cid: dict[str, list] = {}
    for contract in led.contracts:
        contracts_by_cid.setdefault(str(contract.contract_id), []).append(contract)

    groups: list[dict] = []
    for cid, items in alerts_by_contract.items():
        contracts = contracts_by_cid.get(cid, [])
        unpaid_total = Decimal("0")
        longest_overdue_days = None
        _worst_st = ""
        for contract in contracts:
            # 2026-11-26：金额与天数改走合同级口径（`contract_overdue` = 状态机 + contract_money），
            # 与台账/首页同一来源。原来这里按节点累加、天数用 `node_overdue_days`（竣工日至今），
            # 同一份合同在待办里写「逾期 762 天」、在台账写「逾期 32 天」，同屏自相矛盾。
            _st, _rs, _d, _u, _b = contract_overdue(led, contract, today)
            unpaid_total += _u
            # 同一编号两池各一份时取最严重的那个状态（逾期 > 质保金延期 > 逾期预警）
            if _st == "逾期" or (_st == "质保金延期" and _worst_st != "逾期"):
                _worst_st = _st
            elif _st == "逾期预警" and not _worst_st:
                _worst_st = _st
            if _d is not None:
                longest_overdue_days = (_d if longest_overdue_days is None
                                        else max(longest_overdue_days, _d))
        worst = sorted(items, key=lambda a: (-int(getattr(a, "severity", 0)),
                                             -_sop_tier(getattr(a, "suggested_action", ""))))[0]
        groups.append({
            "severity": "红" if int(getattr(worst, "severity", 0)) >= 3 else "黄",
            "severity_rank": int(getattr(worst, "severity", 0)),
            "contract": disp_contract_no(cid),
            "name": next((str(c.name or "") for c in contracts if getattr(c, "name", "")), ""),
            "zone": next((str(getattr(c, "zone", "") or "") for c in contracts
                          if getattr(c, "zone", "")), ""),
            "copies": len(contracts),           # 同编号有几份合同（源表就有 2 组重复）
            "unpaid": f"{unpaid_total:.2f}",
            "overdue_days": longest_overdue_days,
            # 2026-11-26：天数的起算来源（前端写灰字用）。逾期/质保金延期 = 届满日；
            # 逾期预警 = 竣工验收日；空 = 没有天数。
            "overdue_status": _worst_st,
            "count": len(items),                # 这份合同共几条线索
            "next_kind": _ALERT_KIND_LABEL.get(getattr(worst, "kind", ""),
                                               getattr(worst, "kind", "")),
            "next_action": str(getattr(worst, "suggested_action", "") or ""),
            "next_message": str(getattr(worst, "message", "") or ""),
        })
    groups.sort(key=lambda g: (-g["severity_rank"], -Decimal(g["unpaid"])))
    return groups


def api_dashboard(q: dict | None = None) -> dict:
    """驾驶舱数据（只读投影）。

    可选 `?flt=<JSON>`：按**导入表**的列筛选 —— 台账合同按项目名称对上导入表的一行，
    只保留命中的合同后再算 KPI / 四张图 / 预警清单（同一口径，页面所有内容一起变）。

    每个筛选框的可选值/计数是**级联**的（见 _dash_cascade）：筛了一个框，其余框的范围跟着缩小。
    `model_calls`（模型调用次数）与筛选无关，恒为全量口径 —— 它是机器用量，不是项目数据。
    """
    # 2026-11-06 权限收口：润达池只对超管/经营部/领导开放（原来任何账号都能看全量驾驶舱）
    _deny = _ledger_denied()
    if _deny:
        return _deny
    scope = _norm_scope((q or {}).get("scope"))
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    # 2026-11-10 多企业：驾驶舱也要按可见集合过滤，否则 B 企业账号看到金泽的逾期数（实测 20）
    _vis_d = _visible_cids()
    if _vis_d is not None:
        led = _clip_ledger(led, _vis_d)
    today = date.today()
    # 2026-11-09：筛选表直接由 contract_brief 生成（一行一合同，按 _cid 对应）
    _all_briefs = [contract_brief(led, cfg, c, today) for c in led.contracts]
    cols, rows = _dash_rows_from_briefs(_all_briefs)
    meta = _dash_sort_meta(_dash_filter_meta(cols, rows))
    filters = _dash_filters((q or {}).get("flt"), meta)
    keep, unmatched = _dash_keep(led, rows, filters, meta)
    # 2026-11-14：筛选结果按**内部主键 id** 落地（keep 里现在是 id 字符串）。
    # 原来用编号：源表有 2 组同编号合同，筛"光明区"时若其中一条属于、另一条不属于，
    # 两条会被一起留下或一起剔除。节点/动作没有 id 字段，用 contract_ref（有）+
    # 编号兜底（CSV 模式 contract_ref=0 时退回编号，此时编号必然唯一）。
    _kept = [c for c in led.contracts if str(c.id) in keep]
    _kept_refs = {int(c.id) for c in _kept}
    _kept_cids = {c.contract_id for c in _kept}
    sub = L.Ledger(contracts=_kept,
                   receivables=[r for r in led.receivables
                                if (int(getattr(r, "contract_ref", 0) or 0) in _kept_refs)
                                or (not int(getattr(r, "contract_ref", 0) or 0)
                                    and r.contract_id in _kept_cids)],
                   # 2026-11-20：动作也按 contract_ref 归户（原来按编号，同编号两条合同会串）
                   actions=[a for a in led.actions
                            if (int(getattr(a, "contract_ref", 0) or 0) in _kept_refs)
                            or (not int(getattr(a, "contract_ref", 0) or 0)
                                and a.contract_id in _kept_cids)])
    from generate_dashboard import gen_dashboard_snapshot
    mirror = L.load_mirror_state()
    # 2026-11-05：把「逾期状态」算出来的合同集合传给驾驶舱，和台账同一口径。
    # 这里按筛选后的 sub 现算（台账页是筛选后看，驾驶舱也得跟着筛）。
    # 子集 brief 直接复用上面算好的（不重新算一遍）
    _briefs = [b for b in _all_briefs if str(b.get("id") or "") in keep]
    # 2026-11-13：与 api_overview 同一处修复 —— 全部改按**内部主键 id**。
    # 按编号做 key 时：同编号两条合同在 unpaid_map/status_map 里互相覆盖
    # （实测驾驶舱逾期未付 9,443,588.77 vs 首页 8,542,643.95，多算 900,944.82），
    # overdue_cids 按编号去重还会少算 1 个（19 vs 实际 20 行）。
    _od_refs = {str(x.get("id") or "") for x in _briefs if x.get("overdue_status") == "逾期"}
    # 2026-11-16：告警算一次，给驾驶舱快照和「今日待办」共用（不再各自跑一遍巡检）。
    _alerts_now = _live_alerts(sub, cfg, today)
    dash = gen_dashboard_snapshot(sub, _alerts_now, mirror, today,
                                  overdue_cids=_od_refs,
                                  unpaid_map={str(x.get("id") or ""): x["unpaid"] for x in _briefs},
                                  status_map={str(x.get("id") or ""): x["overdue_status"] for x in _briefs})
    # 2026-11-28：图上的 `days` 已改成「扣掉保修期 2 年后的逾期天数」，与台账的
    # `overdue_days_new` 同一口径（自然年，不写死 730 天）。这里补合同级状态与天数，
    # 前端 tooltip 直接显示，不再让读者拿「距竣工 N 天」去对台账。
    _brief_by_ref = {str(x.get("id") or ""): x for x in _briefs}
    for _bar in dash.statute_bars:
        _b = _brief_by_ref.get(str(_bar.get("ref") or ""))
        if _b:
            _bar["overdue_status"] = _b.get("overdue_status") or ""
            _bar["overdue_days"] = _b.get("overdue_days_new") or ""
    # 今日待办：按**合同**合并（132 条 → 32 个合同），前端一合同一行。
    _alert_groups_all = _alert_groups(sub, _alerts_now, today)
    # 2026-11-13 用户口径（实报「鼠标移到柱子上要显示三个项目名，点击看详情」）：
    # 漏斗每一档补两个字段 —— `projects` 前若干个项目名（悬停取前 3、点开弹层看全部）、
    # `project_total` 真实项目数。
    # ⚠️ 上限 50 条：这一档最多 149 个项目，全塞进接口在 1 万条时会爆；
    #    50 条 × 5 档是固定上限，数据量涨了响应也不会涨。
    _stage_projects: dict[str, set] = {}
    for _b in _briefs:
        _st = str(_b.get("overdue_status") or "").strip()
        _nm = str(_b.get("name") or "").strip()
        if _st and _nm:
            _stage_projects.setdefault(_st, set()).add(_nm)
    _funnel = []
    for _f in (dash.funnel or []):
        _names = sorted(_stage_projects.get(str(_f.get("stage") or "").strip(), set()))
        _funnel.append({**_f, "projects": _names[:50], "project_total": len(_names)})
    return {"scope": scope,
            "funnel": _funnel, "aging": dash.aging,
            "interest_total": dash.interest_total, "recovery": dash.recovery,
            "statute_bars": dash.statute_bars,
            "alerts": dash.alerts, "system": dict(dash.system), "mirror": dash.mirror,
            # 今日待办（2026-11-16 重做）：一合同一行 + 总组数（前端分页显示）
            "alert_groups": _alert_groups_all[:ALERT_GROUP_LIMIT],
            "alert_group_total": len(_alert_groups_all),
            "action_stats": dash.action_stats,
            "date": today.isoformat(),
            # —— 筛选板块（列名/类型/可选值全部由导入表现算；可选值随条件级联）——
            "filter": {"columns": _dash_cascade(meta, rows, filters), "active": filters,
                       "kept": len(keep), "total": len(led.contracts),
                       "unmatched": unmatched, "queue_rows": len(rows),
                       # 2026-11-13 用户口径：筛选后要能直接看到「筛出了哪几个项目」，
                       # 平时显示数量/前几个名字，点开看完整名单。按真实规模限量：
                       # 只回前 50 个名字（1 万条时也不会把响应撑爆），total 给真实去重数。
                       "projects": _dash_project_names(_briefs),
                       # 2026-11-09：筛选表不再是队列 CSV，就是台账合同本身
                       "source": "台账合同（实时，与首页同一份数据）"}}


def api_dashboard_export(q: dict | None = None, data: dict | None = None) -> dict:
    """驾驶舱「一键导出报表」：把**当前筛选后**的合同导成 xlsx（2026-10-30）。

    复用 api_dashboard 的同一套筛选（_dash_filters + _dash_keep），
    保证「页面看到多少条，导出就是多少条」—— 不另写一套过滤逻辑，
    否则迟早出现「页面 37 条、导出 52 条」这种对不上的事。
    """
    q = q or {}
    scope = _norm_scope(q.get("scope"))
    # 🚨 2026-11-10 隔离测试补漏：导出接口原来**没有任何权限过滤** ——
    # 片区经理直接把润达池 252 条（含全部片区、金额、业主）导成 xlsx 下载。
    # 与 /api/dashboard 同源的两道闸：池闸（润达池只给经营部/超管/领导）+ 行闸。
    if scope == "ledger":
        _deny = _ledger_denied()
        if _deny:
            return _deny
    cfg = config_loader.load_config(ROOT)
    led = _ledger_for_scope(scope)
    today = date.today()
    # 🚨 2026-11-10 关键修复：这里原来只过滤 briefs，后面的 `picked` 又用**未过滤的
    # led.contracts** 重算了一遍 —— 当可见集合与当前池无交集（B 企业的合同在 main 池、
    # 导出查的是 ledger 池）时，rows 为空触发 _dash_keep 的老路径，把全量 252 条又加回来。
    # 正确做法：先把 led 本身裁掉，后面所有步骤都用裁剪后的 led。
    _vis = _visible_cids()
    if _vis is not None:
        led = _clip_ledger(led, _vis)
    _all_briefs = [contract_brief(led, cfg, c, today) for c in led.contracts]
    cols, rows = _dash_rows_from_briefs(_all_briefs)
    meta = _dash_sort_meta(_dash_filter_meta(cols, rows))
    # ⚠️ GET 时 flt 是 JSON 字符串，POST 时是对象 —— 两种都要认，
    # 否则 POST 导出会「静默忽略筛选」，导全量（实测踩过：筛龙岗导出 5 行）。
    _flt = q.get("flt")
    if isinstance(_flt, (dict, list)):
        _flt = json.dumps(_flt, ensure_ascii=False)
    filters = _dash_filters(_flt, meta)
    keep, _unmatched = _dash_keep(led, rows, filters, meta)

    # 2026-11-16：`_dash_keep` 的 key 已从「合同编号」改成**内部主键**（同编号两条合同
    # 不再一起进/出）。这里原来还按编号比对 → keep 是 id、c.contract_id 是编号，永远不相等
    # → 导出一份 0 行的空表（实测 rows=0）。必须同步改成按 id。
    picked = [c for c in led.contracts if str(c.id) in keep]
    picked.sort(key=_row_sort_key)
    briefs = [contract_brief(led, cfg, c, today) for c in picked]

    columns = ["合同编号", "项目名称", "项目类型", "业主单位", "合同签订时间", "竣工验收时间",
               "合同金额", "已回款金额", "未收款金额", "回款率", "项目进度", "所属片区",
               # 2026-11-25 改名：「逾期金额」→「到期未付金额」。这一列算的是**节点级**
               # 到期未付合计（含「逾期预警/质保金延期」的合同），与首页 KPI「逾期未付」
               # 不是同一个数（实测 42,058,961.86 vs 10,455,429.46，差 3,160 万）。
               # 同名会让业务方对账时以为系统算错，改成明确的节点级说法，值与算法一律不动。
               "逾期节点数", "到期未付金额"]

    def _pct(v):
        # 回款率在 brief 里是 0~1 的小数或 None。
        # 2026-11-21 修：原来导出成 "100.0%" 文本，Excel 不能求和。
        # 现在返回 0~1 的数值，交给 xlsx_writer 标「百分比」格式，单元格底子是数、能求和。
        try:
            f = float(v)
        except (TypeError, ValueError):
            return ""
        return f

    def _amt_out(b):
        """金额列：源表该格是文字（如「中标下浮率：25%」）时，导出「原文（0.00）」。"""
        amount = b.get("amount")
        text = str(b.get("amount_type") or "").strip()
        try:
            zero = not amount or Decimal(str(amount)) == 0
        except Exception:
            zero = False
        if zero and text and not re.fullmatch(r"-?[\d.,]+", text):
            return f"{text}（0.00）"
        return amount or ""

    def _d(v):
        if not v:
            return ""
        return str(v)

    out = []
    for b in briefs:
        out.append([
            # 2026-11-16 修：原来写死给编号加一个历史前缀（CSV 时代的显示口径）。
            # 现在编号是源表原样（CY-JL-2019-001），再加前缀会导出成 `XXCY-JL-2019-001`，
            # 用户拿去和别人对账根本对不上。导出用原编号，不再加任何前缀。
            # 2026-11-27：自动编号（内部键 CY-0001）导出成**显示编号 001**，
            # 与界面一致 —— 否则导出的表里一堆 CY-0001，用户以为系统另造了一套号。
            # 未编号（键就是项目名）留空，别把项目名当编号导出去。
            ("" if str(b.get("contract_id") or "") == _safe_name(b.get("name"))
             else disp_contract_no(b.get("contract_id"))),
            b.get("name") or "",
            b.get("proj_type") or "",
            b.get("counterparty") or "",
            _d(b.get("sign_date")),
            _d(b.get("acceptance_date")),
            _amt_out(b),
            b.get("paid_amount") or "",
            b.get("unpaid") if b.get("unpaid") not in (None, "") else "",
            _pct(b.get("collect_rate")),
            b.get("progress") or "",
            b.get("zone") or "",
            b.get("overdue_count") or 0,
            b.get("past_due_amount") if b.get("past_due_amount") not in (None, "") else "",
        ])

    title = {"all": "两池合算", "ledger": _pool_label("ledger"),
             "main": _pool_label("main")}.get(scope, "合算")
    sheet = f"合同明细-{title}"

    # 看板图（2026-10-30）：前端把 ECharts 画布导成 PNG，base64 传过来，这里解出来嵌进 Excel。
    # 尺寸按前端给的像素；**每张图上方写一行标题、行距按图片实际高度算**（2026-11-24 修）——
    # 原来固定隔 22 行，而 525 px 高的图要占 27 行，下一张图的白底会把上一张的 x 轴标签压掉。
    # 具体排版在 xlsx_writer._image_parts（唯一一处算行距，别在这里再算一份）。
    images = []
    for i, it in enumerate(((data or {}).get("images") or []), start=1):
        b64 = str(it.get("b64") or "")
        if not b64:
            continue
        try:
            raw = base64.b64decode(b64.split(",")[-1])
        except Exception:
            continue
        if not raw:
            continue
        images.append({"data": raw, "w": int(it.get("w") or 900), "h": int(it.get("h") or 420),
                       "name": str(it.get("name") or f"图{i}"),
                       # 口径说明（如「黄 ≤180 / 橙 ≤365 / 红 >365 天」）：页面上是卡片副标题，
                       # 导出后没人看得见，所以一并写进「看板」页的标题下面那一行。
                       "sub": str(it.get("sub") or "")})

    # 2026-11-16：没有数据时**不要**静默生成一份只有表头的空表 ——
    # 用户会以为功能坏了（实报「现在导出的啥都没有了」）。
    # 最典型的情况：当前在「晨越池」页签导出，而那个池还没有合同。
    if not out:
        return {"ok": False,
                "error": ("当前范围内没有可导出的合同。"
                          f"如果正在看「{_pool_label('main')}」，请切到「{_pool_label('ledger')} / 两池合算」，"
                          "或先清空筛选条件再导出。")}

    from xlsx_writer import build_xlsx
    # 「回款率」是 columns 第 10 列（下标 9），数值按百分比格式导出，Excel 能求和。
    data_bytes = build_xlsx(sheet, columns, out, images=images or None, image_sheet_name="看板",
                            pct_cols={9})
    stamp = today.strftime("%Y%m%d")
    return {"__file": data_bytes,
            "filename": f"合同明细_{title}_{stamp}.xlsx",
            "ctype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "rows": len(out)}


def api_providers() -> dict:
    cfg = config_loader.load_config(ROOT)
    from probe_providers import probe_all
    health = probe_all(cfg)
    ds = ds_ping()
    # v1.1：WorkBuddy 自定义连接器状态并入健康面板（未启用时显示 DISABLED，不算故障）
    wb = wb_probe_status()
    return {"health": health, "deepseek": ds, "workbuddy": wb}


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


def api_leak_audit() -> dict:
    """GET /api/leak_audit —— 统一出口检测的拦截记录（只有超管能看）。

    这是「只查一个口」的观测面：所有响应都过 `_leak_check`，
    命中就写这里 + `备份/leak_guard.log`。正常情况下 hits 应该永远是空的。
    """
    me = auth.get_request_user() or {}
    if me.get("role") != U.ROLE_SUPER:
        return {"ok": False, "error": "只有超级管理员可以查看"}
    import leak_guard as LG
    return {"ok": True, **LG.recent()}


def api_audit() -> dict:
    """模型调用审计统计（运维用）。

    「历史累计」= **全文件**逐行累加（早期只取最后 200 行，长日志下合计会被截断，口径偏小）；
    另按每条记录的 ts 日期前缀单独累加「今日」，供设置页显示当天调用次数与 token 用量。
    ⚠️ 2026-10-16：脱敏 / 分级 / S3 拦截相关的统计项已整体删除；老记录里那些字段不再参与统计。
    """
    p = ROOT / "备份" / "router_audit.jsonl"
    stats = {"calls": 0, "failed": 0, "tokens_in": 0, "tokens_out": 0,
             "today": {"calls": 0, "failed": 0, "tokens_in": 0, "tokens_out": 0}}
    today_iso = date.today().isoformat()
    rows = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            stats["calls"] += 1
            stats["tokens_in"] += r.get("tokens_in", 0)
            stats["tokens_out"] += r.get("tokens_out", 0)
            # 2026-11-25：老记录没有 ok 字段 → 一律当成功（当时根本不写失败记录）
            bad = r.get("ok") is False
            if bad:
                stats["failed"] += 1
            # ts 形如 "2026-10-13T14:40:44"（本机本地时间、无时区）→ 按日期前缀归入「今日」
            if str(r.get("ts", "")).startswith(today_iso):
                stats["today"]["calls"] += 1
                stats["today"]["tokens_in"] += r.get("tokens_in", 0)
                stats["today"]["tokens_out"] += r.get("tokens_out", 0)
                if bad:
                    stats["today"]["failed"] += 1
            rows.append(r)
    return {"stats": stats, "rows": rows[-20:]}


# ================================================================ 一键导入本地数据（v1.1.1 多格式）
# 中文表头 → 台账标准列 的别名映射（Excel / ERP 导出列名兼容）
_HEADER_ALIASES = {
    "seq": ["seq", "序号"],
    "contract_id": ["contract_id", "合同编号", "合同号", "合同编码", "项目编号",
                    "档案编号", "档案号", "档案编码"],
    "name": ["name", "项目名称", "合同名称", "项目/合同名称", "项目", "工程名称"],
    "counterparty": ["counterparty", "甲方全称", "对方名称", "业主", "甲方", "客户名称",
                     "欠款单位", "付款方", "业主单位", "建设单位", "甲方单位",
                     # 2026-11-20：工程类表常用这些词指甲方，原来不在别名里 →
                     # 预演时整列标黄，用户每次都要手点一次才认得出。
                     "发包人", "发包单位", "发包方", "招标人", "委托方", "委托单位"],
    "cp_type": ["cp_type", "业主类型", "对方类型", "甲方类型"],
    "amount": ["amount", "合同金额", "金额", "应付金额", "应收金额", "节点金额",
               "未付金额", "结算金额", "欠款金额", "合同总额", "合同总金额",
               "合同额", "合同价款", "合同价",
               "实际合同额"],
               # 🚨 2026-10-24：「投资额 / 总投资 / 总投资额」**已移除**。
               # 病因：源表同时有「总投资（万元）」和「合同额（元）」时，匹配按列序取第一个命中的，
               #   总投资在前 → 合同金额被填成项目总投资，而且单位是万元当元用（差 1 万倍）。
               #   实测：全过程 16 条、咨询 4 条、项目管理 13 条的合同金额全错。
               # 总投资不是合同额，宁可不映射（留空 + 作为动态列保留），也不能错填。   # ⚠️ 2026-10-17：「全部合同金额」「晨越合同金额」已移出本列，
                                #    它们各有专属列 amount_all / amount_cy（见下方 + _RAW_HEADER_ALIASES）
                                # 2026-10-20 补充「合同额/合同价款/合同价/投资额/总投资」等常见写法，
                                #    避免金额列名不在白名单导致整列金额被静默丢弃。
    "sign_date": ["sign_date", "签订日期", "签约日期", "合同签订日期",
                  "合同签订时间", "签订时间", "签约时间"],
    "delivery_date": ["delivery_date", "交付日期", "交付日"],
    "acceptance_date": ["acceptance_date", "验收合格日", "验收日期", "验收合格日期",
                        # 2026-12-02：用户口语与源表实际写法是「竣工验收日」（不带"期"），
                        # 表里原来只有「竣工验收日期/竣工验收时间/竣工验收报告时间」，
                        # 差一个字就整列映射不上 → 验收日全空、逾期永远算不出来。
                        # 与 2026-10-26「竣工报告时间」是同一个坑的另一个写法。
                        "竣工验收日",
                        "竣工验收报告时间", "竣工验收日期", "竣工验收时间", "验收报告时间",
                        # 2026-10-26：源表实际写的是「竣工报告时间」（原文有换行），原来没这个词 →
                        # 被当动态列存进 x13，导致竣工验收日全空、逾期永远算不出来（实测 299 条全"未逾期"）
                        "竣工报告时间", "竣工报告日期", "竣工日期", "竣工时间",
                        "验收合格时间", "实际竣工日期"],
    "pay_term_days": ["pay_term_days", "约定付款期限", "付款期限", "账期", "付款天数"],
    "interest_clause": ["interest_clause", "逾期利率条款", "逾期利率", "利息条款"],
    "dispute_clause": ["dispute_clause", "争议解决", "争议解决方式"],
    "status": ["status", "状态", "合同状态"],
    "node_id": ["node_id", "节点编号", "节点", "节点号"],
    "desc": ["desc", "节点描述", "描述", "摘要", "说明", "款项说明", "款项内容"],
    "due_date": ["due_date", "应付日", "到期日", "应付款日", "应付日期"],
    "invoice_no": ["invoice_no", "发票号", "发票号码"],
    "paid_amount": ["paid_amount", "已付金额", "已回款", "已回款金额", "已收款",
                    "回款金额", "回款额", "累计回款", "已回款额", "实收回款"],
    # 2026-11-20：补「规范状态」—— 源表（晨越那张）用这个词表示进度，原来不在别名里，
    # 结果整列落进 extra（x20），progress 列 250 条全空，靠 contract_brief 里一条兜底读它，
    # 属"擦边"：功能能用，但字段是空的，导出/筛选/别的模块都得各自兜一次。
    "progress": ["progress", "项目现实进度", "项目进度", "现实进度", "工程进度",
                 "规范状态", "进度状态"],
    # --- 2026-10-17 用户口径：导入表全量表头扩为台账真实列（全栏可填可写回）---------
    # 这些列的**原始表头带括号附注，归一化后会互相撞名**（如两列「未收款金额（依据…）」
    # 都会 `_hkey` 成「未收款金额」），所以它们主要在 `_RAW_HEADER_ALIASES` 用**表头原文**
    # 精确命中；这里保留的别名只放「归一化后不与其他列冲突」的写法，供异写表头兜底。
    "proj_type": ["proj_type", "项目类型"],
    "amount_all": ["amount_all", "全部合同金额"],
    "amount_cy": ["amount_cy", "晨越合同金额"],
    "invoice_unpaid": ["invoice_unpaid", "已开票未回款", "开票未回款"],
    "unpaid_by_contract": ["unpaid_by_contract"],     # ⚠️ 原文带括号 → 见 _RAW_HEADER_ALIASES
    "unpaid_by_invest": ["unpaid_by_invest"],         # ⚠️ 同上
    "collect_rate": ["collect_rate", "回款率"],
    "collect_rate_actual": ["collect_rate_actual", "实际回款率"],   # ⚠️ 「回款率（实际）」归一化撞名 → 见原文表
    "invoice_count": ["invoice_count", "开票笔数", "总开票次数", "开票次数", "累计开票次数"],
    # --- 2026-11-20：源表有列、系统原本只在 extra 里的 5 列 -----------------------
    # ⚠️ 「合同额」这个别名**绝不能**放进 amount_orig —— `_hkey` 会剥掉尾部括号，
    #    「合同额（元）」归一化后就是「合同额」，加进来会把实际合同额那列抢走（基数就错了）。
    #    这一列只能靠下面的 `_RAW_HEADER_ALIASES` 原文精确命中。
    "amount_orig": ["amount_orig", "原合同额"],
    "last_invoice_date": ["last_invoice_date", "最后一次开票时间", "最后开票时间", "末次开票时间"],
    "province": ["province", "省", "省份"],
    "city": ["city", "市", "城市"],
    "district": ["district", "区", "区县"],
    "zone": ["zone", "所属片区", "片区"],
}

# ---------------------------------------------------------------- 表头原文精确匹配层
# 2026-10-17：源表里有好几列的表头**只有括号附注不同**，而 `_hkey` 会剥掉尾部括号，
# 归一化后 LUT 里只会留下一个 —— 另一列必然匹配失败或被抢走。这一层在 `_hkey` **之前**
# 用「去掉星号冒号后的表头原文」精确命中，专治这类撞名（也让新列在源表标准写法下必定命中）。
# ⚠️ 匹配优先级：原文精确 > `_hkey` 精确 > `_hkey` 前缀。
_RAW_HEADER_ALIASES = {
    "序号": "seq",
    "项目名称": "name",
    # 2026-11-09（真实表格）：别名层命中不了的写法，用原文精确锁死
    "档案编号": "contract_id",
    "回款金额": "paid_amount",
    "总开票次数": "invoice_count",
    "实际回款率": "collect_rate_actual",
    "项目类型": "proj_type",
    "业主单位（甲方单位）": "counterparty",
    "合同签订时间": "sign_date",
    "竣工验收报告时间": "acceptance_date",
    "全部合同金额": "amount_all",
    "晨越合同金额": "amount_cy",
    "实际合同额（依据实际投资额）": "amount",
    "已回款金额": "paid_amount",
    "已开票未回款": "invoice_unpaid",
    "未收款金额（依据合同额）": "unpaid_by_contract",
    "未收款金额（依据实际投资额）": "unpaid_by_invest",
    "回款率": "collect_rate",
    "回款率（实际）": "collect_rate_actual",
    "开票笔数": "invoice_count",
    "项目现实进度": "progress",
    "所属片区": "zone",
    # 2026-11-20：这 5 列必须用「表头原文」锁死，不能只靠归一化别名。
    # 「合同额（元）」剥掉括号就是「合同额」，而 amount 的别名里有「合同额」——
    # 不锁原文的话它会被当成实际合同额，基数整体错 54 万（id=255 实测）。
    "合同额（元）": "amount_orig",
    "最后一次开票时间": "last_invoice_date",
    "省": "province",
    "市": "city",
    "区": "district",
}

# 金额类新列（按数值归一化，补 2 位小数）；比率类存小数、原样保留字符串。
_AMOUNT_NEW_COLS = ("amount_all", "amount_cy", "paid_amount", "amount_orig", "invoice_unpaid",
                    "unpaid_by_contract", "unpaid_by_invest")
# 整数类新列（开票笔数等）
_INT_NEW_COLS = ("invoice_count",)
_DATE_FIELDS = ("sign_date", "delivery_date", "acceptance_date", "last_invoice_date",
                "due_date", "request_date")
# 日期列的中文名（导入校验提示用）
_DATE_FIELD_CN = {"sign_date": "签订日期", "delivery_date": "交付日期",
                  "acceptance_date": "验收合格日", "last_invoice_date": "最后一次开票时间",
                  "due_date": "应付日", "request_date": "请款日期"}
_MAX_ERRORS = 20
# 业务表里的「空值写法」：统一当空串处理，避免把「无」当日期/金额存进台账
# ⚠️ 2026-10-16 用户口径：「?」「？」在源表里是**真实取值**（「项目现实进度」列里表示
#    进度未知/待定），不是占位空值 → 已从本集合移除。否则导入会被吞成空串，导致
#    「项目进度」列筛选不出问号（催收队列快照保留原文，故驾驶舱能筛、主档不能）。
#    已核：`?`/`？` 在主表与各片区表里**只出现在「项目现实进度」一列**，移除影响可控。
_NULL_TOKENS = {"无", "none", "null", "n/a", "na", "空", "暂无", "未填", "待补", "-", "--",
                "—", "——", "/", "\\",
                # 2026-11-20：源表「最后一次开票时间」118 行写「无开票」—— 这是"没有开票"，
                # 是正常业务写法，不是脏值。不归空的话每一行都报一条"无法识别为日期"，
                # 用户看到的导入结果就是一片红。
                "无开票", "未开票", "暂未开票", "无需开票", "未开具"}

# 金额列遇到占位符**原样保留**（用户 2026-11-03：「表格啥样导入啥样」）。
# 下游所有金额读取都走 Decimal(_num_norm(x) or "0") 或 _dec_or_zero，非数字一律当 0，不会崩。
_AMOUNT_KEEP_RAW = {"amount", "amount_all", "amount_cy", "paid_amount", "invoice_unpaid",
                    "unpaid_by_contract", "unpaid_by_invest", "overdue_amount", "interest_amount"}

# ⚠️ 2026-10-20 用户口径：占位符归一化**只对结构化列生效**（日期 / 金额 / 整型）。
# 自由文本列（所属片区 zone / 项目现实进度 progress / 名称 / 业主 / 备注 / 动态列…）
# **原样保留**，不做任何吞并 —— 否则会把源表里的**真实取值**当占位符清掉。
# 实证：源表「所属片区」列有 **73 行**真实写的是「/」，此前被 `_nullblank` 通吃成空串，
# 导致片区列凭空变空、`/` 识别不到（用户 2026-10-20 指出）。
_STRUCT_COLS = set(_DATE_FIELDS) | set(_AMOUNT_NEW_COLS) | set(_INT_NEW_COLS) | {"amount"}


# ---------------------------------------------------------------- 单位与数值口径（唯一真源）
# 2026-10-26：所有「值 → 数值」的口径只在这里定义，别处一律调用 `_num_norm` / `_rate_norm`。
#
# ⚠️ `_UNIT_SCALES` **顺序敏感**：长单位必须排在短单位之前（「亿元」→「万元」→「千元」→「元」），
#    否则「万元」会先被「元」命中，换算倍数变 1，金额差 1 万倍而无人察觉。
_UNIT_SCALES: tuple[tuple[str, Decimal], ...] = (
    ("亿元", Decimal("100000000")),
    ("亿",   Decimal("100000000")),
    ("万元", Decimal("10000")),
    ("万",   Decimal("10000")),
    ("千元", Decimal("1000")),
    ("元",   Decimal("1")),
)
_UNIT_BY_NAME = {name: mult for name, mult in _UNIT_SCALES}
# 表头里的单位附注：「合同额（万元）」「合同额\n(万 元)」「合同额（万）」都能认出来。
# ⚠️ 正则交替按书写顺序匹配，长单位必须写在短单位之前（「万元」在「万」前）。
_UNIT_HEADER_RE = re.compile(r"[（(]\s*(亿元|万元|千元|亿|万|元)\s*[)）]")

# 金额绝对值上限：超过即视为脏值（源表复制串行、误填电话号码等），留空而不是写进台账。
_AMOUNT_MAX_ABS = Decimal("1" + "0" * 18)

# 比率列：源表可能是 0.85 / 85% / 85 三种写法，落库**统一存小数**（0.85），
# 与展示层 `v * 100` 的假设一致（原来原样存字符串，85 会显示成 8500%）。
_RATE_COLS = ("collect_rate", "collect_rate_actual")

# 判「填充行」时忽略的列：**序号只是行号**，源表常把序号预填到几百行。
# 2026-10-26 实测：13 条「只有序号、其余全空」的行被当成真实项目导入（当时生成了 223~227 号）。
_FILLER_IGNORE_COLS = ("seq",)

# 一行能认出 ≥N 个标准列名 → 判为**重复表头行**（多页拼接/分段导出常见）。
# 真实数据行不可能同时有这么多单元格恰好等于列名，所以这个阈值不会误伤。
_REPEAT_HEADER_MIN = 3


def _strip_num_symbols(val: str) -> str:
    """去掉数值里的单位词、千分位、货币符号与空白（**不做任何换算**）。

    金额与比率共用的唯一「去符号」实现；换算逻辑在 `_num_norm`，比率在 `_rate_norm`。
    """
    s = str(val or "").strip()
    for name, _mult in _UNIT_SCALES:
        s = s.replace(name, "")
    for ch in (",", "，", "￥", "¥", " ", "\u00a0"):
        s = s.replace(ch, "")
    return s.strip()


def _header_unit(cell: str) -> str:
    """表头声明的金额单位（「合同额（万元）」→「万元」）；没写 → 空串（＝按元）。"""
    s = str(cell or "").replace("\n", "").replace("\r", "").replace(" ", "")
    m = _UNIT_HEADER_RE.search(s)
    return m.group(1) if m else ""


def _nullblank(val: str, col: str = "") -> str:
    """把「无 / - / 暂无」这类占位写法归一为空串。

    ⚠️ 只对**结构化列**（`_STRUCT_COLS`：日期 / 金额 / 整型）归一；
    其余列（含 `zone`、`progress`、`name`、动态列等自由文本列）**原样保留**。
    理由见 `_STRUCT_COLS` 上方注释（源表片区列 73 行写「/」被吞的真实事故）。
    默认 `col=""` → 按自由文本处理（原样保留），避免动态列等未知列被误吞。
    """
    s = str(val or "").strip()
    if col in _STRUCT_COLS:
        # 金额列存不了 "/" —— MySQL 里是 DECIMAL 列（实测报 1366 Incorrect decimal value）。
        # 所以导入时仍归一成空，前端再把空显示成「/」或「—」，见 fmtYOpt。
        return "" if s.lower() in _NULL_TOKENS else s
    return s



# 前缀命中必须排除的「不是同一个东西」的写法（2026-11-20 实测发现的真错）：
# 「发包人联系人」「建设单位联系人及电话」都以「发包人/建设单位」开头，前缀匹配会把
# 联系人姓名/电话当成**甲方名称**写进 counterparty，台账上甲方就变成「张三 13800000000」。
# 这类列一律只认精确匹配，宁可留在「没认出来」里让用户自己指认（数据仍作为普通列保留）。
_HDR_NO_PREFIX: tuple[str, ...] = (
    "联系人", "联系电话", "电话", "手机", "邮箱", "地址", "代表", "负责人", "项目经理",
    "经办人", "身份证", "账号", "帐号", "账户", "开户", "税号", "邮编", "传真", "备注", "说明",
)


def _hkey(s: str) -> str:
    """表头归一化：去空白/换行、去尾部标点与括号附注（如「合同金额（元）」「甲方全称（业主）」），
    统一小写，用于别名匹配。"""
    s = str(s or "").strip().replace("\n", "").replace("\r", "").replace(" ", "")
    s = re.sub(r"[*：:]+$", "", s)
    for _ in range(3):                         # 反复剥离尾部括号附注（可能有多层）
        t = re.sub(r"[（(][^（()）]*[)）]$", "", s)
        if t == s:
            break
        s = t.strip()
    s = re.sub(r"[*：:]+$", "", s)
    return s.lower()


# 同一标准列在表里出现多个候选时（项目汇总表常见「全部合同金额 / 晨越合同金额 / 实际合同额」三列），
# 按此优先级取列；未列出的标准列一律「首个出现者胜出」。
# 金额取「实际合同额（依据实际投资额）」：用户表里的「未收款金额」与「回款率」都以此口径计算。
_COL_PREFERENCE: dict[str, list[str]] = {
    "amount": ["实际合同额", "结算金额", "合同金额", "应收金额",
               "合同总金额", "合同总额", "金额", "欠款金额", "未付金额", "节点金额", "应付金额"],
}


def _hkey_raw(s: str) -> str:
    """表头**原文**归一化：只去空白/换行/星号冒号、统一括号与大小写，**保留括号附注**。

    与 `_hkey`（会剥掉尾部括号）的区别是本函数用于「原文精确匹配层」——
    源表里「未收款金额（依据合同额）」「未收款金额（依据实际投资额）」只有括号里不同，
    用 `_hkey` 会撞成一个键；保留括号才能把这两列区分开。
    """
    s = str(s or "").strip().replace("\n", "").replace("\r", "").replace(" ", "")
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[*：:]+$", "", s)
    return s.strip().lower()


# ---------------------------------------------------------------- 导入预演 / 字段映射确认（2026-11-20）
# 用户口径（原话）：「导入前先预演，弹对照表，你的列名｜自动识别成什么｜下拉可改；
# 体检条显示必备字段对错；确认后才写库；记住映射，下次自动套用」，
# 以及「没事就标黄吧——不管识别程度如何都必须人工逐行确认」。
#
# 三个约束必须守住：
#   ① 预演**一行都不写**（不建合同、不注册动态列、不动表头快照）——用户看到的是"还没导"；
#   ② 必备字段缺失只**提示不拦截**：导入语义仍是纯追加、异常照常进入（2026-10-20 口径），
#      缺的列按空/0 落库；把后果摆在确认页上，由用户决定，不替用户做主；
#   ③ 映射记忆按 **企业 + 池** 存（同一企业两个池表头本来就不一样），键是**表头原文**的
#      归一值（`_hkey_raw`，保留括号），因为「未收款金额（依据合同额）」和
#      「未收款金额（依据实际投资额）」归一后同名，撞成一条就永久错位。
_IMPORT_FIELDS: dict[str, list[tuple[str, str]]] = {
    "contracts": [
        ("contract_id", "合同编号"),
        ("contract_no", "合同档案编号"),
        ("name", "项目名称"),
        ("counterparty", "甲方全称"),
        ("cp_type", "业主类型"),
        ("amount", "合同金额"),
        ("sign_date", "签订日期"),
        ("delivery_date", "交付日期"),
        ("acceptance_date", "验收合格日"),
        ("pay_term_days", "约定付款期限"),
        ("interest_clause", "逾期利率条款"),
        ("dispute_clause", "争议解决方式"),
        ("arbitrator", "仲裁机构"),
        ("status", "合同状态"),
        ("amount_type", "金额性质"),
        ("progress", "项目进度"),
        ("seq", "序号"),
        ("proj_type", "项目类型"),
        ("amount_all", "全部合同金额"),
        ("amount_cy", "晨越合同金额"),
        # 2026-11-20：源表「合同额（元）」→ 原合同额。**不是计算基数**（基数是上面的「合同金额」
        # = 实际合同额）。实测 id=255 两者差 54 万，选错就把未收/回款率整体换口径。
        ("amount_orig", "原合同额（元）"),
        ("paid_amount", "已回款金额"),
        ("invoice_unpaid", "已开票未回款"),
        ("unpaid_by_contract", "未收款金额（依据合同额）"),
        ("unpaid_by_invest", "未收款金额（依据实际投资额）"),
        ("collect_rate", "回款率"),
        ("collect_rate_actual", "回款率（实际）"),
        ("invoice_count", "开票笔数"),
        ("last_invoice_date", "最后一次开票时间"),
        ("province", "省"),
        ("city", "市"),
        ("district", "区"),
        ("zone", "所属片区"),
    ],
    "receivables": [
        ("node_id", "节点编号"),
        ("contract_id", "合同编号"),
        ("desc", "节点描述"),
        ("amount", "金额"),
        ("due_date", "应付日期"),
        ("invoice_no", "发票号"),
        ("request_date", "请款日期"),
        ("status", "节点状态"),
        ("paid_amount", "已付金额"),
    ],
}
# 体检条分两级（只提示，不拦截 —— 导入铁律是「表格啥样导入啥样」）：
#   必备：缺了这张表导进去没有意义（合同没名字/没金额，节点挂不上合同、不知道是什么节点）
#   建议：缺了功能受限（编号会按序号自动生成、验收日缺了算不出逾期天数）
_IMPORT_REQUIRED: dict[str, tuple[str, ...]] = {
    "contracts": ("name", "amount"),
    "receivables": ("contract_id", "desc"),
}
_IMPORT_ADVISED: dict[str, tuple[str, ...]] = {
    "contracts": ("contract_id", "acceptance_date"),
    "receivables": ("amount", "due_date"),
}
# 2026-11-20 用户口径（原话：「你的前端分区后端却没分区」「前端拆分意义是什么」）：
# 原来这里有一份 `_IMPORT_CORE`（9 个「参与计算」字段），唯一用途是给前端一个 `core` 布尔，
# 让它在下拉里分两组、把其余 27 行列成「仅查看」。后端没有任何计算、校验、写库逻辑用它 ——
# 等于分类的定义权完全在前端，前端一改，同一份数据就显示成另一个分类。
# **已整份删除**：字段只有一份平的清单（`_IMPORT_FIELDS`），前端也只平铺展示。
# 真正有业务含义的只有下面 `_IMPORT_REQUIRED` / `_IMPORT_ADVISED` —— 那是体检提示
# （缺这列会怎样），不是分类。
_IMPORT_CN: dict[str, str] = {}
for _ks in _IMPORT_FIELDS.values():          # 合同表在前 → `amount` 取「合同金额」（同名键保留首个）
    for _k, _cn in _ks:
        _IMPORT_CN.setdefault(_k, _cn)


def _import_cn(kind: str, key: str) -> str:
    """按表类型取字段中文名：节点表的 `amount` 是「金额」，合同表才是「合同金额」。
    混用一张全局表会把节点表的体检条写成「缺合同金额」，用户看着莫名其妙。"""
    for k, cn in _IMPORT_FIELDS.get(kind, []):
        if k == key:
            return cn
    return _IMPORT_CN.get(key, key)

_IMPORT_STD_ALL: frozenset[str] = frozenset(_IMPORT_CN)

# ---------------------------------------------------------------- 字段说明（2026-11-23）
# 用户在确认页问的只有一件事：「选了这个字段它会干什么；不选又会怎样」。
# 以前下拉里只有中文名，「序号」「合同档案编号」这种看不出差别的字段全靠猜，
# 选错就直接改变计算口径（例如把「原合同额」当「合同金额」，未收和回款率整体错 54 万）。
# 每条都按「作用 → 不选后果」写，界面显示在每行下拉下方。
# 唯一真源：随 `/api/import_preview` 下发，前端不硬编码文案。
_IMPORT_FIELD_HINTS: dict[str, dict[str, str]] = {
    "contracts": {
        "contract_id": "这条合同的唯一身份，节点、收款、附件都靠它挂靠。不选：合同之间分不开，节点挂不上去。",
        "contract_no": "源表里原来的编号，只用于界面显示。不选：列表上显示系统内部编号（带 -2 后缀那种）。",
        "name": "台账显示名，也是「按项目名称匹配合并」的依据。不选：这条合同在台账上没有名字。",
        "counterparty": "甲方单位的正式名称，催收函抬头用它。不选：甲方为空，文书抬头缺失。",
        "cp_type": "业主类型（国企/事业单位/大企业/中小），用于分类统计。不选：类型留空。",
        "amount": "★ 计算基数：未收款、回款率、逾期金额全部按它算。不选：金额记 0，所有金额指标失真。",
        "sign_date": "合同签订日，用于算账龄。不选：签订日期为空。",
        "delivery_date": "交付日期，部分合同据此推算应付日。不选：交付日期为空。",
        "acceptance_date": "竣工验收日。竣工即应付，逾期天数从这天起算。不选：算不出逾期天数，显示「天数不详」。",
        "pay_term_days": "验收后多少天内付款，用来推应付日。不选：应付日只认验收日当天。",
        "interest_clause": "逾期利息条款原文，算逾期利息用。不选：利息按 0 计。",
        "dispute_clause": "争议解决方式（诉讼/仲裁），决定文书措辞。不选：默认按诉讼。",
        "arbitrator": "约定的仲裁机构，文书里要写。不选：文书该处留空。",
        "status": "合同是否还在履行（在履行/已终止）。不选：默认在履行。",
        "amount_type": "金额是「固定」还是「暂定」，影响催款措辞。不选：默认固定。",
        "progress": "★ 项目进度（在建/已竣工/待验收…）。系统靠它判断该不该付、是否逾期。不选：这条被判成「待审核」，不计入逾期。",
        "seq": "源表行号，只用于列表排序。不选：列表按导入顺序排，不影响任何计算。",
        "proj_type": "项目类型，用于筛选和统计。不选：类型留空。",
        "amount_all": "源表「全部合同金额」，只展示和排序，不参与计算。不选：该栏为空。",
        "amount_cy": "源表「晨越合同金额」，只展示和排序，不参与计算。不选：该栏为空。",
        "amount_orig": "源表「合同额（元）」。只展示和排序，★不是计算基数。不选：该栏为空，不影响任何计算。",
        "paid_amount": "已回款金额，用来算未收和回款率。不选：已收按 0 算，未收金额会虚高。",
        "invoice_unpaid": "已开票但还没收到的钱，只展示。不选：该栏为空。",
        "unpaid_by_contract": "源表自带的未收款（按合同额），只展示；系统自己还会另算一份。不选：不影响系统计算。",
        "unpaid_by_invest": "源表自带的未收款（按实际投资额），只展示；系统自己另算。不选：不影响系统计算。",
        "collect_rate": "源表自带的回款率，只展示；系统按实际数据另算。不选：该栏为空。",
        "collect_rate_actual": "源表自带的「回款率（实际）」，只展示；系统另算。不选：该栏为空。",
        "invoice_count": "开票笔数，只展示。不选：该栏为空。",
        "last_invoice_date": "最后一次开票时间，用来看开票节奏。不选：该栏为空。",
        "province": "省，地址展示和地区筛选用。不选：该栏为空。",
        "city": "市，地址展示和地区筛选用。不选：该栏为空。",
        "district": "区，地址展示和地区筛选用。不选：该栏为空。",
        "zone": "★ 数据归属与隔离：项目负责人、项目经理只能看到自己片区的合同。选它，这条合同就归到源表这一列写的片区；不选，整条按无片区处理，只有企业管理员和超管能看到。",
    },
    "receivables": {
        "node_id": "节点的唯一编号，收款记录挂在它上面。不选：节点之间分不开，收款记不进去。",
        "contract_id": "这个节点属于哪条合同。不选：节点找不到合同，等于孤儿数据。",
        "desc": "节点名称（如「主体封顶」「竣工验收」）。不选：节点没有名字，看不出来是什么款。",
        "amount": "该节点的应付金额，逾期金额按它累计。不选：金额记 0，逾期统计偏小。",
        "due_date": "该节点的应付日期，逾期天数从这天算。不选：系统按合同进度反推应付日。",
        "invoice_no": "发票号，只展示和对账用。不选：该栏为空。",
        "request_date": "请款日期，只展示。不选：该栏为空。",
        "status": "节点状态（未到期/部分/逾期/已收清），系统平时会自己重算。不选：按金额和日期自动判定。",
        "paid_amount": "该节点已收到的钱，会转成期初收款明细。不选：节点已收按 0 算。",
    },
}

# 「不选」= 下拉里的「正常导入（原样保留，可查看与筛选）」
_IMPORT_FIELD_RAW_HINT = (
    "作为普通列保存：原样显示、可筛选、可编辑，但不参与任何自动计算，"
    "也不影响归属和权限。拿不准是哪一类时就选这一项。")


# 放在 runtime/ 而不是台账目录：它是**配置性记忆**（跟人不跟数据），
# 台账被清空/重建时不该跟着丢。
_IMPORT_MAP_FILE = RUNTIME / "import_col_map.json"
# 读-改-写必须串行：两个企业同时导入时，各自读到同一份旧文件、各自写回，
# 后写的会把前一个企业的记忆整段抹掉（文件小、写很快，但丢的是配置，不是缓存）。
_IMPORT_MAP_LOCK = threading.Lock()


def _import_std_ok(std: str) -> bool:
    """这个标准列名能不能通过导入映射写入。白名单＝上表，避免前端传 `id`/`company_id` 这类系统列。"""
    return str(std or "") in _IMPORT_STD_ALL


def _import_map_all() -> dict:
    try:
        d = json.loads(_IMPORT_MAP_FILE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _import_map_get(company_id: str, pool: str) -> dict:
    """该企业 + 该池记住的「表头原文 key → 标准列」（非法值一律丢弃）。"""
    d = _import_map_all()
    got = (d.get(str(company_id or "default")) or {}).get(str(pool or "ledger")) or {}
    if not isinstance(got, dict):
        return {}
    return {str(k): str(v) for k, v in got.items() if _import_std_ok(str(v))}


def _import_map_put(company_id: str, pool: str, pairs: dict) -> int:
    """合并写入映射记忆（只增补，不删历史）。返回本次新增/改写条数。"""
    if not pairs:
        return 0
    with _IMPORT_MAP_LOCK:
        return _import_map_put_locked(company_id, pool, pairs)


def _import_map_put_locked(company_id: str, pool: str, pairs: dict) -> int:
    d = _import_map_all()
    cid = str(company_id or "default")
    ent = d.get(cid)
    if not isinstance(ent, dict):
        ent = d[cid] = {}
    bucket = ent.get(str(pool or "ledger"))
    if not isinstance(bucket, dict):
        bucket = ent[str(pool or "ledger")] = {}
    n = 0
    for k, v in pairs.items():
        k, v = str(k or ""), str(v or "")
        if not k or not _import_std_ok(v):
            continue
        if bucket.get(k) != v:
            bucket[k] = v
            n += 1
    if n:
        _IMPORT_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _IMPORT_MAP_FILE.with_name(_IMPORT_MAP_FILE.name + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, _IMPORT_MAP_FILE)      # 原子替换：写一半崩掉不会留下半截 JSON
    return n


def _cols_from_override(ov: dict) -> list[tuple[int, str]]:
    """前端确认过的列映射 {列序号: 标准列} → [(列位置, 标准列)]。

    ⚠️ 非法项**直接丢弃**而不是报错：前端传的是用户点出来的东西，出现非法值只可能是
    版本错位或手工构造，宁可少导一列，也不能把数据写到错的字段上。
    """
    out: list[tuple[int, str]] = []
    for k, v in (ov or {}).items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        std = str(v or "").strip()
        if idx < 0 or not _import_std_ok(std):
            continue
        out.append((idx, std))
    out.sort()
    # 同一字段被两列选中时**只取第一列**（与 `_map_columns` 的取舍一致）。
    # 不去重的话逐行取值是 dict 覆盖，后一列会悄悄盖掉前一列 —— 与用户看到的「重复，已忽略」不符。
    seen: set[str] = set()
    uniq: list[tuple[int, str]] = []
    for idx, std in out:
        if std in seen:
            continue
        seen.add(std)
        uniq.append((idx, std))
    return uniq


def _remember_mapping(data: dict, pool: str, cid: str) -> int:
    """把「本次确认的列名 → 字段」记下来（只记用户真正选了字段的列）。"""
    mp = data.get("mapping")
    if not isinstance(mp, dict):
        return 0
    pairs: dict = {}
    for _label, m in mp.items():
        if not isinstance(m, dict):
            continue
        hdr = m.get("headers") or []
        cols = m.get("cols") or {}
        if not isinstance(cols, dict) or not isinstance(hdr, list):
            continue
        _seen_std: set[str] = set()          # 去重按**工作表**做：不同 sheet 列名不同，各自都要记住
        for k, v in cols.items():
            try:
                i = int(k)
            except (TypeError, ValueError):
                continue
            raw = str(hdr[i]).strip() if 0 <= i < len(hdr) else ""
            std = str(v or "").strip()
            if not raw or not _import_std_ok(std):
                continue
            # 同一字段被多列选中时只记**第一列**（与写库口径一致）：
            # 否则第二列会把记忆里的正确对应改写成错的，下次自动套用就全错。
            if std in _seen_std:
                continue
            _seen_std.add(std)
            pairs[_hkey_raw(raw)] = std
    return _import_map_put(cid, pool, pairs)


def api_import_preview(data: dict) -> dict:
    """POST /api/import_preview —— 导入前**只读预演**（2026-11-20）。

    与 `/api/import` 吃同一份入参（file_b64/file_name 或 csv，加 pool），但**一行都不写**：
    不建合同/节点、不注册动态列、不动表头快照。返回每张表的：
      · 表头在第几行、有几行数据、自动识别成合同表还是节点表；
      · 每一列「源表列名 → 认成什么字段」（auto=自动、saved=上次记住的、空=没认出来）；
      · 该列第一条有值的样例（帮用户判断这列到底是什么）；
      · 必备字段缺哪几个（只提示，不拦）。
    前端据此弹确认页；用户确认后带 mapping 再调 /api/import。
    """
    _me = auth.get_request_user() or {}
    if _me and _me.get("role") not in U.SEE_ALL_ROLES:
        return {"ok": False, "error": "只有超级管理员或经营部可以导入数据"}
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    try:
        tables, source, hidden = _decode_upload(data)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"预演失败（{type(e).__name__}: {e}）"}
    cid = str(data.get("company_id") or "").strip() or _current_company_id()
    if _me.get("role") != U.ROLE_SUPER:
        cid = str(_me.get("company_id") or "") or cid
    memo = _import_map_get(cid, pool)
    sheets: list[dict] = []
    for label, rows in tables:
        if not rows or not any(any(str(c or "").strip() for c in r) for r in rows):
            sheets.append({"label": label, "empty": True, "kind": "", "header_row": -1,
                           "nrows": 0, "columns": [], "unmapped": 0,
                           "missing": [], "headers": []})
            continue
        hidx, cols = _find_header(rows)
        auto = {i: s for i, s in cols}
        kind = _detect_kind(set(auto.values()))
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        # 每列取第一条有值的样例（截 40 字）：用户看一眼就知道「标的额（含税）」是不是合同金额
        sample_val: dict[int, str] = {}
        for r in rows[hidx + 1: hidx + 21]:
            for i, c in enumerate(r):
                v = str(c if c is not None else "").strip()
                if v and i not in sample_val:
                    sample_val[i] = v[:40]
        columns: list[dict] = []
        for i, cell in enumerate(header_row):
            raw = str(cell if cell is not None else "").strip()
            if not raw:
                continue                 # 空表头列不上确认页（它们照样会作为动态列落库）
            std, src = auto.get(i, ""), ""
            if std:
                src = "auto"
            else:
                hit = memo.get(_hkey_raw(raw)) or memo.get(_hkey(raw)) or ""
                if hit:
                    std, src = hit, "saved"
            columns.append({"idx": i, "raw": raw, "std": std, "src": src,
                            "std_cn": _IMPORT_CN.get(std, ""),
                            "sample": sample_val.get(i, "")})
        mapped = {c["std"] for c in columns if c["std"]}
        # 类型没认出来（unknown）时按合同表的必备去体检 —— 绝大多数表是合同表，
        # 空着不显示反而让用户以为「没问题」。
        req = _IMPORT_REQUIRED.get(kind if kind in _IMPORT_REQUIRED else "contracts", ())
        adv = _IMPORT_ADVISED.get(kind if kind in _IMPORT_ADVISED else "contracts", ())
        missing = [{"key": k, "cn": _import_cn(kind, k)} for k in req if k not in mapped]
        advised = [{"key": k, "cn": _import_cn(kind, k)} for k in adv if k not in mapped]
        nrows = sum(1 for r in rows[hidx + 1:]
                    if any(str(c if c is not None else "").strip() for c in r))
        sheets.append({
            "label": label, "empty": False, "kind": kind,
            "header_row": hidx, "header_row_no": hidx + 1,     # 1-based，界面显示用
            "nrows": nrows, "ncols": len(columns),
            "columns": columns,
            "unmapped": sum(1 for c in columns if not c["std"]),
            "missing": missing,
            "advised": advised,
            # 表头原文全量（前端回传 mapping 时用它把「列序号 → 列名」还原成记忆键）
            "headers": [str(x if x is not None else "") for x in header_row[:400]],
        })
    return {
        "ok": True, "source": source, "pool": pool,
        "sheets": sheets,
        "hidden": [{"name": n, "rows": c} for n, c in hidden],
        # 字段清单：一份平的 28 项，不带任何分类标记（`core` 已随 `_IMPORT_CORE` 删除）。
        # 前端据此把下拉渲染成一整列，不再分组。
        # 2026-11-23：每项带 `hint`（这个字段干什么、不选会怎样），前端显示在下拉下方。
        "fields": {k: [{"key": a, "cn": b, "hint": _IMPORT_FIELD_HINTS.get(k, {}).get(a, "")}
                       for a, b in v]
                   for k, v in _IMPORT_FIELDS.items()},
        "field_raw_hint": _IMPORT_FIELD_RAW_HINT,
        "required": {k: [{"key": x, "cn": _import_cn(k, x)} for x in v]
                     for k, v in _IMPORT_REQUIRED.items()},
        "advised": {k: [{"key": x, "cn": _import_cn(k, x)} for x in v]
                    for k, v in _IMPORT_ADVISED.items()},
        "memo_count": len(memo),
    }


def _map_columns(header_row: list[str]) -> list[tuple[int, str]]:
    """表头行 → [(列位置, 台账标准列名)]；同一标准列只取一列。

    匹配三轮：① **表头原文精确命中**（`_RAW_HEADER_ALIASES`，专治「未收款金额（依据合同额）」
    这类归一化后撞名的列）；② 归一化后精确命中别名；③ 前缀命中（别名长度≥3，长别名优先），
    以容忍「合同编号/编号」「甲方全称（业主单位）」这类带注记的表头。
    同一标准列命中多列时，先按 `_COL_PREFERENCE` 取，再按列序取首个。
    """
    alias_lut: dict[str, str] = {}
    for std, aliases in _HEADER_ALIASES.items():
        for a in aliases:
            alias_lut.setdefault(_hkey(a), std)
    prefix = sorted(((k, v) for k, v in alias_lut.items() if len(k) >= 3),
                    key=lambda x: -len(x[0]))
    # 表头原文 LUT（去空白/星号冒号，但**保留括号附注**）
    raw_lut: dict[str, str] = {}
    for raw, std in _RAW_HEADER_ALIASES.items():
        raw_lut.setdefault(_hkey_raw(raw), std)
    hits: list[tuple[int, str, str]] = []          # (列位置, 标准列, 命中的别名 key)
    for i, cell in enumerate(header_row or []):
        k = _hkey(cell)
        if not k:
            continue
        # ① 原文精确（保留括号）优先
        rk = _hkey_raw(cell)
        std = raw_lut.get(rk)
        hit_key = rk
        if not std:
            # ② 归一化精确（去括号）
            std = alias_lut.get(k)
            hit_key = k
        if not std:
            # ③ 前缀（含联系方式的列不参与：见 _HDR_NO_PREFIX）
            if not any(x in k for x in _HDR_NO_PREFIX):
                for ak, astd in prefix:
                    if k.startswith(ak):
                        std, hit_key = astd, ak
                        break
        if std:
            hits.append((i, std, hit_key))
    out: list[tuple[int, str]] = []
    for std in dict.fromkeys(s for _i, s, _k in hits):     # 保持标准列在表里的出现顺序
        cand = [(i, k) for i, s, k in hits if s == std]
        pref = _COL_PREFERENCE.get(std)
        if pref and len(cand) > 1:
            def rank(c: tuple[int, str]) -> tuple[int, int]:
                k = c[1]
                for pi, p in enumerate(pref):
                    if k == p or k.startswith(p) or p.startswith(k):
                        return (pi, c[0])
                return (len(pref), c[0])
            cand.sort(key=rank)
        out.append((cand[0][0], std))
    return sorted(out, key=lambda x: x[0])


def _detect_kind(stds: set[str]) -> str:
    """按已映射的标准列自动识别导入类型：合同主档 or 应收节点。

    兜底（2026-10-20 用户口径「导入表格都能导入进去」）：
      · 有「节点编号」→ 应收节点（保持不变，最明确的信号）；
      · 有「合同编号」→ 合同主档；
      · 有「序号 + 项目名称」→ 合同主档（项目级汇总表）；
      · 只有「项目名称」（无序号/无编号，如只列项目与金额的分公司表）→ **也按合同主档**。
        否则这类表会被判成 unknown 整表拒绝——用户手里确实有这种表（如第一列是
        「档案编号」而非「序号」的分公司项目表），宁可按合同表收进来（编号自动生成），
        也不要因「类型识别不出来」而一行都进不去。
    """
    if "node_id" in stds:
        return "receivables"
    if "contract_id" in stds:
        return "contracts"
    if "seq" in stds and "name" in stds:
        return "contracts"
    if "name" in stds:
        return "contracts"
    return "unknown"


def _make_cid(seq: str) -> str:
    """无合同编号列时按「序号」生成编号：序号 1 → `001`（纯数字三位，无任何前缀）。

    2026-11-28 用户口径：自动编号全链路就是 `001`，内部也不带前缀。
    序号不是数字（空 / 「小计」/ 文字）→ 返回空串，由调用方接着**本池最大号 +1** 发一个
    纯数字号 —— 不再造 `CY-R{行号}` 那种兜底号（会和真编号混，且带前缀）。
    """
    s = str(seq or "").strip()
    m = re.fullmatch(r"(\d+)(?:\.0+)?", s)
    return f"{int(m.group(1)):03d}" if m else ""


def _alloc_cid(base: str, exist_ids: set[str]) -> str:
    """自动编号撞车时顺延到下一个空闲号（只认纯数字）。

    序号来自「按未收款金额降序」的排名，换一份表（如不同片区表）同一个序号会对应
    不同项目；此时若沿用同一编号，会把新项目当成「已存在」静默丢掉。故撞车即顺延。
    非纯数字的 base（源表自带编号 `HT-2026-001` 等）原样返回，由 `_dedup_any_cid` 兜底。
    """
    if base not in exist_ids:
        return base
    m = re.fullmatch(r"(\d+)", str(base or "").strip())
    if not m:
        return base
    width = len(m.group(1))
    start = int(m.group(1))
    for k in range(1, 2000):
        cand = f"{start + k:0{width}d}"
        if cand not in exist_ids:
            return cand
    return base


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


def _dedup_node_id(nid: str, exist_ids: set[str]) -> str:
    """节点编号冲突时顺延（2026-10-20 纯追加口径）：`{合同}-01` 冲突 → `{合同}-02` …，
    其它编号冲突 → 后缀 -2 / -3 …。重复节点绝不跳过。"""
    if nid not in exist_ids:
        return nid
    m = re.fullmatch(r"(.*)-(\d{2})", str(nid))
    if m:
        prefix = m.group(1)
        n = int(m.group(2))
        for k in range(1, 100000):
            cand = f"{prefix}-{n + k:02d}"
            if cand not in exist_ids:
                return cand
    for k in range(2, 100000):
        cand = f"{nid}-{k}"
        if cand not in exist_ids:
            return cand
    return nid


# 汇总行标记（小计 / 合计 / 总计）：源表里用于「分类汇总」的行，不是项目，导入时跳过。
# 与 core/collection_queue.py 既有口径一致（「源表最后一行是『合计』行…按设计跳过」）。
_SUMMARY_TOKENS = {"小计", "合计", "总计", "共计", "累计", "小計", "合計", "總計", "總合計"}
# 汇总标记可能带「合计：」「合计(元)」这类后缀，判定前剥掉尾部标点与金额单位
_SUMMARY_STRIP_RE = re.compile(r"[：:：,，、。．.\s]+$|[(（][^()（）]*[)）]$")


def _summary_reason(row: dict, keys: tuple[str, ...] = ("seq", "name", "contract_id")) -> str:
    """判定是否汇总行（小计 / 合计 / 总计），是则返回**可读原因**，否则返回空串。

    2026-10-20 事故：源表「全过程」sheet 的 `小计` 汇总行（seq 列写「小计」、其余列是
    求和数字）被误导入成 `CY-R0020`（编号 = 源行号），把求和值当成一个项目。
    2026-10-21 事故：主表源表最后一行「合计」（序号列写「合计」、项目名留空、金额列是
    全表求和）被导入成 `num235` —— 该行由旧版代码导入；现判定不变，但**导入结果里会
    写明跳过的是第几行、命中哪个字段**（用户 2026-10-21 要求「跳过哪一行为什么没写进去」）。"""
    for key in keys:
        raw = str(row.get(key, "") or "")
        v = re.sub(r"\s+", "", raw)
        for _ in range(2):
            t = _SUMMARY_STRIP_RE.sub("", v)
            if t == v:
                break
            v = t
        if v in _SUMMARY_TOKENS:
            key_cn = {"seq": "序号", "name": "项目名称", "contract_id": "合同编号",
                      "node_id": "节点编号", "desc": "款项说明"}.get(key, key)
            return f"{key_cn}为「{raw.strip()}」，判定为汇总行（非项目）"
    return ""


def _skip(res: dict, line: int, row: dict, reason: str) -> None:
    """记一条「跳过」明细（2026-10-21 用户要求：导入结果必须写明**跳过的是第几行、
    是哪个项目、为什么跳**），同时累加 skipped 计数。

    行号与源文件一致（`i` 从表头下一行起算，含源表标题行），便于用户回源表核对。
    """
    res["skipped"] += 1
    res.setdefault("skips", []).append({
        "line": line,
        "seq": str(row.get("seq", "") or ""),
        "name": str(row.get("name", "") or ""),
        "contract_id": str(row.get("contract_id", "") or row.get("node_id", "") or ""),
        "reason": reason,
    })


def _is_filler_row(row: dict) -> bool:
    """无身份填充行：**除金额列与序号外所有字段都空**，且所有金额列都为空或 0。

    ⚠️ 2026-10-26：`seq`（序号）**不算身份** —— 它只是行号，源表常把序号一路预填到几百行。
    实测事故：13 条「只有序号、项目名称与金额全空」的行被当成真实项目导入
    （当时生成的 223~227 / 248~249 / 243~244 / 35 号等），在催收队列里表现为
    「有编号、点进去什么都没有」的空壳。判定改为忽略 `_FILLER_IGNORE_COLS` 后，
    这类行归为填充行跳过；而「只填了档案编号/业主」的真实行仍然照常导入（不误伤）。

    2026-10-20 事故：源表「全过程」sheet 的空白填充行（仅「已收款」列有 0）被误导入成
    `CY-R0018` / `CY-R0019`。

    ⚠️ 2026-10-22 用户口径：「我数据都是有的瞎跳过」——原实现只看 name/contract_id/seq
    三个字段，于是**只填了「档案编号」「业主」而项目名称空着**的真实行也被当成填充行丢掉。
    现在改为看**整行所有字段**（含动态列）：只要行里任何非金额字段有内容，就不算填充行。"""
    for key, val in row.items():
        if key == "amount" or key in _AMOUNT_NEW_COLS or key in _FILLER_IGNORE_COLS:
            continue
        if re.sub(r"\s+", "", str(val or "")):
            return False
    for key in ("amount",) + _AMOUNT_NEW_COLS:
        raw = re.sub(r"\s+", "", str(row.get(key, "") or ""))
        if not raw:
            continue
        try:
            if Decimal(_num_norm(raw) or "0") != 0:
                return False
        except Exception:
            return False
    return True


def _is_repeated_header(raw: list[str], min_hits: int = _REPEAT_HEADER_MIN) -> bool:
    """该行是否是**重复出现的表头行**（多页拼接、按片区分段导出时常见）。

    判据：这一行能被列名映射认出 ≥`min_hits` 个标准列 —— 真实数据行不可能同时有这么多个
    单元格恰好等于列名（项目名称不会叫「项目名称」，业主不会叫「甲方全称」）。
    命中 → 调用方跳过，避免把一整行「项目名称｜甲方全称｜合同金额…」当成一个项目导进去。
    """
    if not raw:
        return False
    return len(_map_columns(raw)) >= min_hits


def _find_header(rows: list[list[str]]) -> tuple[int, list[tuple[int, str]]]:
    """定位表头行：取前 25 行中首个能匹配 ≥2 个已知列名的行（容忍标题行/空行）。"""
    fallback = None
    for i, row in enumerate(rows[:25]):
        if not any(str(c or "").strip() for c in row):
            continue
        cols = _map_columns(row)
        if len(cols) >= 2:
            return i, cols
        if fallback is None:
            fallback = (i, cols)
    if fallback is not None:
        return fallback
    return 0, []


def _cell(row: list[str], idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) else ""


def _num_norm(val: str, unit: str = "") -> str:
    """金额列容错 + 单位换算（**全系统唯一入口**，导入/编辑/节点/填充行判定都走这里）。

    去千分位、货币符号、单位词与空白（'￥1,350,000.75 元' → '1350000.75'），
    并把「亿元 / 万元 / 千元」换算成元：
      · `unit`：表头声明的单位（`_header_unit` 给出），如「万元」；
      · 单元格自身带单位时**以单元格为准**（明细行常混写，表头写元、某行写「1.2万元」）；
      · 两处都没有单位标识 → **按元原样返回，绝不猜测换算**
        （差 1 万倍比留空更难发现，所以宁可不换算也不猜）。
    返回值仍是字符串，由调用方转 Decimal（非法值会抛异常，由调用方按各自口径处理）。
    """
    s = str(val or "").strip()
    if not s:
        return ""
    scale = None
    for name, mult in _UNIT_SCALES:            # 顺序已保证「亿元」先于「万元」先于「元」
        if name in s:
            scale = mult
            break
    # 2026-11-03 用户口径：**不看表头声明的单位**，只在单元格自己写了「万元/亿元」时才换算。
    # 原因：表头写「（万元）」但某行其实填的是元、或者表头本身标错，整列会差 1 万倍，
    # 而且事后极难发现。程序不替用户猜单位，猜错一次就是灾难。
    # （`unit` 参数保留：调用方仍可传，只用于返回提示，不参与计算。）
    s = _strip_num_symbols(s)
    if not s:
        return ""
    if scale is None or scale == 1:
        return s
    out = f"{Decimal(s) * scale:f}"
    # 去掉换算后无意义的尾随 0（135.5 万元 → '1355000.0' → '1355000'）；
    # 落库前各调用方还会按需补 2 位小数，这里只求值本身干净。
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or s


def _rate_norm(val: str) -> tuple[str, str]:
    """比率列归一 → (落库值, 提示)。落库**统一为小数**（0.85），与展示层 `v*100` 同口径。

    源表可能写三种形态，全部收敛：
      · `0.85` → 0.85（本来就是小数，≤1 不动）
      · `85%`  → 0.85（带百分号，÷100）
      · `85`   → 0.85（无百分号但 >1，按百分数理解）
      · 空 / 占位符 → 空串（缺项留空，不猜）
      · 非数字 / 越界（<0 或 >100%）→ 空串并给提示
    """
    raw = str(val or "").strip()
    if not raw or raw.lower() in _NULL_TOKENS:
        return "", ""
    pct = ("%" in raw) or ("％" in raw)
    s = _strip_num_symbols(raw).replace("%", "").replace("％", "")
    if not s:
        return "", ""
    try:
        d = Decimal(s)
    except Exception:
        return "", f"「{raw}」不是有效数字，已留空"
    if pct or d > 1:
        d = d / 100
    if d < 0 or d > 1:
        return "", f"「{raw}」不在 0~100% 范围内，已留空"
    return f"{d:f}", ""


def _date_norm(val: str) -> str:
    """日期列规范化 + 合法性闸门。

    ① 裸数字且落在 Excel 序列号区间（1954–2119 年）→ 按日期换算成 ISO；
    ② 结果按**可得精度**输出（用户 2026-10-15 口径「没有日期就记到月就行了」）：
         · 完整日期 → `YYYY-MM-DD`
         · 只到月（源表 `2021-09-`）→ `YYYY-MM`
         · 只到年（源表 `2022-`）   → `YYYY`
       —— 截断日期不再当脏值丢弃，按精度保留，避免「本来知道年月却被清空」；
    ③ 真非日期文本（`暂未交至公司` / `未注明` 之类）→ 空串（台账约定：缺项留空，不猜值）。

    为什么 ③ 必须堵死：旧版只做 ①，这类文本会被原样写进台账，读取侧 date.fromisoformat()
    直接抛异常，把整张台账打不开（2026-10-15 事故）。由调用方负责把「被留空的日期」汇总成
    可读提示返回给用户；截断日期因已按精度保留，不再产生提示。
    """
    s = str(val or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{5}(\.\d+)?", s):
        f = float(s)
        if 20000 <= f <= 80000:
            from table_io import serial_to_str
            s = serial_to_str(f)[:10]
    d = L.parse_date(s)
    return d.isoformat() if d else ""


def _read_csv_dicts(path: Path, unscope: bool = False) -> list[dict]:
    """读台账 CSV 为 dict 列表（表头外的多余列丢弃）。

    2026-10-23 P1：**统一改走 `repo.read_table`** —— 全系统所有台账读取都过这一扇门，
    以后加身份过滤只改 `repo.visible()` 一处，不用逐个接口去改。
    当前 repo 的身份是「经营部/未登录」→ 全可见，**输出一个字节都没变**（已用金标准快照比对验证）。"""
    return repo.read_table(path, unscope=unscope)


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


def _ensure_ledger_files() -> None:
    """全新台账兜底：任一表缺失就先补空头文件（load_ledger 要求 contracts/receivables/actions 都存在）。

    ⚠️ 2026-10-15 全量自检补：原来只补 contracts/receivables —— 全新安装或把数据清空还原
    纯净 app 后，`load_ledger()` 读 actions.csv 直接 `missing_file`，所有读接口 500、页面全白。
    现在四张表（含 mirror_state）一起补；由 `main()` 启动时与 `_load_all()` 每次读取时兜底。"""
    L.LEDGER_DIR.mkdir(exist_ok=True)
    with L.ledger_write_lock():
        for fname, cols in (("contracts.csv", L.CONTRACT_COLS),
                            ("receivables.csv", L.RECEIVABLE_COLS),
                            ("actions.csv", L.ACTION_COLS)):
            p = L.LEDGER_DIR / fname
            if not p.exists():
                repo.write_csv(p, cols, [])
        # mirror_state（导出镜像状态）库里没有这张表，且它不属于业务数据 ——
        # CSV 存储下线后不再补空文件；load_mirror_state 对"文件不存在"已返回空列表，
        # 功能自然退化成"没有镜像记录"，不影响主台账（2026-10-30）。


# ================================================================ 晨越池（第二份对等台账）
# 2026-10-20 用户拍板（推翻旧「重名池」）：删掉重名池，改建两个**对等**的池 ——
#   ① 润达池（`台账/`，即原「合同主档」，编号 CY-#### 或源表自带编号）；
#   ② 主表池（`台账/主表池/`，财务主表等导入进去的池，编号沿用源表自带编号，无编号则 num1/num2…）。
# 两个池字段结构、登记、修改、节点、筛选能力**完全一致**，导入时可选择进哪个池。
# 统计口径（首页 KPI / 驾驶舱 / 巡检）默认「合算」= 两池合并；可切「台账」/「主表」单独看。
POOL_DIR = L.MAIN_POOL_DIR


_POOL_KEY_RE = __import__("re").compile(r"^p\d+$")

# ---------------------------------------------------------------- 池显示名（唯一来源）
_POOL_LABEL_CACHE: dict[tuple[str, str], str] = {}


def _pool_label(pool_key: str, company_id: str = "") -> str:
    """池的**显示名**：唯一来源 = `pool` 表，取不到才回落到 pool_key 本身。

    2026-11-27：这些文案原来把池名（「润达池 / 晨越池」）写死在代码里，库里一改名
    界面文案就跟不上 —— 这一轮统一收口到这里，**别在别处再写死中文池名**。
    池新建/改名/删除后，`api_pool_save` / `api_pool_del` 会调 `_pool_label_clear()` 清缓存。

    `company_id` 不传时按「当前企业」（`_default_company_id()`）查；多企业下若调用方
    知道自己属于哪家企业，应显式传入，否则会拿到默认企业那个同名池的名字。
    """
    k = str(pool_key or "").strip()
    cid = str(company_id or "").strip() or str(_default_company_id() or "")
    ck = (cid, k)
    if ck in _POOL_LABEL_CACHE:
        return _POOL_LABEL_CACHE[ck]
    name = ""
    try:
        if k:
            name = repo_db.db.scalar(
                "SELECT name FROM pool WHERE company_id=%s AND pool_key=%s", (cid, k)) or ""
    except Exception:
        name = ""
    _POOL_LABEL_CACHE[ck] = str(name) or k
    return _POOL_LABEL_CACHE[ck]


def _pool_label_clear() -> None:
    """池增删改后必须调：否则同一进程里还返回旧名字。"""
    _POOL_LABEL_CACHE.clear()


def _norm_pool(pool) -> str:
    """池归一 → 池 key。

    2026-11-10 起池不再固定两个：`ledger`（池1）/ `main`（池2）/ `p3`、`p4`…（企业自建）。
    key 是数据分区键（存在 lib.pool 里），**名字改了 key 不变**，所以这里只认 key 和旧中文名。
    """
    raw = str(pool or "").strip()
    if raw in ("main", "主表池", "晨越池"):          # noqa: POOLNAME —— 旧名兼容别名，不是显示文案
        return "main"
    if raw in ("", "ledger", "润达池"):              # noqa: POOLNAME —— 同上
        return "ledger"
    if _POOL_KEY_RE.match(raw):
        return raw
    return "ledger"


def _pool_of_dir(d) -> str:
    """目录 → 池 key（`台账/` = ledger、`台账/主表池/` = main、`台账/池3/` = p3）。

    ⚠️ 传进来的可能是**库目录**（`台账/池3/库/01 项目主档`），也可能再套一层 `库`。
    必须先退到池根再判，否则会把库名当池名、一路退回 ledger（实测：新池加节点报"合同不存在"）。
    """
    p_ = Path(d)
    if p_.name == L.LIB_DIR_NAME:              # .../库
        p_ = p_.parent
    if p_.parent.name == L.LIB_DIR_NAME:       # .../库/<库名>
        p_ = p_.parent.parent
    name = p_.name
    if name in ("主表池", "MAIN"):
        return "main"
    m = __import__("re").fullmatch(r"池(\d+)", name)
    if m and int(m.group(1)) >= 3:
        return "p" + m.group(1)
    return "ledger"


def _all_pool_keys() -> list[str]:
    """当前实际存在的池 key（取自 `pool` 表，**不写死**）。

    2026-11-27：原来 /api/meta 的 `pool_extra_cols` 硬编码 ledger/main 两个池，
    新增 p3 就取不到列定义。池数量与名字一律从表里来。
    跨企业同名池合并成一个 key（列定义按池共用，同 key 取一次即可）。
    """
    try:
        import db as _db
        keys: list[str] = []
        for r in _db.rows("SELECT DISTINCT pool_key FROM pool ORDER BY pool_key"):
            k = str(r["pool_key"] or "").strip()
            if k and k not in keys:
                keys.append(k)
        return keys or ["ledger", "main"]
    except Exception:
        return ["ledger", "main"]


# ======================================================== 写操作越权校验（2026-10-23）
# 读接口已经按身份筛行，但**写接口必须自己再判一次**：
#   · 看不见的行，不许改、不许加节点、不许记动作、不许传凭证
#   · 判据与读完全一致（走 repo.visible），避免"能看不能改"和"能改看不见"两种割裂
# ⚠️ 校验时读表要 unscope=True：这里是在**判断权限**，不是展示数据，
#    用过滤后的结果判断会得出"不存在"这种误导性结论。

def _ledger_denied() -> dict | None:
    """润达池的**池级**准入闸 —— 2026-11-10 起对片区角色放开，因此这里恒放行。

    口径变更（用户原话）：「片区角色不禁止进台账池，毕竟现在都按片区自动分配了；
    如果后面导入的数据没有片区也没事，反正没片区那些监理就看不到」。

    所以现在**不再有池级拒绝**，真正挡人的是**行级可见性**（`repo.visible` / `_visible_cids`）：
      · 片区经理 / 项目负责人 → 只看 zone ∈ 自己授权片区的行；
      · 片区为空的行（含导入数据写 `/` 的）→ 只有企业管理员/经营部/领导/超管能看；
      · 跨企业一律看不到（company_id 不同）。
    ⚠️ 保留这个函数而不是删掉 18 个调用点：以后若要恢复某类池级限制，只改这一处。
    """
    return None


def _ensure_contract_visible(cid: str, ref=None) -> dict | None:
    """写操作前的可见性校验：合同必须在当前身份可见集合里；全可见身份直接放行。

    2026-11-10 隔离测试：主表池全部写接口（改字段/改行/加节点/改进度）原来都没有片区校验 ——
    龙岗片区经理能改光明合同的字段、能给光明合同加节点，全部返回 ok=True。

    2026-11-25：调用方给了**内部主键**就按主键判。两池同编号 250 组，按编号判等于
    「只要同编号有一份可见就放行」，会放过另一池/另一企业的那一份。没给 ref 的旧调用点
    行为完全不变。
    """
    _vis = _visible_cids()
    if _vis is None:
        return None
    _r = _ref_int(ref)
    if _r:
        _refs = _visible_refs()
        if _refs is not None:
            return (None if _r in _refs
                    else {"ok": False,
                          "error": "没有该合同的权限（它不在你负责的片区，也不是你录入的）"})
    if str(cid or "").strip() in _vis:
        return None
    return {"ok": False,
            "error": "没有该合同的权限（它不在你负责的片区，也不是你录入的）"}


def _contract_row_for_write(cid: str, ledger_dir: Path) -> dict | None:
    """按显示编号/真实键定位合同行（不受权限过滤影响）。

    2026-10-30：库模式下池根是空表 → 一律找不到合同 →
    改/删节点、上传凭证全报「合同不存在」。改为按整池从库里读。
    """
    if repo.db_mode():
        _base = Path(ledger_dir)
        _pool = _pool_of_dir(_base)
        rows = _db_pool_rows(_pool, "contracts")
        hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
        if hit is None:
            return None
        return next((r for r in rows if str(r.get("contract_id", "")) == str(hit)), None)
    rows = repo.read_table(Path(ledger_dir) / "contracts.csv", unscope=True)
    hit = _alias_hit(cid, (r.get("contract_id", "") for r in rows))
    if hit is None:
        return None
    return next((r for r in rows if str(r.get("contract_id", "")) == str(hit)), None)


def _guard_contract_write(cid: str, ledger_dir: Path, what: str = "修改") -> dict | None:
    """没有权限就返回拒绝体；有权限返回 None。

    返回体刻意用「不存在或无权操作」而不是「无权」—— 不泄露"这条数据存在但不属于你"。
    """
    s = repo.current_session()
    row = _contract_row_for_write(cid, ledger_dir)
    if row is None:
        return {"ok": False, "error": f"合同不存在: {cid}"}
    if not repo.visible(row, s):
        return {"ok": False,
                "error": f"没有{what}该合同的权限（它不在你负责的片区，也不是你录入的）"}
    return None


BAD_CHARS = "\\/:*?\"<>|"


# 2026-11-27 库概念下线：`_safe_lib()` / `_dir_of_contract()` / `_lib_dir()` 三个函数删除。
# 它们存在的唯一目的是「把库名拼成磁盘目录」，数据搬进 MySQL 后这条路径只做一件事：
# 绕一圈回到池目录。现在调用点一律直接用 `_pool_dir(pool)`，少一次查库、少一个坑
# （旧的 `_dir_of_contract` 在 db 模式下要查一次 `JOIN lib` 才敢返回目录）。


def api_libraries(q: dict | None = None) -> dict:
    """GET /api/libraries —— **已下线，恒返回空列表**。

    2026-11-19 前端库下拉就撤了，2026-11-27 后端库概念整体删除。
    保留这个路由只为让极老的缓存页面不 404（返回空列表即可让它正常降级）。"""
    return {"ok": True, "pool": str((q or {}).get("pool") or "ledger"),
            "libs": [], "total": 0,
            "note": "库概念已下线，一个池就是一个数据容器"}


def _db_pool_rows(pool: str, table: str = "contracts") -> list[dict]:
    """取整池数据（一个池就是一个容器），用于自动编号、概览合计等。

    ⚠️ 2026-11-27：直接调 `_read_contracts(pool)`。原来签名叫 `(pool, lib)`、
    传 None 表示"所有库合并"，库没了以后这个参数也跟着没了。
    """
    import repo_db
    if table == "contracts":
        return repo_db._read_contracts(pool)
    if table == "receivables":
        return repo_db._read_nodes(pool)
    if table == "actions":
        return repo_db._read_actions(pool)
    return []


def _pool_rows(pool: str, table: str = "contracts") -> list[dict]:
    """整池的数据行，用于自动编号，避免两个池撞号。"""
    base = _pool_dir(pool)
    if repo.db_mode():
        return _db_pool_rows(pool, table)
    out: list[dict] = []
    for dd in L.lib_dirs(base):
        f = dd / (table + ".csv")
        if f.exists():
            out.extend(_read_csv_dicts(f, unscope=True))
    return out


def _pool_dir(pool: str) -> Path:
    """`pool` 字符串 → 台账目录。`main` / `晨越池` → 晨越池；其余（`ledger` / `润达池` / 空）→ 润达池。

    全系统统一一条映射（导入 / 登记 / 修改 / 节点 / 统计 / 动态列 / 动作 / 催收队列都走它），
    避免「这里写 `台账/主表池`、那里写 `台账/`」出现口径分裂。"""
    k = _norm_pool(pool)
    if k == "ledger":
        return L.LEDGER_DIR
    if k == "main":
        return L.MAIN_POOL_DIR
    return L.LEDGER_DIR / ("池" + k[1:])          # p3 → 台账/池3


def _load_pool_ledger(pool):
    """按池读**完整台账**（合同 + 节点 + 动作）。main → 晨越池；其余 → 润达池。

    ⚠️ 与「统计口径」的 `_ledger_for_scope` 是两回事：那条是给 KPI/驾驶舱做两池**合算**用的，
    这条只取**一个池**，给「动作留痕/动作日志」这类必须落在具体某个池的写读路径用。
    ⚠️ 2026-11-27：去掉 `lib` 参数。原来「必须带上库，否则读池根得到空台账」的坑随库一起消失。
    """
    if _norm_pool(pool) == "main":
        return _load_pool()
    _ensure_ledger_files()
    return L.load_ledger()


def _ensure_pool_files() -> None:
    """晨越池台账兜底：contracts / receivables / actions 三表缺失即补空头文件。

    ⚠️ 必须补 actions.csv —— `L.load_ledger(dir)` 会连 actions 一起读，缺了直接抛
    `missing_file`（与主档 `_ensure_ledger_files` 同因）。"""
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    with L.ledger_write_lock(POOL_DIR):
        for fname, cols in (("contracts.csv", L.CONTRACT_COLS),
                            ("receivables.csv", L.RECEIVABLE_COLS),
                            ("actions.csv", L.ACTION_COLS)):
            p = POOL_DIR / fname
            if not p.exists():
                repo.write_csv(p, cols, [])


def _load_pool():
    """读晨越池台账（独立目录，与润达池 `_load_all` 完全并行、互不影响）。"""
    _ensure_pool_files()
    return L.load_ledger(POOL_DIR)


def _row_sort_key(c):
    """表格行排序键（2026-10-29 修）：**按源表「序号」的数字大小排**。

    为什么改：台账页/主表池表显示的是源表序号，但原来按合同编号 `_pool_sort_key` 排序 ——
    自动编号是按导入顺序发的，和源表序号没有任何对应关系，于是表格里出现
    「65 → 6 → 68」这种明显的乱序（用户当场截图指出，看着像丢行）。
    序号非数字（空/「小计」等）一律排最后，同类内再按合同编号稳定排序。
    """
    s = str(getattr(c, "seq", "") or "").strip()
    if s.isdigit():
        return (0, int(s), _pool_sort_key(getattr(c, "contract_id", "")))
    return (1, 0, _pool_sort_key(getattr(c, "contract_id", "")))


def _pool_sort_key(cid: str):
    """合同编号排序键：纯数字优先按数值（1、2、3…10 而不是 1、10、100…），
    其余按历史 `CY-####` → 字符串 的自然顺序。

    2026-10-22：字符串排序会把 10 排到 2 前面，所以纯数字必须先按数值比。
    2026-11-28：自动编号已统一成纯数字，`num{n}` 前缀不再产生，对应分支删除；
    `CY-` 分支只服务旧安装/旧备份里的历史数据（显示为 001，排序仍按数值）。"""
    s = str(cid or "").strip()
    if re.fullmatch(r"\d+(?:\.0+)?", s):
        return (0, int(float(s)), "")
    m = re.fullmatch(r"CY-0*(\d+)", s, re.I)               # 历史自动编号 CY-0001（兼容）
    if m:
        return (1, int(m.group(1)), s)
    return (3, 0, s)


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


def api_pool_contracts_any(q: dict | None = None) -> dict:
    """GET /api/pool_contracts?pool=<key>&lib=<库> —— 任意池的合同列表（2026-11-10 多池）。

    与 `/api/contracts`（池1）、`/api/rm_contracts`（池2）返回同结构，
    前端因此可以用同一套渲染逻辑显示"企业自建池"。行级权限与其它接口同源。
    """
    q = q or {}
    _raw_pool = str(q.get("pool") or "").strip()
    # 2026-11-19：先按**池名**精确匹配（用户改过名的池，名字才是准的），再按 key 归一。
    # 原来直接 _norm_pool 会把不认识的中文名一律归到金泽池 —— `?pool=池2` 拿到 250 条金泽数据，
    # 不报错、只是数错了；池不存在时也必须报错，不能悄悄回落。
    _named = {p["name"]: p["key"] for p in _pools_for()}
    _keys = {p["key"] for p in _pools_for()}
    # ⚠️ 这里的两个中文旧名只做**兼容兜底**，不是显示文案：新池名走上面的 `_named` 动态匹配，
    #    所以用户把池改名后依然能按新名字路由到正确 key。删掉旧名会让老缓存页面传旧名时
    #    被 `_norm_pool` 静默归到 ledger（数错但不报错），所以保留。
    _aliases = _keys | set(_named.keys()) | {"ledger", "main", "主表池", "晨越池"}   # noqa: POOLNAME
    if _raw_pool and _raw_pool not in _aliases:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if _raw_pool and _raw_pool in _named:
        pool = _named[_raw_pool]
    else:
        pool = _norm_pool(_raw_pool)
    d = _pool_dir(pool)
    cfg = config_loader.load_config(ROOT)
    led = L.load_ledger(d)
    today = date.today()
    vis = _visible_cids()
    rows = [contract_brief(led, cfg, c, today)
            for c in sorted(led.contracts, key=_row_sort_key)
            if vis is None or c.contract_id in vis]
    # 2026-12-01 QA 修复：**这个分支原来完全忽略 q** —— `/api/contracts?pool=ledger&q=xxx`
    # 会返回整池 250 条（不报错、只是数错），与不带 pool 的 `/api/contracts?q=xxx`
    # 行为不一致，脚本/第三方按池搜索时会被误导。现在与主分支同一口径（编号/名称/业主）。
    _kw = str(q.get("q") or "").strip().lower()
    if _kw:
        rows = [r for r in rows
                if _kw in str(r.get("contract_id") or "").lower()
                or _kw in str(r.get("name") or "").lower()
                or _kw in str(r.get("counterparty") or "").lower()]
    return {"contracts": rows, "pool": pool,
            "extra_cols": _ext_cols_live("contracts", d),
            "columns": _ledger_columns_all(d),
            "pool_name": next((x["name"] for x in _pools_for() if x["key"] == pool), pool)}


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


def api_add_pool_receivable(data: dict) -> dict:
    """重名池新增应收节点：与主档同字段；合同必须存在于池内（键空间不跨池）。"""
    _deny = _ensure_contract_visible(str(data.get("contract_id") or ""))
    if _deny:
        return _deny
    # 2026-10-20：只强制 contract_id，金额留空 → 0（与主档同口径）。
    required = ["contract_id"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        return {"ok": False, "error": f"必填字段缺失: {missing}"}
    if data["contract_id"] not in {c.contract_id for c in _load_pool().contracts}:
        return {"ok": False, "error": "合同编号不存在（重名池）"}
    try:
        due = date.fromisoformat(str(data["due_date"])) if str(data.get("due_date", "")).strip() else None
        amt = Decimal(_num_norm(str(data["amount"]))) if str(data.get("amount", "")).strip() else Decimal("0")
    except Exception:
        # 2026-12-01 QA：原来这里直接把异常拼进提示，用户填「abc」会看到
        # 「格式错误: [<class 'decimal.ConversionSyntax'>]」—— 改成说人话。
        return {"ok": False, "error": "金额或日期格式不正确（金额只能填数字，日期用日期选择器）"}
    import csv as _csv
    path = POOL_DIR / "receivables.csv"
    ext_keys = _ext_col_keys("receivables", POOL_DIR)
    _ensure_pool_files()
    # 同润达池：主键解析放在锁外（锁内调 _load_all 会二次取锁，自己等自己）
    _cid_now = str(data["contract_id"])
    _ref_guess = next((getattr(c, "id", None) for c in _load_all()[1].contracts
                       if c.contract_id == _cid_now), None)
    with L.ledger_write_lock(POOL_DIR):
        rows = repo.read_table(path)
        typed = str(data.get("node_id", "") or "").strip()
        nid = typed or _next_node_id(_cid_now, rows, _ref_guess)
        dup_nid = _alias_hit(nid, (r.get("node_id", "") for r in rows))
        if dup_nid is not None:
            same = "" if dup_nid == nid else f"（池内键 {dup_nid}）"
            return {"ok": False, "error": f"节点编号已存在: {nid}{same}"}
        # 2026-11-25 同一口径：预付款 / 结算 一个合同各只能有一个
        _kind = _node_single_kind(data.get("desc"))
        if _kind:
            _ref_now = _ref_guess or _contract_ref_of(_cid_now)
            _dup = _node_kind_conflict(rows, _ref_now, _kind)
            if _dup is not None:
                return _node_kind_dup_error(_kind, _dup)
        # 2026-11-12 口径「保存节点不再自动记为已收」：新节点一律 paid=0，
        # 收款只能由 node_payment 明细产出。**忽略**入参 paid_amount ——
        # 旧前端会传 amount（表格上没有「已收」输入框），等于把每个新节点记成已收，
        # 而明细表里一条记录都没有（2026-11-13 清理时发现，润达池/晨越池两处都有）。
        paid = Decimal("0")
        status = L.derive_node_status(due, amt, paid)
        new_row = {"node_id": nid, "contract_id": data["contract_id"],
                   "desc": str(data.get("desc", "")), "amount": f"{amt:.2f}",
                   "due_date": due.isoformat() if due else "",
                   "invoice_no": str(data.get("invoice_no", "") or ""),
                   "request_date": "", "status": status, "paid_amount": f"{paid:.2f}"}
        for k in ext_keys:                     # 动态列：未填即空
            new_row[k] = str(data.get(k, "") or "")
        rows.append(new_row)
        repo.write_csv(path, L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys), rows)
    return {"ok": True, "node_id": nid, "auto_id": not typed}


def _import_table(rows: list[list[str]], kind: str, source: str = "",
                  pool: str = "ledger", lib: str = "", company_id: str = "",
                  override: dict | None = None) -> dict:
    """导入入口：整段「读 → 改 → 写」必须持台账写锁（并发导入会互相吞行 —— 见 ledger 顶部说明）。

    `pool`：`ledger`（润达池，默认）/ `main`（晨越池）—— 两个池对等，导入时选择进哪个。
    `override`：用户在确认页确认过的列映射 `{header_row: int, cols: {列序号: 标准列}}`；
      为 None 时走原来的自动识别（老调用方/脚本不受影响）。"""
    d = _pool_dir(pool)
    with L.ledger_write_lock(d):
        return _import_table_locked(rows, kind, source, pool, lib, company_id, override)


# ---------------------------------------------------------------- 导入：行级拆分（2026-12-02）
# `_import_table_locked` 原来 529 行，一个函数里同时做「编号分配 / 金额解析 / 字段归一化 /
# 节点构造」四件事，改任何一条口径都要在 500 行里找。这里按**关注点**拆成 4 个纯函数，
# 主线只保留「读库 → 逐行 → 写盘」。
#
# 搬运原则（重要）：原语句**逐字搬**，只把闭包变量改成入参、`return` 带出结果；
# 不顺手改口径、不顺手合并分支。所以 `git diff` 里被删掉的每一行，都能在新增行里
# 找到同样的文本（缩进/变量名除外）。要核对等价性就比这两个集合，别靠"看着像"。

def _imp_alloc_contract_cid(row: dict, db: list[dict], exist_ids: set,
                            res: dict, i: int) -> tuple:
    """给一行导入数据定合同编号。返回 (cid, raw_cid)。

    源表带编号 → **原样用**（2026-11-12 死律「表什么样导入就什么样」），重复只计
    `dup_ids`、不加后缀 —— 唯一性由自增主键 `id` 保证。源表没编号 → 按「序号」发；
    序号不是数字就接**本池最大号 +1**（2026-11-28：编号只有一套纯数字模板）。
    """
    _raw_cid = ""                     # 2026-11-12：源表原编号，原样存、原样显示
    if row.get("contract_id"):
        _raw_cid = row["contract_id"]
        cid = _raw_cid
        # 2026-11-16 用户口径：编号重复是源表本来如此、系统原样接收，
        # 属于正常情况，不再报（唯一性由自增主键 id 保证）。
        if cid in exist_ids:
            res["dup_ids"] = int(res.get("dup_ids") or 0) + 1
    else:                                 # 无合同编号 → 按序号发纯数字编号（001、002…）
        # 2026-11-28 用户口径：自动编号只有一套模板 = 第一个池那套（纯数字三位、无前缀），
        # `main` 与企业自建池 `p3` 一律同一套 —— 原来的「main 走 num 体系、其它走 CY 体系」
        # 两套前缀一起废掉。序号不是数字（空 / 「小计」/ 文字）→ 不再造 `CY-R{行号}`
        # 兜底号（会和真编号混、还带前缀），直接接着**本池最大号 +1** 发一个纯数字号。
        base = _make_cid(row.get("seq", ""))
        if base:
            cid = _alloc_cid(base, exist_ids)
            if cid != base:
                res["errors"].append(f"第{i}行：编号 {base} 已被其它项目占用 → 本项目改用 {cid}")
        else:
            cid = _next_cid([r.get("contract_id", "") for r in db]
                            + [r.get("contract_no", "") for r in db])
            if cid in exist_ids:              # 极端：与已占编号撞了再顺延
                cid = _alloc_cid(cid, exist_ids)
    return cid, _raw_cid


def _imp_parse_amount(row: dict, col_units: dict, res: dict, i: int, cid: str) -> tuple:
    """解析「合同金额」一格，返回 (amt, amt_raw)。

    amt 为 None 表示**留空**（三种情况：源表写的是文字 / 负数 / 天文数字）。
    `amt_raw` 是源表原文，进 `amount_raw` 列，界面照原样显示。
    """
    # 金额异常不再拦截：解析失败按 0 进入（2026-10-20 用户口径「异常也正常进入」）。
    _amt_raw = ""                      # 金额格原文（文字时用它回填 amount_raw）
    try:
        amt = Decimal(_num_norm(row.get("amount"),
                                col_units.get("amount", "")) or "0")
    except Exception:
        # 2026-10-23 修复：原来把异常对象塞进文案，用户看到的是
        # 「金额格式错误（<class 'decimal.ConversionSyntax'>）」—— 完全看不懂。
        # 改成回显源表里的原值，一眼能定位是哪一格写错了。
        _bad_amt = str(row.get("amount", "") or "").strip()
        # 2026-11-16 用户口径：金额格是文字（如「中标下浮率：25%」）时，
        # 原文会存进「金额性质」列、界面与导出照原样显示 —— 数据没丢，不算异常，
        # 不再逐条报错，只在导入结果里汇总一句（见 res["amount_text"]）。
        res["amount_text"] = int(res.get("amount_text") or 0) + 1
        # 2026-11-16 用户口径：**导入值与源表不符的必须提示**。
        # 源表这格是文字，系统只能存 0.00 —— 数值变了，所以要报；
        # 文案要说清"原文没丢、存在哪"，而不是只说"已按 0 导入"。
        # 2026-11-17 用户口径：这类**不是错误、是"导入值与源表不一致"**，
        # 单独放进 warns（前端黄色），错误（errors）仍是红色。
        res["warns"].append(
            f"第{i}行：{cid} 合同金额源表是文字「{_bad_amt}」，系统不计入金额"
            f"（原文原样显示，不参与合计）")
        # 2026-11-12 用户死律「表什么样导入就什么样」：原文不能丢。
        if _bad_amt and not str(row.get("amount_type") or "").strip():
            row["amount_type"] = _bad_amt
        # 2026-11-21：原文进专用列 `amount_raw`，数值列留空（NULL）——
        # 界面就会显示用户写的那串字（「待定」），而不是「¥0.00」冒充真实金额。
        _amt_raw = _bad_amt
        amt = None
    # 2026-10-26：负数与超长**留空**，不写进台账。
    # 口径：格式错（上一段）尚可按 0 兜底；但负数/天文数字是"值本身不可信"，
    # 写 0 会把它变成真实金额参与对账，写原值会让合计与节点校验全崩 → 只能留空。
    if amt is not None and amt < 0:
        res["errors"].append(
            f"第{i}行：{cid} 的合同金额为负数（{amt}），已留空，请回源表核对")
        amt = None
    elif amt is not None and abs(amt) > _AMOUNT_MAX_ABS:
        res["errors"].append(
            f"第{i}行：{cid} 的合同金额超出可表示范围（{amt}），已留空，请回源表核对")
        amt = None
    return amt, _amt_raw


def _imp_normalize_contract_row(new_row: dict, res: dict, i: int, cid: str,
                                col_units: dict) -> None:
    """新合同行的「金额类 / 整数类 / 日期 / 回款率」四组列归一化（就地改 new_row）。

    统一口径：解析不出来的**不拦人**，数值列留空、原文进 `*_raw` 列，界面照原样显示。
    """
    # 金额类 / 整数类新列做归一化（补 2 位小数 / 取整），异常留空不拦截。
    for nc in _AMOUNT_NEW_COLS:
        if new_row.get(nc):
            try:
                new_row[nc] = f"{Decimal(_num_norm(new_row[nc], col_units.get(nc, '')) or '0'):.2f}"
            except Exception:
                # 2026-11-17：与「合同金额」同口径 —— 源表是文字不是错误，是"导入值与源表不一致"；
                # 原文并入「金额性质」列保住（原先只留空，原文丢失）。
                # 原文只记一次：金额性质列若已含同一段文字（多数框架合同三列写的一样），不重复追加
                _raw_txt = str(new_row.get(nc) or "").strip()
                # 2026-11-20：原来用 `EDIT_COL_CN.get(nc, nc)` —— 那份是旧的手工映射，
                # 新建字段不在里面，提示直接吐英文键（「的「amount_orig」源表是文字」），
                # 用户看不懂。统一从 `_IMPORT_FIELDS` 取中文名（唯一真源）。
                _cn = _import_cn("contracts", nc)
                _cur_type = str(new_row.get("amount_type") or "").strip()
                if _raw_txt and _raw_txt not in _cur_type:
                    _note = f"{_cn}：{_raw_txt}"
                    new_row["amount_type"] = (_cur_type + "；" + _note) if _cur_type else _note
                res["warns"].append(
                    f"第{i}行：{cid} 的「{_cn}」源表是文字「{_raw_txt}」，"
                    f"系统留空（原文原样显示，不参与合计）")
                # 2026-11-21：原文进对应的 *_raw 列，界面显示它、筛选能筛到它
                new_row[nc + "_raw"] = _raw_txt
                new_row[nc] = ""
    for nc in _INT_NEW_COLS:
        if new_row.get(nc):
            try:
                new_row[nc] = str(int(Decimal(_num_norm(new_row[nc], col_units.get(nc, '')) or "0")))
            except Exception:
                res["errors"].append(
                    f"第{i}行：{cid} 的「{_import_cn('contracts', nc)}」格式错误，已留空")
                # 2026-11-21：原文留一份，界面照原样显示（数值列留空，不参与计算）
                new_row[nc + "_raw"] = str(new_row.get(nc) or "").strip()
                new_row[nc] = ""
    for f in _DATE_FIELDS:                    # 其余日期列做序列号容错 + 精度规范化
        if f == "sign_date" or not new_row.get(f):
            continue
        raw_v = new_row[f]
        new_row[f] = _date_norm(raw_v)
        if not new_row[f]:
            # 2026-11-20 用户口径：「别因为一格写了备注就报错」。
            # 日期格写文字（「无开票」「暂未交至公司」）是源表常见写法，系统留空即可，
            # 归到 warns（提示）而不是 errors（错误）—— 否则一次导入 20 条"错误"，
            # 用户以为整张表有问题。真写错的日期同样能在这条提示里看到原值。
            # 2026-11-21：原文进 *_raw，界面照原样显示（「待定」不再变成空白）。
            new_row[f + "_raw"] = str(raw_v or "").strip()
            res["warns"].append(
                f"第{i}行：{cid} 的「{_DATE_FIELD_CN.get(f, f)}」"
                f"源表写的是「{raw_v}」，系统留空（原样显示，不参与联动）")
    # 回款率归一到小数（2026-10-26）：源表 `0.85` / `85%` / `85` 三种写法统一成 `0.85`，
    # 与展示层 `v * 100` 同口径。原来原样存字符串 → 源表写 85 时页面显示 8500%。
    for rc in _RATE_COLS:
        if new_row.get(rc):
            _rv, _rnote = _rate_norm(new_row[rc])
            new_row[rc] = _rv
            if _rnote:
                res["errors"].append(
                    f"第{i}行：{cid} 的「{EDIT_COL_CN.get(rc, rc)}」{_rnote}")


def _imp_make_contract_node(row: dict, new_row: dict, cid: str, nid: str, amt,
                            col_units: dict, today, res: dict, i: int,
                            owner_index: int) -> dict:
    """构造一行合同对应的「合同款」汇总节点。

    已收**先写 0**，源表那个数放 `_opening` 交给主线走统一收款入口落成期初明细 ——
    这样「节点已收 = 明细合计」是结构保证，不靠"记得同步"（2026-11-14）。
    """
    try:                                # 已收款列可能带「（决算退款xxx）」这类文本，不能崩整表
        paid = Decimal(_num_norm(row.get("paid_amount"),
                                 col_units.get("paid_amount", "")) or "0")
    except Exception:
        res["errors"].append(f"第{i}行：{cid} 已收款格式错误，按 0 导入")
        paid = Decimal("0")
    # 2026-10-26：**必须落应付日** —— 没有应付日就永远算不出逾期（用户实测"全是未逾期"）。
    # 口径：竣工即应付 → 应付日 = 竣工验收日（acceptance_date）+ 付款期限天数（有则加）。
    _due = ""
    _acc = new_row.get("acceptance_date") or ""
    if _acc:
        _due = _acc
        try:
            _pt = int(str(new_row.get("pay_term_days") or "0").strip() or 0)
        except Exception:
            _pt = 0
        if _pt:
            from datetime import timedelta as _td
            # 2026-11-19 修：原来写的是 PartialDate.parse(...) 与 .to_date()，
            # 两个都不存在 —— 只要导入的数据带「约定付款期限」，
            # 整个导入直接 500（实测：模板一贴就报 AttributeError）。
            # 正确入口是模块级 parse_date()，返回 date（部分精度时是 PartialDate，也是 date 子类）。
            from ledger import parse_date as _parse_date
            _d = _parse_date(_acc)
            if _d:
                _due = (_d + _td(days=_pt)).isoformat()
    # 已竣工 → 应付日=竣工日、无日期时按项目进度判到期，都在读取时由
    # ledger.resolve_due_date / node_is_overdue 统一推导。
    # 这里状态只按「节点自身应付日」算（导入时为空 → PARTIAL/NOT_DUE），
    # 好让巡检引擎用进度判定把状态翻转成 OVERDUE 并生成待办告警。
    return {"node_id": nid, "contract_id": cid, "desc": "合同款",
            # 2026-11-13：记下本行挂在合同列表的哪个位置。合同写完后
            # 按这个索引回填 contract_ref —— 否则同编号两条合同时，
            # 节点只带编号、存储层退回"按编号取第一条"，两条合同的节点
            # 会全挂到前一条上（实测 CY-QZ-2022-001：211 有 2 个节点、
            # 251 有 0 个，且 1887910 = 809070 + 1078840）。
            "_owner_idx": owner_index,
            "source": "import",
            "amount": (f"{amt:.2f}" if amt is not None else "0.00"),
            "due_date": _due, "invoice_no": "",
            "request_date": "",
            "status": L.derive_node_status(None, amt, paid, today),
            # 2026-11-14（用户口径「期初改成登记收款，放进统一接口」）：
            # 节点已收**不再直接抄源表** —— 先写 0，源表那个数交给
            # 下面的 `_record_opening_payments` 走统一收款入口落成期初明细，
            # 再由明细算回 `paid_amount`。
            "paid_amount": "0.00",
            "_opening": f"{paid:.2f}"}


def _import_table_locked(rows: list[list[str]], kind: str, source: str = "",
                         pool: str = "ledger", lib: str = "", company_id: str = "",
                         override: dict | None = None) -> dict:
    """把一张表（rows）导入台账。返回 {ok, kind, imported, updated, skipped, nodes, errors[, error]}。

    表头行自动定位 → 列别名映射 → 逐行导入 → 写回。语义是**纯追加**（2026-10-20 用户口径）：
    不查同名、不整行刷新、不拦截歧义、不跳过 —— 每一行都新建一条；重新导入相同数据会再建一条
    （编号冲突自动顺延，绝不覆盖、绝不跳过）；字段异常（金额/日期格式错、编号/名称空）一律
    照常进入，异常字段按 0 / 留空处理。仅整行全空才跳过。

    为什么靠编号顺延而不是编号去重：编号（序号）会随排名变动，靠编号去重会把新项目当老项目
    静默丢掉；纯追加 + 编号顺延可保证每一行都落账、且键不冲突。
    """
    res: dict = {"ok": False, "kind": kind, "imported": 0, "updated": 0, "skipped": 0, "nodes": 0,
                 "errors": [], "warns": [], "skips": []}
    # 2026-11-10 多企业：整批数据归当前账号的企业。
    # 超管没有企业归属，导入时可用 data["company_id"] 指定；非超管强制本企业（防越权写入别家）。
    _imp_cid = str(company_id or "").strip() or _current_company_id()
    _me_imp = auth.get_request_user() or {}
    if _me_imp.get("role") != U.ROLE_SUPER:
        _imp_cid = str(_me_imp.get("company_id") or "") or _imp_cid
    d = _pool_dir(pool)             # 导入目标目录：池 / 库（空库＝池根）
    hidx, cols = _find_header(rows)
    # 2026-11-20：用户在确认页改过的映射优先于自动识别（预演与写库必须用同一套列，
    # 否则「确认页显示导 12 列、实际导 18 列」—— 用户签字的东西跟落库的东西不一致）。
    if isinstance(override, dict):
        _ov = override.get("cols")
        if isinstance(_ov, dict):
            _new = _cols_from_override(_ov)
            # 一列字段都没指认（全选「不导入」）→ 交回自动识别，而不是整表拒绝：
            # 用户看到的是"什么都没导"，跟他「全部当普通列」的意图相反。
            if _new:
                auto_cols = cols
                cols = _new
                _hr = override.get("header_row")
                if isinstance(_hr, int) and 0 <= _hr < len(rows):
                    hidx = _hr
                # 确认页把 node_id/contract_id 都设成「不导入」时，自动识别仍能定类型；
                # 用自动结果兜底，避免整表因为「定不了类型」被拒。
                if kind == "auto" and _detect_kind({s for _i, s in cols}) == "unknown":
                    kind = _detect_kind({s for _i, s in auto_cols})
    if not cols:
        res["error"] = "无法识别表头：须含 合同编号/contract_id 或 节点编号/node_id 等已知列名"
        return res
    stds = {std for _i, std in cols}
    if kind == "auto":
        kind = _detect_kind(stds)
    if kind not in ("contracts", "receivables"):
        # 2026-10-23：这句原来只写「表头须含 合同编号 或 节点编号」，用户不知道说的是
        # 哪张表、也不知道后果。改成指明"整张表被跳过"，并给出实际表头前几个名字。
        _sample = "、".join(str(x) for x in list(stds)[:5]) if stds else "（一个已知列都没认出来）"
        res["error"] = (f"这张表被跳过：表头里既没有「合同编号」也没有「节点编号」，"
                        f"判断不出是合同表还是节点表。识别到的列：{_sample}")
        return res
    res["kind"] = kind
    today = date.today()

    if kind == "contracts":
        path = d / "contracts.csv"
        # ⚠️ 两个东西必须分开：
        #   db       = **本库**自己的行，最终整表写回的就是它（写成整池会把别的库的行复制进来）
        #   exist_ids= **本库**范围的主键。
        # 2026-11-03 用户口径：「表格啥样导入啥样」—— 原来要求整池唯一，三个 sheet 各自
        # 从 P0001 开始编号，第二个库导进来全撞号 → 静默改成 P0017-2、P0017-3（一次改了 528 条）。
        # 现在编号只在本库内唯一，不同库允许同号：编号和你 Excel 完全一致。
        db = _read_csv_dicts(path)
        exist_ids = {r.get("contract_id", "") for r in db}

        # 动态列（2026-10-20）：表头里未映射到标准列的列 → 注册为真实台账列（只增不减）。
        # 每个池各有自己的动态列注册表（d/_ext_cols.json），互不串列。
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        mapped_idxs = {idx for idx, _std in cols}
        ext_specs = _ext_cols_from_header("contracts", header_row, mapped_idxs, d)
        _register_ext_cols("contracts", ext_specs, d)
        ext_keys = _ext_col_keys("contracts", d)      # 含本次 + 历史全部动态列
        # 2026-10-26：表头声明的金额单位（「合同额（万元）」→ 万元）。
        # 必须在取值前抓住 —— `_hkey` 会把括号附注剥掉，抓晚了单位信息就永久丢失，
        # 值会被当「元」写进台账（差 1 万倍，比留空更难发现）。
        # 同一标准列多列命中时取首个（与 `_map_columns` 的取舍一致）。
        _col_units: dict[str, str] = {}
        for _uidx, _ustd in cols:
            _u = _header_unit(_cell(header_row, _uidx))
            if _u and _ustd not in _col_units:
                _col_units[_ustd] = _u
        # 🚨 2026-10-23 用户口径（逐字）：「表格池里面的列全都删了不要有保留！一切以我导入的为主！」
        # 写盘表头 = 内部主键 `contract_id` + **本次/历史导入映射到的标准列** + 动态列。
        # 原来用 `merge_ledger_header(L.CONTRACT_COLS, ...)` 会把 30 个标准列全补回去，
        # 于是用户表里没有的列（项目类型/片区/责任人/两个回款率/开票笔数…）也凭空出现，
        # 台账列数永远对不上他自己的表。现在只保留真正被映射到的列。
        _hist_std = set(_load_header_map(d).keys())
        _keep_std = ["contract_id"] + [
            c for c in L.CONTRACT_COLS
            if c != "contract_id" and (c in stds or c in _hist_std)
        ]
        write_header = _keep_std + list(ext_keys)

        # 项目名称（去空白归一化）→ 台账行下标。匹配真源是「名字」而不是编号，理由见函数 docstring。
        def _nname(s: str) -> str:
            return re.sub(r"\s+", "", str(s or ""))

        # 纯追加导入（2026-10-20 用户口径）：不查同名、不整行刷新、不拦截歧义、不跳过 ——
        # 每一行都新建一条；重新导入相同数据会再建一条（编号冲突自动顺延）。
        parsed: list[tuple[int, dict]] = []
        # 动态列：源表列序 idx → 台账动态列 key（供逐行取值，值原样、未填即空）
        ext_idx2key = {sp["idx"]: sp["key"] for sp in ext_specs}
        for i, raw in enumerate(rows[hidx + 1:], start=hidx + 2):     # 行号与源文件一致
            row = {std: _nullblank(_cell(raw, idx), std) for idx, std in cols}
            for idx, key in ext_idx2key.items():       # 动态列原样取（含空白 → 空串）
                row[key] = _nullblank(_cell(raw, idx), key)
            # 2026-10-22 用户口径：「我数据都是有的瞎跳过」——**判空必须看源行原文**，
            # 不能只看"映射后的行"。原实现用 `any(row.values())`，一旦某些列没映射到台账
            # 字段（多工作表表头不一致 / 序号是公式 / 合并单元格），整行就被判成"整行全空"
            # 静默丢掉（实测「監理 197-200 行」「庫 40/48/49/50 行」全部被这样跳过）。
            raw_has = any(str(c).strip() for c in (raw or []) if c is not None)
            if not raw_has:
                _skip(res, i, row, "整行全空（源表该行所有单元格都是空的）")
                continue
            # 2026-10-26：重复表头行（多页拼接/分段导出）不是数据，跳过并说明。
            if _is_repeated_header(raw):
                _skip(res, i, row, "这一行是重复出现的表头（整行都是列名），不是数据")
                continue
            if not any(row.values()):
                # 源行有内容、但一个字段都没映射上 → **照常导入**（留空待补），绝不静默丢弃
                res["errors"].append(
                    f"第{i}行：源行有内容但没有任何列映射到台账字段，已按空行导入，请核对表头")
            # 跳过汇总行（小计/合计/总计）与无身份填充行 —— 它们是源表分类汇总/凑行高，
            # 不是项目（2026-10-20 事故：`小计` 汇总行被误导入成 CY-R0020）。
            why = _summary_reason(row)
            if why:
                _skip(res, i, row, why)
                continue
            if _is_filler_row(row):
                _skip(res, i, row,
                      "项目名称与合同编号都为空、金额全为 0"
                      "（序号只是行号，不算身份），判定为空白填充行")
                continue
            # 2026-10-23：片区占位写法（`/` 等）归一成空；不在固定 8 项里的**原样保留 + 提示**
            # （不静默改写用户数据，但要让他知道权限判断会因此失效）。
            # 2026-10-26：挪到**所有"跳过"判断之后** —— 否则重复表头行会先刷一条
            # 「片区「所属片区」不在固定选项」的误导性错误（实测：C5 用例）。
            # 2026-11-21：company_id 归属**无条件写**（原来包在 `if "zone" in row` 里，
            # 源表不带片区列的行 company_id 落空 → 空归属行对所有企业可见）。
            row["company_id"] = _imp_cid       # 企业归属
            if "zone" in row:
                # 2026-11-23：片区改为动态字典，导入的每个非空值都自动成为一个片区
                # （设置页的片区列表就是从这里算出来的），所以**不再有"不在固定选项"告警**。
                # 长度超限仍然拦：超过 32 字基本是选错列（把整段文字塞进片区栏）。
                _z0 = row["zone"]
                row["zone"] = L.normalize_zone(_z0)
                if len(row["zone"]) > 32:
                    res["errors"].append(
                        f"第{i}行：片区「{_z0}」超过 32 字，已置为无片区，请核对是否选错列")
                    row["zone"] = ""
            parsed.append((i, row))

        # 本表带「已回款金额」时视为「合同 + 收款」一体表：逐行顺带建/同步一个应收节点
        # 2026-10-23 用户口径：「手动导入的时候不是和表格一样默认一个节点？」
        # → **每行都建一个「合同款」节点**，不再要求源表必须带「已回款金额」列。
        #   金额取合同金额 amount；已收取取 paid_amount（源表没这列 → 0）。
        #   原来 `make_nodes = "paid_amount" in stds` 导致不带已回款列的表导入后「无节点」。
        make_nodes = True
        nodes = _read_csv_dicts(d / "receivables.csv") if make_nodes else []
        exist_node_ids = {r.get("node_id", "") for r in nodes}
        nodes_added = 0

        for i, row in parsed:
            pname = row.get("name", "")
            nn = _nname(pname)
            if not pname:
                # 2026-10-20 用户口径：项目名称为空也照常导入，name 留空（一律新建）。
                res["errors"].append(f"第{i}行：项目名称为空，已导入（项目名留空，请后续人工补齐）")

            # ---------------- 纯追加：每一行都新建（2026-10-20 用户口径） ----------------
            # 不再做「同名整行刷新 / 歧义跳过 / 编号已存在跳过」——重复导入就再建一条。
            if not row.get("counterparty") and "counterparty" in stds:
                res["errors"].append(f"第{i}行：{pname[:20]} 甲方全称为空（源表有该列但本行未填），已留空导入")
            cid, _raw_cid = _imp_alloc_contract_cid(row, db, exist_ids, res, i)
            amt, _amt_raw = _imp_parse_amount(row, _col_units, res, i, cid)
            # 签订日期：按可得精度记录（完整→YYYY-MM-DD、到月→YYYY-MM、到年→YYYY）。
            # 源表写「无」/留空 → 留空且不提示；写了个非日期文本 → 留空并提示（不再拦截）。
            # 2026-11-21：这类文字按「提示」而不是「错误」算（与其余日期列同口径），
            # 原文进 sign_date_raw —— 界面显示「待定」，不再是一片空白。
            sign_raw = str(row.get("sign_date", "") or "").strip()
            sign_s = _date_norm(sign_raw)
            if sign_raw and not sign_s:
                res["warns"].append(
                    f"第{i}行：{cid} 的「签订日期」源表写的是「{sign_raw}」，"
                    f"系统留空（原样显示，不参与联动）")
            new_row = {k: "" for k in L.CONTRACT_COLS}
            new_row.update({k: v for k, v in row.items() if k in L.CONTRACT_COLS and v})
            # 动态列（2026-10-20）：未填即空、原样写入（值不进标准列归一化）。
            for k in ext_keys:
                new_row[k] = str(row.get(k, "") or "")
            new_row["contract_id"] = cid
            # 2026-11-12 用户死律「表什么样导入就什么样」：内部键可能带 -2 后缀，
            # 但界面显示的编号必须与源表一致 → 原编号单独存一列。
            new_row["contract_no"] = _raw_cid or cid
            new_row["amount"] = f"{amt:.2f}" if amt is not None else ""
            # 2026-11-21：金额格是文字时，数值列留空、原文进 amount_raw →
            # 读出来走「数值 or 原文」回落，界面显示「待定」并标黄（不参与合计）。
            new_row["amount_raw"] = _amt_raw
            new_row["sign_date"] = sign_s
            if sign_raw and not sign_s:
                new_row["sign_date_raw"] = sign_raw
            _imp_normalize_contract_row(new_row, res, i, cid, _col_units)
            # 空列补默认值（setdefault 对已存在的空串无效，须显式回填）
            new_row["cp_type"] = new_row["cp_type"] or "ORGAN"
            new_row["dispute_clause"] = new_row["dispute_clause"] or "LITIGATION"
            new_row["status"] = new_row["status"] or "ACTIVE"
            db.append(new_row)
            exist_ids.add(cid)
            res["imported"] += 1
            # 一体表：合同金额 = 应收节点金额，已回款金额 = 节点已付 → 未收款自动可算
            if make_nodes:
                # 2026-11-16：节点编号统一为 `{合同编号}-01`，**不再按全局判重顺延**。
                # 唯一键是 (contract_ref, node_id) —— 同编号的两份合同各自有 `-01` 互不冲突；
                # 写入后由 `_normalize_node_ids()` 补上 `#{合同id}` 变成 `009#12-01`，
                # 保证全局可辨（旧逻辑在这里顺延成 -02，纯属按全局判重导致的假冲突）。
                nid = f"{cid}-01"
                if nid not in exist_node_ids:
                    nodes.append(_imp_make_contract_node(
                        row, new_row, cid, nid, amt, _col_units, today, res, i,
                        len(db) - 1))
                    exist_node_ids.add(nid)
                    nodes_added += 1
        repo.write_csv(path, write_header, db)
        # 2026-11-13：把刚写出的合同自增 id 回填到对应节点（对应上面 `_owner_idx`）。
        # 存储层 `_write_nodes` 有 contract_ref 就按它精确定位，没有才退回按编号取第一条。
        # 旧节点行没有 `_owner_idx`，pop 得到 None，原样跳过。
        # 2026-11-14：顺手把 `_opening`（源表已回款）摘出来 —— 它是"待落成期初明细"的金额，
        # 必须 pop 掉，否则会被当成动态列写进 node.extra。
        openings: list[dict] = []
        for node_row in nodes:
            owner_index = node_row.pop("_owner_idx", None)
            opening_amount = node_row.pop("_opening", "")
            contract_ref = ""
            if owner_index is not None and 0 <= owner_index < len(db):
                contract_ref = str(db[owner_index].get("id") or "").strip()
                if contract_ref:
                    node_row["contract_ref"] = contract_ref
            if opening_amount and contract_ref:
                openings.append({"contract_ref": contract_ref,
                                 "node_id": node_row.get("node_id", ""),
                                 "amount": opening_amount})
        # 表头快照：记下本次实际映射到的表头 → 「新增登记 / 台账修改」卡按它决定露哪几栏
        # （用户口径「导入多少表头露多少表头」）。多工作表导入会反复调，内容一致即跳过写盘。
        # 2026-10-23：快照**按池各存一份**（`d` 就是本次导入的目标池目录），
        # 原来全局一份，两池导入不同表会互相覆盖。
        # 2026-11-23：本函数返回的告警（同名列 / 历史列序重复 / 写库失败）必须往上传，
        # 否则用户只会看到"列名莫名其妙不对"而没有任何线索。
        for _w in _save_header_map(cols, rows[hidx] if 0 <= hidx < len(rows) else [],
                                   source, d=d):
            res["warns"].append(_w)
        if make_nodes:                                # 写回应收节点（节点表可能本来为空）
            repo.write_csv(d / "receivables.csv",
                               L.merge_ledger_header(L.RECEIVABLE_COLS,
                                                     d / "receivables.csv"), nodes)
            res["nodes"] = nodes_added
            # 2026-11-14：源表的「已回款金额」→ 期初收款明细（走统一收款入口，不是直插 SQL）。
            if openings:
                opening_count = _record_opening_payments(openings)
                if opening_count:
                    res["opening_payments"] = opening_count
            # 合同级已收改为**由节点推导**（同一套 `_recalc_contract_money`），
            # 不再停留在"抄源表那个数"。没有期初明细的合同数值不变。
            _sync_contract_money_bulk(d)
            # 2026-11-16：合同已落库、id 已生成 → 把节点编号补成 `{编号}#{id}-{序号}`，
            # 同编号的两份合同不再同名（收款明细里的 node_id 一并同步）。
            _normalize_node_ids()
    else:                                                              # receivables
        path = d / "receivables.csv"
        db = _read_csv_dicts(path)
        exist_ids = {r.get("node_id", "") for r in db}
        known_contracts = {c.contract_id for c in L.load_ledger(d).contracts}
        # 动态列（2026-10-20）：表头未映射列注册为真实列（只增不减），逐行原样取、未填即空。
        header_row = rows[hidx] if 0 <= hidx < len(rows) else []
        mapped_idxs = {idx for idx, _std in cols}
        ext_specs = _ext_cols_from_header("receivables", header_row, mapped_idxs, d)
        _register_ext_cols("receivables", ext_specs, d)
        ext_keys = _ext_col_keys("receivables", d)
        write_header = L.merge_ledger_header(L.RECEIVABLE_COLS, path, ext_keys)
        ext_idx2key = {sp["idx"]: sp["key"] for sp in ext_specs}
        # 同 contracts 分支：抓表头声明的金额单位，供取值时换算。
        _col_units: dict[str, str] = {}
        for _uidx, _ustd in cols:
            _u = _header_unit(_cell(header_row, _uidx))
            if _u and _ustd not in _col_units:
                _col_units[_ustd] = _u
        for i, raw in enumerate(rows[hidx + 1:], start=hidx + 2):
            row = {std: _nullblank(_cell(raw, idx), std) for idx, std in cols}
            for idx, key in ext_idx2key.items():
                row[key] = _nullblank(_cell(raw, idx), key)
            if not any(row.values()):
                _skip(res, i, row, "整行全空")
                continue
            if _is_repeated_header(raw):
                _skip(res, i, row, "这一行是重复出现的表头（整行都是列名），不是数据")
                continue
            why = _summary_reason(row, ("node_id", "desc", "contract_id"))
            if why:                              # 节点表里的「合计」行同样不是节点
                _skip(res, i, row, why)
                continue
            nid = row.get("node_id", "")
            cid = row.get("contract_id", "")
            # 2026-10-20 纯追加口径：编号为空不再跳过，兜底生成；撞号顺延；合同未登记照常进。
            if not cid:
                res["errors"].append(f"第{i}行：合同编号为空，节点已导入（合同编号留空，请后续人工补齐）")
            if not nid:
                nid = _next_node_id(cid or "无合同", db)
                res["errors"].append(f"第{i}行：节点编号为空，已自动分配 {nid}")
            if nid in exist_ids:                     # 节点撞号 → 顺延，绝不跳过
                new_nid = _dedup_node_id(nid, exist_ids)
                res["errors"].append(f"第{i}行：节点编号 {nid} 已存在 → 改用 {new_nid}")
                nid = new_nid
            if cid and cid not in known_contracts:
                res["errors"].append(f"第{i}行：{nid} 所属合同 {cid} 未登记，已照常导入（请后续先补合同）")
            # 金额/日期异常不再拦截：解析失败按 0 / 留空进入。
            try:
                amt = Decimal(_num_norm(row.get("amount"),
                                        _col_units.get("amount", "")) or "0")
            except Exception:
                res["errors"].append(f"第{i}行：{nid} 金额格式错误，按 0 导入")
                amt = Decimal("0")
            # 负数与超长留空（口径同 contracts 分支）。
            if amt is not None and amt < 0:
                res["errors"].append(f"第{i}行：{nid} 金额为负数（{amt}），已留空，请回源表核对")
                amt = None
            elif amt is not None and abs(amt) > _AMOUNT_MAX_ABS:
                res["errors"].append(f"第{i}行：{nid} 金额超出可表示范围（{amt}），已留空，请回源表核对")
                amt = None
            due_raw = str(row.get("due_date", "") or "").strip()
            due_s = _date_norm(due_raw)
            due = L.parse_date(due_s) if due_s else None
            if due_raw and not due:
                res["errors"].append(
                    f"第{i}行：{nid} 的「应付日」无法识别为日期（原值「{due_raw}」），已留空，请回源表核对")
            try:
                paid = Decimal(_num_norm(row.get("paid_amount"),
                                         _col_units.get("paid_amount", "")) or "0")
            except Exception:
                res["errors"].append(f"第{i}行：{nid} 已付金额格式错误，按 0 导入")
                paid = Decimal("0")
            # 金额被留空（负数/超长）时，状态推导仍要一个数字 → 按 0 参与计算，但落库留空。
            status = L.derive_node_status(due, (amt if amt is not None else Decimal("0")),
                                          paid, today)
            new_node = {"node_id": nid, "contract_id": cid,
                        "desc": row.get("desc", ""),
                        "amount": (f"{amt:.2f}" if amt is not None else ""),
                        "due_date": due.isoformat() if due else "",
                        "invoice_no": row.get("invoice_no", ""),
                        "request_date": "", "status": status,
                        "paid_amount": f"{paid:.2f}"}
            for k in ext_keys:                     # 动态列：未填即空
                new_node[k] = str(row.get(k, "") or "")
            db.append(new_node)
            exist_ids.add(nid)
            res["imported"] += 1
        repo.write_csv(path, write_header, db)
    res["errors"] = res["errors"][:_MAX_ERRORS]
    res["ok"] = True
    return res


def _decode_upload(data: dict) -> tuple[list[tuple[str, list[list[str]]]], str, list[tuple[str, int]]]:
    """把上传内容（base64 文件 或 粘贴文本）解析成 [(表名, rows), ...] + 来源说明。

    仅本机解析：文件内容不写入磁盘、不发往任何外部服务。
    """
    from table_io import decode_text, html_table_rows, sniff_format, text_rows, xlsx_sheets
    b64 = str(data.get("file_b64") or "").strip()
    fname = str(data.get("file_name") or "").strip()
    if not b64:
        text = str(data.get("csv", "") or "").lstrip("\ufeff")
        if not text.strip():
            raise ValueError("内容为空：请选择文件或粘贴含表头的文本")
        return [("粘贴文本", text_rows(text))], "粘贴文本", []
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        raise ValueError(f"文件内容解码失败：{e}") from e
    fmt = sniff_format(raw, fname)
    if fmt == "empty":
        raise ValueError("文件内容为空")
    if fmt == "xls":
        raise ValueError("旧版 .xls 二进制格式不受支持：请在 Excel 中「另存为」.xlsx 或 CSV(UTF-8) 后重试")
    if fmt == "xlsb":
        raise ValueError(".xlsb 格式不受支持：请另存为 .xlsx 或 CSV 后重试")
    if fmt == "ooxml":
        try:
            from table_io import xlsx_hidden_sheets
            sheets = xlsx_sheets(raw)              # 默认只读可见页
            hidden = xlsx_hidden_sheets(raw)
        except Exception as e:
            raise ValueError(f"Excel 解析失败（{type(e).__name__}: {e}）") from e
        note = f"Excel 工作簿（导入 {len(sheets)} 个可见工作表）"
        if hidden:
            note += ("；另有 " + str(len(hidden)) + " 个隐藏工作表未导入："
                     + "、".join(n for n, _ in hidden))
        return [(nm, rws) for nm, rws in sheets], note, hidden
    if fmt == "html":
        return [(fname or "网页表格", html_table_rows(raw))], "HTML 表格（伪 xls）", []
    if fmt == "text":
        text, enc = decode_text(raw)
        return [(fname or "文本表格", text_rows(text))], f"文本表格（{enc} 编码）", []
    raise ValueError("无法识别的文件格式：支持 .xlsx/.xlsm/.csv/.txt/.tsv；"
                     ".xls 请在 Excel 中另存为 .xlsx 或 CSV 后重试")


def api_import(data: dict) -> dict:
    """一键导入本地表格数据（v1.1.1 多格式）。

    输入（二选一）：
      {file_b64, file_name, kind}：前端读取的文件（base64），服务端本机解析 ——
        支持 .xlsx/.xlsm（多工作表逐表自动识别类型）、.csv/.txt/.tsv
        （UTF-8/GBK 自动解码 + 分隔符嗅探）、HTML 伪 .xls；
      {csv, kind}：直接粘贴的文本（含表头行）。
      {pool}：可选，`ledger`（润达池，默认）/ `main`（晨越池）—— 两个池对等，导入时选择进哪个。
    规则：
      - 表头支持中文别名与单位后缀（如「合同金额（元）」）自动映射到台账标准列；
      - 表头行自动定位（容忍 Excel 顶部标题行/空行）；
      - **纯追加导入**（不覆盖、不拦截、不跳过）：每一行都新建一条；重新导入相同数据会再建一条
        （编号冲突自动顺延）；字段异常（金额/日期格式错、编号/名称空）一律照常进入，
        异常字段按 0 / 留空处理；仅整行全空才跳过；
      - 日期兼容 Excel 日期序列号与 yyyy-mm-dd 文本；
      - 新合同直接写入台账主档（**不建证据专卷目录**：2026-10-15 用户口径，原件现实管理）。
    """
    # 2026-10-23：导入会批量新建合同/节点，等于越权插入他人数据 → 仅超管/经营部可用
    _me = auth.get_request_user()
    if _me and _me.get("role") not in U.SEE_ALL_ROLES:
        return {"ok": False, "error": "只有超级管理员或经营部可以导入数据"}
    _ensure_ledger_files()
    _raw_pool = str(data.get("pool") or "").strip()
    pool = _norm_pool(_raw_pool)
    if _raw_pool and pool not in {p["key"] for p in _pools_for(_current_company_id())}:
        return {"ok": False, "error": f"池不存在：{_raw_pool}"}
    if pool == "main":
        _ensure_pool_files()
    kind = str(data.get("kind") or "auto")
    try:
        tables, source, hidden_sheets = _decode_upload(data)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"导入失败（{type(e).__name__}: {e}）"}

    result = {"ok": True, "kind": kind, "imported": 0, "updated": 0, "skipped": 0, "nodes": 0,
              "errors": [], "warns": [], "source": source, "sheets": [], "skips": [],
              # 2026-11-02：被隐藏、因此**没有导入**的工作表 —— 前端要显式提示，
              # 否则用户以为"整份文件都导了"，实际只导了可见页（或反之）。
              "skipped_hidden": [{"name": n, "rows": c} for n, c in hidden_sheets]}
    if hidden_sheets:
        result["errors"].append(
            "已跳过 " + str(len(hidden_sheets)) + " 个隐藏工作表："
            + "、".join(f"{n}（{c} 行）" for n, c in hidden_sheets)
            + "。它们在你文件里是隐藏状态，Excel 底部看不到；如果确实要导，请先在 Excel 里取消隐藏再导入。")
    # 快照里记的「来源」优先用文件名（`source` 只是格式描述，如「Excel 工作簿（9 个工作表）」）
    map_source = str(data.get("file_name") or source or "")
    # 2026-11-20：确认页传回的列映射（按工作表名索引）。没传 = 走自动识别（老行为不变）。
    _mapping = data.get("mapping")
    if not isinstance(_mapping, dict):
        _mapping = {}
    _imp_cid = str(data.get("company_id") or "").strip() or _current_company_id()
    kinds: list[str] = []
    multi = len(tables) > 1
    for label, rows in tables:
        if not rows or not any(any(str(c or "").strip() for c in r) for r in rows):
            result["sheets"].append({"name": label, "kind": "", "imported": 0, "updated": 0,
                                     "skipped": 0, "nodes": 0, "error": "空工作表，已跳过"})
            continue
        # 2026-11-19 用户口径：「池就池，不用分库了，一个表一个池」。
        # 2026-11-27：库彻底下线，`_import_table` 的 lib 参数保留但不起作用，直接传空串。
        one = _import_table(rows, kind, map_source, pool, "",
                            company_id=_imp_cid,
                            override=(_mapping.get(label) if isinstance(_mapping.get(label), dict) else None))
        item = {"name": label, "kind": one.get("kind", ""),
                "imported": one["imported"], "updated": one.get("updated", 0),
                "skipped": one["skipped"], "nodes": one.get("nodes", 0),
                "error": one.get("error", ""), "skips": one.get("skips", []),
                # ⚠️ 不要在这里再放 errors/warns —— 下面循环已把它们并入总表，
                # 前端会同时读总表和工作表，两份都带就重复显示（2026-11-17 实测 8 条变 16 条）。
                }
        result["sheets"].append(item)
        if one.get("error"):
            result["errors"].append(f"[{label}] {one['error']}")
            continue
        result["imported"] += one["imported"]
        result["updated"] += one.get("updated", 0)
        result["skipped"] += one["skipped"]
        result["nodes"] += one.get("nodes", 0)
        for s in item["skips"]:                  # 跳过明细：带上工作表名，便于回源表核对
            result["skips"].append(dict(s, sheet=label if multi else ""))
        if one.get("kind"):
            kinds.append(one["kind"])
        for e in one["errors"]:
            result["errors"].append(f"[{label}] {e}" if multi else e)
        # 2026-11-17：warns（导入值与源表不一致，如金额是文字）要与 errors 一起往上传，
        # 否则前端永远收不到 —— 之前只合并了 errors，黄色提醒整批丢失。
        for w in one.get("warns", []):
            result["warns"].append(f"[{label}] {w}" if multi else w)
        # 2026-11-13：列长截断警告（写库时由 repo_db 收集）。不提示的话，用户会以为
        # 导进去的就是源表原样，而实际上某列被按表宽截短了。
        try:
            import repo_db as _rdb
            for _w in _rdb.CLIP_WARNINGS:
                result["errors"].append(f"[{label}] {_w}" if multi else _w)
        except Exception:
            pass

    done = [s for s in result["sheets"] if not s.get("error")]
    if not done:
        return {"ok": False, "error": result["errors"][0] if result["errors"]
                else "未导入任何数据（文件为空或表头无法识别）", "sheets": result["sheets"]}
    uniq = sorted(set(kinds))
    result["kind"] = uniq[0] if len(uniq) == 1 else "mixed"
    # ⚠️ 判据：纯追加模式下只要 import 了行就算成功；只有「没有任何表导入行」才判失败。
    if result["imported"] == 0 and result["skipped"] == 0 and result["updated"] == 0:
        result["ok"] = False
        result["error"] = "未导入任何数据：请检查表头与必填字段"
    # 2026-11-20：记住这次确认的列映射（用户勾了「记住」才写）。写记忆失败不影响导入结果，
    # 但要在 warns 里说一声 —— 静默失败会让用户以为下次能自动识别，实际每次都要手点。
    if data.get("remember"):
        try:
            _n = _remember_mapping(data, pool, _imp_cid)
            result["remembered"] = _n
        except Exception as _e:
            result["warns"].append(f"列映射没能记住（不影响本次导入）：{type(_e).__name__}: {_e}")
    result["errors"] = result["errors"][:_MAX_ERRORS]
    return result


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


def _ext_cols_live(table: str, ledger_dir: Path) -> list[dict]:
    """**该池表里真实存在**的动态列（注册表 ∩ CSV 表头）。

    注册表 `_ext_cols.json` 是只增不减的持久 schema：历史上导入别的表（各片区表 /
    表头写法略异的表）时登记过、但本池 CSV 里并没有这一列的 key（实证：润达池注册了
    36 个动态列 x1–x36，`contracts.csv` 表头只有 x1–x31），若原样透给前端，表格上会
    凭空多出 5 个永远空白的「自动生成表头」（用户 2026-10-21 指出）。
    """
    head = set(L._csv_header(Path(ledger_dir) / f"{table}.csv"))
    items = L.ext_cols_of(table, ledger_dir)
    return [it for it in items if not head or it["key"] in head]


def _ledger_columns_all(pool_dir: Path) -> list[dict]:
    """整池的展示列。

    2026-11-27：原来是「池根 + 各库的列取并集」（同名只留一份）。库下线后池只有一份列，
    直接等价于 `_ledger_columns(pool_dir)` —— 保留函数名是因为十几个调用点都叫它，
    而且它的语义（"整池的列"）依然成立。
    """
    return _ledger_columns(pool_dir)


def _ledger_columns(d) -> list[dict]:
    """台账表格的展示列 —— **完全按本池源表表头**（2026-10-23 用户口径）。

    「表格池里面的列全都删了不要有保留！一切以我导入的为主！」
    返回 `[{label, key, std}]`，按源表列序：
      · `label` = 源表表头原文（页面就显示这个）
      · `key`   = 取值键：映射到标准列就用标准列名，否则用动态列 key（x1/x2…）
      · `std`   = 非空表示这是标准列（值在行对象顶层），空表示动态列（值在 `extra` 里）
    源表快照为空（没导入过）→ 返回 []，前端退回原渲染。
    """
    out, seen = [], set()
    try:
        raw = _load_raw_headers(d)
        ext = {re.sub(r"\s+", "", str(it.get("label") or it["key"])): it["key"]
               for it in _ext_cols_live("contracts", d)}
    except Exception:
        return []
    for r in sorted(raw, key=lambda x: int(x.get("idx") or 0)):
        lbl = str(r.get("raw") or "").strip()
        std = str(r.get("std") or "").strip()
        if not lbl:
            continue
        key = std or ext.get(re.sub(r"\s+", "", lbl))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"label": lbl, "key": key, "std": std})
    return out


def api_contract_nos() -> dict:
    """GET /api/contract_nos —— 内部键 → 源表原编号的映射（界面显示用）。

    2026-11-12：导入时重复编号会在内部键加 -2 后缀，但用户口径「表什么样导入就什么样」，
    界面必须显示原编号。前端加载合同后拉一次这个映射即可。
    """
    try:
        import repo_db
        rows = repo_db.db.rows("SELECT contract_id, contract_no FROM contract")
        # 2026-11-20：原来**不做权限过滤** —— 片区/项目负责人请求时，整份映射里含别片区、
        # 别企业的合同编号，被 leak_guard 在出口拦成 500，台账「档案编号」列拿不到映射。
        # 这里本来就是「按编号比对」的场景，用 _visible_cids()（与出口判据同源，不会互相打架）。
        _vis = _visible_cids()
        if _vis is not None:
            rows = [r for r in rows if str(r.get("contract_id") or "") in _vis]
        return {"ok": True,
                # 2026-11-27：没有源表原编号（手动登记）时，map 值原来直接回内部键
                # 内部键 `CY-0001` → 界面一律显示成 CY-0001，用户报「应该是 001 而不是 cy001」。
                # 这里改成回**显示编号**；有源表原编号的一律原样（源表什么样就什么样）。
                "map": {str(r["contract_id"]): (r.get("contract_no") or disp_contract_no(r["contract_id"]))
                        for r in rows}}
    except Exception as e:
        return {"ok": False, "error": str(e), "map": {}}


def _picker_row(b: dict) -> dict:
    """选择器（下拉框）专用的精简行 —— 2026-11-26。

    **字段全部取自 `contract_brief`，一个字都不另算**：这里只是少传，不是另一套口径。
    为什么要：全量 brief 实测 2,183 字节/份（500 份 1.07MB），5,000 份就是 10.7MB，
    而下拉框只用得上编号 / 名称 / 业主 / 未付 / 状态这 5 个。
    """
    return {"id": b.get("id"),
            "contract_id": b.get("contract_id"),
            "name": b.get("name"),
            "counterparty": b.get("counterparty"),
            "unpaid": b.get("unpaid"),
            "overdue_status": b.get("overdue_status"),
            # 天数只用于徽标显示（"逾期 1285天"），**不参与筛选**；留着是为了下拉里信息不回退
            "overdue_days_new": b.get("overdue_days_new")}


def _api_contracts(q: dict | None = None) -> dict:
    # 2026-11-19：显式带 pool 时转给通用实现。
    # 原来这个接口**根本不看 pool 参数**，`?pool=main` 也会返回金泽池的 250 条 ——
    # 不报错、只是数错了。晨越池目前走 /api/rm_contracts 才没暴露，属定时炸弹。
    if str((q or {}).get("pool") or "").strip():
        return api_pool_contracts_any(q)
    # 🚨 2026-11-06 修复（测试报告 P0-2）：这个接口原来**完全没做权限过滤** ——
    # 任何登录账号（含片区经理）都能拿到全部 261 条合同。
    # 现在两道闸：① 润达池只对超管/经营部/领导开放；② 非全可见身份再按片区做行过滤。
    _deny = _ledger_denied()
    if _deny:
        return _deny
    _vis = _visible_cids()          # None = 全可见，不过滤
    # 2026-11-26：`fields=picker` —— 下拉框只要 5 个字段，返回体积降到约 1/14。
    # 默认行为不变（不带该参数时仍是全量 brief），老前端与脚本不受影响。
    _want_picker = str((q or {}).get("fields") or "").strip() == "picker"
    # 2026-11-27：删掉「选了库就只读那个库」的分支 —— 库已下线，池就是全部。
    cfg, led = _load_all()
    today = date.today()
    # ---------- 2026-11-20：可选分页（不传 page 时行为与以前完全一致） ----------
    # 为什么加：全量返回 250 条已经是 339KB，1 万条约 13MB，前端还要全渲染。
    # 只在**显式传 page** 时生效，老前端/老脚本不受影响；前端用「滚到底自动加载」，
    # 用户看不到页码，只看到一张连续的长表。
    _q = q or {}
    try:
        _page = int(str(_q.get("page") or "0"))
    except Exception:
        _page = 0
    if _page > 0:
        try:
            _limit = max(20, min(int(str(_q.get("limit") or "100")), 500))
        except Exception:
            _limit = 100
        _kw = str(_q.get("q") or "").strip().lower()
        _zone = str(_q.get("zone") or "").strip()
        _prog = str(_q.get("progress") or "").strip()
        _sort = str(_q.get("sort") or "").strip()
        _desc = str(_q.get("desc") or "").strip() in ("1", "true", "yes")
        _rows = [c for c in led.contracts if _vis is None or c.contract_id in _vis]
        if _kw:                      # 编号 / 名称 / 业主，与前端搜索同一口径
            _rows = [c for c in _rows
                     if _kw in str(c.contract_id or "").lower()
                     or _kw in str(c.name or "").lower()
                     or _kw in str(c.counterparty or "").lower()]
        if _zone:
            _rows = [c for c in _rows if str(getattr(c, "zone", "") or "").strip() == _zone]
        if _prog:
            _rows = [c for c in _rows
                     if _prog == str(getattr(c, "progress", "") or "").strip()
                     or _prog == L.classify_progress(getattr(c, "progress", ""))]
        # 排序白名单：只允许这几列，避免注入与无索引排序
        _keyf = {
            "contract_id": lambda c: str(c.contract_id or ""),
            "name": lambda c: str(c.name or ""),
            "amount": lambda c: _dec_or_zero(getattr(c, "amount", "")),
            "paid": lambda c: _dec_or_zero(getattr(c, "paid_amount", "")),
            "sign_date": lambda c: (getattr(c, "sign_date", None) or date.min),
            "seq": lambda c: _row_sort_key(c),
        }.get(_sort)
        if _keyf:
            # ⚠️ 必须带 id 兜底：同金额/同日期的行若不排序确定，翻页会重复或漏
            _rows = sorted(_rows, key=lambda c: (_keyf(c), int(getattr(c, "id", 0) or 0)),
                           reverse=_desc)
        else:
            _rows = sorted(_rows, key=_row_sort_key)
        _total = len(_rows)
        _start = (_page - 1) * _limit
        _page_rows = _rows[_start:_start + _limit]
        return {"contracts": [contract_brief(led, cfg, c, today) for c in _page_rows],
                "total": _total, "page": _page, "limit": _limit,
                "pages": (max(1, (_total + _limit - 1) // _limit) if _total else 0),
                # 分页时也给筛选选项来源，否则前端下拉只剩当前页的取值
                "facets": {"zones": sorted({str(getattr(c, "zone", "") or "").strip()
                                            for c in led.contracts
                                            if str(getattr(c, "zone", "") or "").strip()}),
                           "progress": sorted({str(getattr(c, "progress", "") or "").strip()
                                               for c in led.contracts
                                               if str(getattr(c, "progress", "") or "").strip()})},
                "extra_cols": _ext_cols_live("contracts", L.LEDGER_DIR),
                "columns": _ledger_columns_all(L.LEDGER_DIR)}
    _final_briefs = [contract_brief(led, cfg, c, today)
                     for c in sorted(led.contracts, key=_row_sort_key)
                     if _vis is None or c.contract_id in _vis]
    return {"contracts": ([_picker_row(b) for b in _final_briefs] if _want_picker else _final_briefs),
            # 动态列元信息（2026-10-20）：[{key,label,col_index}]，前端据此自动扩容展示/筛选/填充表
            # 2026-10-21：只给**本池表里真实存在**的动态列（注册表里的幽灵列不再下发）
            "extra_cols": _ext_cols_live("contracts", L.LEDGER_DIR),
            # 2026-10-23：表格展示列 = 本池源表表头（用户口径「一切以我导入的为主」）
            "columns": _ledger_columns_all(L.LEDGER_DIR)}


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
