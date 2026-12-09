# -*- coding: utf-8 -*-
"""AI 问答（2026-12-03 第 2 步·第七批：从 server.py 按**职责**拆出）

这个模块只回答一个问题：**「一句话问题 → 一段回答」**。
它不负责台账规则，也不负责权限判定 —— 台账只作为**只读输入**。

包含：
    api_chat               问答入口（降级策略、上下文裁剪、越权裁剪）
    _chat_ledger_stats     把台账压成模型能读的统计（>800 份降级为汇总 + Top100）
    ds_chat / wb_chat      两个通道（DeepSeek / WorkBuddy 连接器）
    _ds_post / _ds_read / _ds_http_error_text / _ds_max_tokens  HTTP 细节与错误翻译
    ds_ping / wb_ping / wb_probe_status / api_providers        通道可用性诊断
    audit_log              每次调用的审计（谁、哪个通道、多少 token、什么结果）
    _detect_contract_ids   从提问里认合同编号（「CZ-2020-003 欠多少」）
    _strip_tool_leak       去掉模型把工具调用标记原样吐出来的残渣

口径（别改）：
  · `thinking` 关闭 + max_tokens 8192；
  · 报数一律用 `overdue_status == "逾期"`，不用 `overdue_count > 0`；
  · >800 份降级成汇总 + Top100，分组不丢数、天数不详的单列；
  · 改动分组必须跑 `临时/7a/verify_backend.py`。

为什么单独成模块：换模型、改提示词、调 token 上限、加降级分支 —— 这些变化
和「台账怎么存」「接口怎么鉴权」毫无关系，却原来都要在同一个文件里改。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import config_loader
import ledger as L
import repo
import repo_db
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.contracts import (contract_brief)
from api.dashboard import (SCOPE_ALL, _clip_ledger, _ledger_for_scope, _pool_label,
                           alerts_dicts, contract_overdue)
from api.drafts import (load_cfg)
from api.kb import (_kb_scope_companies)

from api_base import (ROOT, ROOT, _visible_cids)

def _ai_int(key: str, default: int, lo: int, hi: int) -> int:
    """读 cfg["ai"][key] 并夹到 [lo, hi]。配置坏了/缺了都回默认值 —— 这不是业务数据，
    读错就退回硬编码值，不许让 AI 链路因为一个脏配置整条挂掉。"""
    try:
        v = int((load_cfg().get("ai") or {}).get(key, default))
    except Exception:
        return default
    return max(lo, min(v, hi))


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
8. **要动手改数据时，把用户送到「智能体」，不要送去网页手工录入**（2026-12-09 用户实测：
   超管问「帮我新建一个合同」，这里答"写操作一律走 Web 界面"，等于把人挡在门外）。
   你没有工具，但系统里有：**让用户把对话底部的『类型』切成『智能体』**，再说一遍需求即可，
   智能体会带工具执行（仍按角色权限，写操作会先出确认卡）。
   不要说"命令只做只读""请去系统页面填表""去台账页筛选"这类话 ——
   那是把能自动化的事又推回给人（2026-12-09 用户口径：很多客户只用智能体，不进系统页面）。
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

    # 用户口径：调用方（api_chat）传进来的 led 已经按身份裁好（统一出口），
    # 这里**不再裁第二遍** —— 两次裁剪口径不同会互相抵消，出现「列表有、AI 没有」。
    try:
        od_cnt, od_amt, od_items, od_warn = _scan(led)
        # （铁律 25）：告警走唯一出口 `alerts_live`，且把**本函数已裁好的 led**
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
            # 源表金额格是文字（「中标下浮率：25 %」）时，amount 是 0.00 ——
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
        # 真登录实测踩坑：模型看到清单里编号成对出现，自行"去重"后告诉用户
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
        # 超时/连不上都要说人话。实测网关偶发卡住 180 秒（同题重跑 10.9s 正常），
        # 原来直接把 "TimeoutError: The read operation timed out" 甩给业务人员。
        if isinstance(e, (TimeoutError, socket.timeout)):
            return {"ok": False, "error": "模型响应超时（180 秒没返回）。多半是服务商侧拥堵，"
                                          "点气泡下面的「重试一次」通常就好。"}
        if isinstance(e, urllib.error.URLError):
            return {"ok": False, "error": f"连不上模型网关（{e.reason}）。"
                                          f"检查服务器出网、或设置页的 Base URL 是否填错。"}
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _ds_read(data: dict) -> dict:
    """从响应里取正文/思考/结束原因/工具调用。

    `tool_calls` 是 2026-12-07 加给智能体的：网关支持 OpenAI function calling 时，
    模型不写正文、只回 tool_calls。**老调用方不受影响**（拿到的多一个空列表）。
    """
    usage = data.get("usage") or {}
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message", {}) or {}
    content = THINK_RE.sub("", (msg.get("content") or "")).strip()
    content = _strip_tool_leak(content)      # 截掉模型自编的 bash/DSML 工具调用标签
    calls: list[dict] = []
    for c in (msg.get("tool_calls") or []):
        fn = c.get("function") or {}
        calls.append({"id": str(c.get("id") or ""),
                      "name": str(fn.get("name") or ""),
                      "args": fn.get("arguments") or "{}"})
    return {"content": content,
            "tool_calls": calls,
            "reasoning": msg.get("reasoning_content") or "",
            "finish": choice.get("finish_reason") or "",
            "tokens_in": usage.get("prompt_tokens", 0),
            "tokens_out": usage.get("completion_tokens", 0),
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)}


def ds_chat(messages: list[dict], *, long_output: bool = True,
            max_tokens: int | None = None, probe: bool = False,
            think: bool | None = None,
            tools: list | None = None, tool_choice: str | None = None) -> dict:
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
    # 工具调用（2026-12-07）：只有调用方显式给 tools 才带这两个键，
    # 于是老的问答链路发出去的请求体**逐字节不变**。
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    t0 = time.time()
    got = _ds_post(payload, key, endpoint, base)
    if not got["ok"]:
        return {"ok": False, "error": got["error"]}
    res = _ds_read(got["data"])

    # —— 兜底重试：空正文且被截断 → 强制关思考 + 加倍预算，只重试一次 ——
    # 有工具调用时正文本来就是空的（finish=tool_calls），不能触发重试。
    if not res["content"] and not probe and res["finish"] == "length" and not res.get("tool_calls"):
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

    if not res["content"] and not probe and not res.get("tool_calls"):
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
           "tool_calls": res.get("tool_calls") or [],
           "latency_ms": int((time.time() - t0) * 1000),
           "tokens_in": res["tokens_in"],
           "tokens_out": res["tokens_out"],
           "truncated": res["finish"] == "length",
           "provider": "deepseek_cloud"}
    if res.get("tool_calls"):
        # 只回工具调用、没有正文，是正常形态（智能体链路），不算"空内容"
        out["truncated"] = False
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


def wb_chat(messages: list[dict], *, max_tokens: int | None = None, probe: bool = False,
            tools: list | None = None, tool_choice: str | None = None) -> dict:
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
    # 工具调用（2026-12-07）：连接器若不认这两个键，会在响应里回正文而不是 tool_calls，
    # 由 agent/channel.py 的探测逻辑自动降级为 JSON 信封 —— 这里不 try/except 猜测。
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"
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
    calls: list[dict] = []
    try:
        _msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
        content = THINK_RE.sub("", (_msg.get("content") or "")).strip()
        for c in (_msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            calls.append({"id": str(c.get("id") or ""),
                          "name": str(fn.get("name") or ""),
                          "args": fn.get("arguments") or "{}"})
    except Exception as e:
        ACL.exc("wb_chat", e)
    if not content and not calls:
        content = str(data.get("content") or data.get("reply") or "").strip()
    # 有工具调用时不裁正文：正文此时是模型附带的说明，硬裁会把说明连带吞掉
    if not calls:
        content = _strip_tool_leak(content)      # 同上，WorkBuddy 通道也要兜底
    out = {"ok": True, "content": content, "tool_calls": calls,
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
    # 失败也要留痕。原来只在成功时写，线上「AI 报错」事后查不到任何记录，
    # 只能靠用户截图（实测 docker logs 近 72h 零命中）。错误原文截 300 字够定位。
    if not result.get("ok", True):
        rec["error"] = str(result.get("error") or "")[:300]
    p = ROOT / "runtime" / "router_audit.jsonl"   # 运行数据，不放 备份/
    try:
        p.parent.mkdir(exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        ACL.exc("audit_log", e)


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
    # 用户最后一句 —— 既做向量检索的查询词，也用来识别他提的是哪份合同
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
    # 用户口径：删掉「手动选上下文」，改成**从提问里自动认**。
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
                # 把**合同级**逾期状态/天数一起喂进去（与页面同一口径）。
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
    # `_led_all` 已在切片段之前按统一出口取好（并顺带修了"未定义"的 NameError），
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
    # 失败也写。原来只有 ok=True 才落盘，模型报错在系统里查不到任何痕迹。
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


def api_providers() -> dict:
    cfg = config_loader.load_config(ROOT)
    from probe_providers import probe_all
    health = probe_all(cfg)
    ds = ds_ping()
    # WorkBuddy 自定义连接器状态并入健康面板（未启用时显示 DISABLED，不算故障）
    wb = wb_probe_status()
    return {"health": health, "deepseek": ds, "workbuddy": wb}
