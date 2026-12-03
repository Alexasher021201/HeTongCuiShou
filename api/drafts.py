# -*- coding: utf-8 -*-
"""文书草稿（2026-12-03 从 server.py 第 1 步拆出）

草稿列表 / 读取 / 删除。合同编号与逾期附注是**锁字段**，真实值只存文件头 `HTCS_FIELDS`，正文只留占位符。

搬迁原则：原语句逐字搬，未改口径。调用点仍叫原来的函数名（server.py 里 import 回来），
所以行为和拆分前完全一致。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import access_log as ACL
import attach_store
import auth
import company_requests as CQ
import notices as N
import ledger as L
import repo
import repo_db
import users as U
from compute import (compute_overdue_interest, disp_contract_no, disp_node_no,
                     rule_from_config, statute_days_remaining)

from api.dashboard import _safe_name   # 文件名净化（唯一实现在 dashboard，别在这里另写一份）
from api.contracts import (_add_years, _cell_show, _overdue_status)
from api_base import (ROOT, RUNTIME, _ensure_contract_visible, _load_all, _ref_int, _visible_cids)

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


_NOTE_HEADER_RE = re.compile(r"^<!-- HTCS_NOTE: (.*) -->\r?\n")
_FIELDS_HEADER_RE = re.compile(r"^<!-- HTCS_FIELDS: (.*) -->\r?\n")
_DRAFT_NOTE_RE = re.compile(
    r"（(?:保修金延期两年，)?(?:逾期\s*[\d,]+\s*天|逾期天数不详)）"
    r"|（(?:未竣工验收|已结清|未逾期)）")
_CID_INLINE_RE = re.compile(r"（合同编号：([^）\n]*)）")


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


# ---------------------------------------------------------------- 文书生成（2026-12-03 第六批）
# `_fill_map` 把台账 → 模板占位符的**唯一**映射做出来；`api_draft` 用它填模板、落草稿；
# `api_draft_save` 存回正文。合同编号与逾期附注是**锁字段**（真实值只存文件头
# `<!-- HTCS_FIELDS -->`，正文只留占位符），这条在 `api_draft_save` 里守住，别改。
CFG_FILE = RUNTIME / "config.json"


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


_LOCK_TOKEN_RE = re.compile(r"【(?:合同编号|逾期附注)】")


def _draft_tokens(text: str) -> list[str]:
    """正文里的锁字段 token 序列（保存时校验：数量与顺序都必须原样）。"""
    return _LOCK_TOKEN_RE.findall(str(text or ""))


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
