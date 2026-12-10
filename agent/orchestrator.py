# -*- coding: utf-8 -*-
"""编排器：plan → execute → 观测 → replan（2026-12-07）

它不是"一个会聊天的循环"，而是**一个带刹车和回头路的执行器**。四件事各自有明确规则：

plan（选工具）
  工具清单按身份裁剪：只读身份根本看不到写工具（`registry.llm_tools(max_risk=...)`）。
  裁掉比"调了再拒"好：模型不会反复尝试一个注定失败的动作。

execute（执行）
  一律经 `dispatch.call`，不许直连 `api.*`。于是权限、参数校验、幂等、审计全都在。

观测（判断这一步算不算成功）
  不是看 HTTP 200，而是看业务语义：
    · `ok=false`            → 把原因原样带回去，让模型改参数或换路子；
    · `need_pick`           → **立刻停**，把候选交给用户选（两池重号时绝不能自己挑）；
    · `needs_confirmation`  → **立刻停**，出确认卡等用户点；
    · 同一份参数重复调两次  → **立刻停**（模型在原地打转，再转只会烧钱）。

replan（下一步）
  把结果按通道协议回填成消息：native 用 `tool` 角色，json 用 user 消息。
  有步数上限，且**不允许模型自己确认自己的提案**（确认卡只能由人点）。

⚠️ 这里没有任何业务判断。金额怎么算、谁欠谁、逾期几天，全部由 `api.*` 决定；
   编排器只负责"下一步调什么"和"什么时候该停下来问人"。
"""
from __future__ import annotations

import json
import re
import secrets

import auth
from . import audit, dispatch, identity, prompts, registry
from .channel import Channel, available


# 单个工具结果回填给模型的最大字符数。
# 2026-12-09 实测：台账一页 20 行（每行字段很全）就超过 12000 字，模型只看到 7 行，
# 于是回答"第 8 条起被截断了" —— 而界面明明画了 20 行，用户会觉得它对不上。
_MAX_TOOL_CHARS = 24000
_MAX_LIST_ROWS = 20          # 列表类结果回填前只留前 N 行（汇总请用 overview）
_MAX_SAME_TOOL = 3           # 同一个工具在一次对话里最多调 3 次（防反复查同一件事）
_MAX_UI_ROWS = 20            # 推给界面画表格的行数上限

# 用户明说要"文件"时，模型必须真的调 export_contracts。
# 2026-12-09 实测：它一次工具都没调，回一句「文档已生成，卡片应该在这条回复下方」——
# 用户看到的是空白。这里做成确定性检查：没调就重试一次，还没有就如实报错，绝不放它"宣布成功"。
_EXPORT_WORDS = ("导出", "下载", "xlsx", "excel", "csv", "markdown", "md格式", "md 格式",
                 "word", "文档", "表格文件")


def _wants_export(text: str) -> bool:
    t = str(text or "").lower()
    return any(w in t for w in _EXPORT_WORDS)


# "要数据"的问法：这类问题**必须**真的查一次，不许凭历史复述。
# 2026-12-09 用户实测：会话里问过一嘴之后，再问会直接复述上一轮的结论（连"界面已渲染"一起抄）。
_LIST_WORDS = ("合同", "明细", "列表", "列出", "列一下", "有哪些", "多少份", "多少钱", "前几",
               "前 5", "前 10", "前 8", "逾期", "告警", "片区", "台账")


_NUM_RE = re.compile(r"\d[\d,]{2,}")


def _looks_like_data(text: str) -> bool:
    """正文里有没有"具体数字结论"（份数/金额）。有就说明它在报数，不是在反问。"""
    return bool(_NUM_RE.search(str(text or "")))


def _needs_tools(text: str) -> bool:
    t = str(text or "")
    return _wants_export(t) or any(w in t for w in _LIST_WORDS)


# 回答的硬上限。2026-12-10 线上事故：模型复读失控，输出里出现几百字一模一样的
# "无尽宇宙/无尽虚空…"，用户看到一整屏垃圾。max_tokens 能兜住总量，但兜不住观感，
# 所以再加一道"复读检测 + 截断"。
_ANSWER_MAX_TOKENS = 2048
_TEXT_HARD_CAP = 6000


def _degenerate(text: str) -> bool:
    """判断是不是复读失控：同一段 40 字在开头 4k 字里出现 ≥6 次。"""
    t = str(text or "")
    if len(t) < 300:
        return False
    head = t[:4000]
    for i in range(0, min(len(head) - 40, 600), 20):
        chunk = head[i:i + 40]
        if chunk.strip() and head.count(chunk) >= 6:
            return True
    return False


def _clean_runaway(text: str) -> str:
    """复读/超长就截断，并如实说明，别把垃圾端给用户。"""
    t = str(text or "")
    if _degenerate(t):
        # 找到第一次出现重复的位置，截在那儿
        cut = min(len(t), 1200)
        for i in range(0, min(len(t) - 40, 3000), 20):
            if t.count(t[i:i + 40]) >= 6:
                cut = max(200, i)
                break
        return (t[:cut].rstrip()
                + "\n\n（这段输出重复失控，已截断。换个问法，或让我重新查一次。）")
    if len(t) > _TEXT_HARD_CAP:
        return t[:_TEXT_HARD_CAP].rstrip() + "\n\n（回答过长已截断）"
    return t


def _strip_md_tables(text: str) -> tuple[str, bool]:
    """去掉回答里的 markdown 表格。返回 (新文本, 是否删过表)。

    为什么要在服务端做（2026-12-09 实测）：界面已经把**工具返回的行**渲染成表了，
    但模型仍会在正文里再画一张（列还更多、数还可能不同），用户看到两张表很困惑。
    提示词里写了"不要输出明细表"，但模型不总听 —— 所以这里做一次确定性清理。
    只删"连续 ≥2 行以 | 开头"的块（真表格一定有表头 + 分隔行），不碰单行的 | 字符。
    """
    lines = str(text or "").split("\n")
    out: list[str] = []
    buf: list[str] = []
    dropped = False
    for ln in lines:
        if ln.strip().startswith("|"):
            buf.append(ln)
            continue
        if len(buf) >= 2:
            dropped = True          # 这一块是表格，丢掉
        else:
            out.extend(buf)         # 只有一行带竖线，当普通文字留着
        buf = []
        out.append(ln)
    if len(buf) >= 2:
        dropped = True
    else:
        out.extend(buf)
    res: list[str] = []
    for ln in out:
        if ln.strip() == "" and res and res[-1].strip() == "":
            continue
        res.append(ln)
    return "\n".join(res).strip(), dropped


_UI_SENT_HINT = ("界面", "页面", "表格", "卡片")


def _scrub_ui_claims(text: str) -> str:
    """删掉一切**解说界面的句子**（2026-12-09 用户口径）。

    用户原话：「它又说已经渲染了」——不管是真渲染了还是没渲染，都不要模型来解说界面。
    表格、卡片、跳转都由界面自己表达，模型只给数据与判断。

    为什么必须做确定性清理而不是只靠提示词：模型看不见界面，只能猜；
    而且用户本地的会话历史里存着早期版本的错话，它会把那些当范例照着学。
    按句切（。；！？换行），命中的整句删掉；删完收拾孤立的标点和空行。
    """
    if not text:
        return text
    out: list[str] = []
    for seg in re.split(r"([。；！？\n])", str(text)):
        if any(w in seg for w in ("界面", "页面", "表格", "卡片")):
            continue
        out.append(seg)
    cleaned = "".join(out)
    cleaned = re.sub(r"^[。；！？、，\s]+", "", cleaned)          # 删句后留在开头的标点
    cleaned = re.sub(r"(?m)^[。；！？、，\s]+$", "", cleaned)     # 整行只剩标点的
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return cleaned.strip()


def _brief_rows(tool: str, args: dict, res: dict) -> list[dict]:
    """把工具返回的合同行压成界面能直接画表格的一小份（**只给界面，不给模型**）。

    为什么不渲染模型那段 markdown 里的表：模型可能漏行、改数、或者干脆只用文字描述。
    界面上直接按工具**真实返回**画表，点编号还能跳台账 —— 这才是"看得见的数据"。
    只取 5 个字段、最多 20 行；金额仍是元。
    """
    if not isinstance(res, dict) or not res.get("ok", True):
        return []
    # 两种形态都要认：ledger_list 是 contracts，contract_search 是 items。
    # 只认一种就会"模型查到了、界面没画"，然后模型自己编一句"表格已渲染"（2026-12-09 实测）。
    rows = res.get("contracts")
    if not isinstance(rows, list):
        rows = res.get("items")
    if not isinstance(rows, list):
        return []
    pool = str(args.get("pool") or "").strip()
    out = []
    for c in rows[:_MAX_UI_ROWS]:
        if not isinstance(c, dict):
            continue
        out.append({"ref": c.get("id"), "cid": str(c.get("contract_id") or ""),
                    "name": str(c.get("name") or ""),
                    "cp": str(c.get("counterparty") or ""),
                    "amt": str(c.get("amount") or ""),
                    "prog": str(c.get("progress") or ""),
                    "pool": str(c.get("pool") or pool or "")})
    return out


def _trim_for_model(name: str, result: dict) -> tuple[str, str]:
    """把工具结果压成能塞进上下文的样子，并返回 (文本, 说明)。

    为什么必须压：`overview` 单次 1.2MB、台账 500 行 3MB。原样回填必然超上下文，
    表现是"模型说看不见数据"或者 400。**只压给模型看的部分，审计里存的是完整结果的
    指纹**，不影响事后核对。
    """
    note = ""
    r = result
    if isinstance(r, dict) and isinstance(r.get("contracts"), list) and len(r["contracts"]) > _MAX_LIST_ROWS:
        total = r.get("total", len(r["contracts"]))
        r = dict(r)
        r["contracts"] = r["contracts"][:_MAX_LIST_ROWS]
        note = f"（清单已压到前 {_MAX_LIST_ROWS} 行，共 {total} 行；要汇总请用 overview）"
    try:
        s = json.dumps(r, ensure_ascii=False, default=str)
    except Exception:
        s = str(r)
    if len(s) > _MAX_TOOL_CHARS:
        s = s[:_MAX_TOOL_CHARS] + "…（结果过长已截断）"
        note = note or "（结果过长已截断）"
    return s, note


# 默认通道是 DeepSeek（2026-12-09 用户口径）：WorkBuddy 连接器不是强依赖，
# 客户多数是直接用 /agent 页面，不接 MCP。而且连接器通道不支持 function calling，
# 当默认会直接毁掉"智能体能干活"这件事。
def run(message: str, *, session: dict | None = None, provider: str = "deepseek",
        history: list[dict] | None = None, max_steps: int = 8,
        native: bool | None = None, on_event=None) -> dict:
    """跑一轮对话。返回 {ok, text, steps, mode, trace, fallback_note?}。

    `on_event(dict)` 是可选的进度回调（每条事件形如
    `{"type":"call"|"result"|"note", "step":1, "tool":"ledger_list", "ok":true}`）。
    界面靠它显示"正在查台账…"，不然用户要盯着空白等十几秒。
    **回调抛异常一律吞掉** —— 进度条坏了不能让正经业务跟着挂。
    """
    def _emit(evt: dict) -> None:
        if on_event is None:
            return
        try:
            on_event(evt)
        except Exception:
            pass

    registry.load()
    sess = session if session is not None else auth.get_request_user()
    if not sess:
        return {"ok": False, "error": "未登录或身份已失效"}
    text_in = str(message or "").strip()
    if not text_in:
        return {"ok": False, "error": "空消息"}

    # —— 通道：WorkBuddy 优先，不可用则降级 DeepSeek（与 /api/chat 同一口径）——
    fallback_note = ""
    _ok, _why = available(provider)
    if not _ok:
        fallback_note = f"{provider} 通道不可用（{_why}），已降级 DeepSeek。"
        provider = "deepseek"
        _ok, _why = available(provider)
        if not _ok:
            return {"ok": False, "error": f"两个模型通道都不可用：{_why}"}
    ch = Channel(provider, native)

    # —— 工具按身份裁剪 ——
    # 2026-12-09 修：这里原来给非只读身份封顶 L1，把 **L2（需二次确认）** 的工具全滤掉了 ——
    # contract_edit / nodes_set / node_delete / node_attach_delete 模型根本看不见，
    # 于是用户说"把甲方改一下"，它只能答"系统里没有修改入口"（评测用例 5 抓到）。
    # 二次确认的闸是**确认票据 + 用户点确认**，不是"不给工具"。
    max_risk = "L0" if identity.is_read_only(sess) else "L2"
    specs = registry.llm_tools(max_risk=max_risk)
    if not specs:
        return {"ok": False, "error": "当前身份没有可用工具"}

    msgs: list[dict] = [{"role": "system", "content": prompts.system_prompt(sess)}]
    for h in (history or [])[-8:]:
        role = str(h.get("role") or "")
        if role in ("user", "assistant") and str(h.get("content") or "").strip():
            msgs.append({"role": role, "content": str(h["content"])})
    msgs.append({"role": "user", "content": text_in})

    rid = secrets.token_hex(6)
    trace: list[dict] = []
    seen: dict[str, int] = {}
    ui_rows = 0          # 已推给界面的表格行数；>0 时把正文里重复的 markdown 表删掉
    # 2026-12-10：表格行**先攒着，等这一轮结束再推**。因为"看某一份合同"时
    # 模型常常先 ledger_list 再 contract_detail —— 先推表再收回会闪一下。
    _rows_buf: list[dict] = []
    _rows_total = None
    detail_sent = False  # 这一轮推过"单份合同详情"，就不再推 20 行表
    used: dict[str, int] = {}
    tokens_in = tokens_out = 0
    export_nudged = False     # 只提醒一次，避免死循环
    _dup_skips = 0            # 同参重复调用跳过次数
    no_more_tools = False     # 连续重复后：本轮不许再调工具，直接用已有结果作答
    exported_done = False     # 这一轮已经真的导出过（导出完最后一步当然没有新调用）

    for step in range(1, max_steps + 1):
        # no_more_tools：连续重复调用后不再给工具，逼它用已有数据回答
        r = ch.complete(msgs, [] if no_more_tools else specs,
                        max_tokens=_ANSWER_MAX_TOKENS)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "模型调用失败",
                    "mode": r.get("mode"), "steps": step - 1,
                    "trace": trace, "fallback_note": fallback_note}
        tokens_in += int(r.get("tokens_in") or 0)
        tokens_out += int(r.get("tokens_out") or 0)

        calls = r.get("tool_calls") or []
        if not calls and not trace and _needs_tools(text_in):
            # 用户要数据/要文件，模型却想**凭历史直接回话** —— 打回去一次，要求真查。
            # 2026-12-09 用户实测：问过一次之后再问，它会复述上一轮结论（连"界面已渲染"一起抄）。
            if not export_nudged:
                export_nudged = True
                msgs.append({"role": "user", "content":
                             "【系统提示】这个问题必须**现在真的调用工具查一次**，"
                             "不要凭上一轮的结论复述（数据可能已变，界面也不由你判断）。"
                             "要导文件就调 export_contracts；查合同/片区/逾期就调对应查询工具。"})
                continue
            # 提醒过了还是不动手。**反问范围是合法的**（"你要哪个池/哪个片区？"），
            # 不能把这种也判成失败 —— 真正要拦的是"假装查过、直接报数"。
            _ask = str(r.get("text") or "").strip()
            _is_question = ("？" in _ask or "?" in _ask) and len(_ask) < 500
            if _is_question and not _looks_like_data(_ask):
                return {"ok": True, "text": _ask, "steps": step, "mode": r.get("mode"),
                        "trace": trace, "rid": rid}
            return {"ok": False,
                    "error": ("这一轮没有真正去查数据（模型没有调用任何工具），所以没有结论可给。"
                              "再说一次就行；如果是导出，可以写「导出润达池龙岗区 xlsx」。"),
                    "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
        if not calls:
            # 先决定"这一轮推不推表格"，再清理正文 —— 顺序反了会导致
            # 正文里的 markdown 表不会被删、而界面又收到一份表格（2026-12-10 踩过）
            # 该推表就现在推（缓冲一整轮：单份详情优先，不冗余）
            if _rows_buf and not detail_sent:
                ui_rows = len(_rows_buf)
                _emit({"type": "rows", "rows": _rows_buf, "total": _rows_total})
            _text = str(r.get("text") or "").strip()
            _table_dropped = False
            if ui_rows:
                _text, _dropped = _strip_md_tables(_text)
                _table_dropped = _dropped
                if _dropped:
                    # 表被删了，正文可能剩下"前 10 份是："这种半句话 —— 补一句指向，
                    # 这句是真的（确实推了表格行），不算描述界面
                    _text = (_text + "\n\n（明细见上方表格）").strip()
            # 最后一道：解说界面的话一律删掉（不管这一轮有没有真渲染出表格）
            _text = _clean_runaway(_text)
            _text = _scrub_ui_claims(_text)
            if exported_done and "文件已生成" not in _text:
                # 卡片在界面上，这句话是真的，补回来（原句里"点卡片"被清掉了）
                _text = ("文件已生成。\n\n" + _text).strip()
            if _table_dropped and ui_rows:
                # 这是我们自己补的指向句，放在清理之后，不会被误删
                _text = (_text + "\n\n（明细见下方表格）").strip()
            out = {"ok": True, "text": _text,
                   "steps": step, "mode": r.get("mode"), "trace": trace,
                   "provider": r.get("provider"), "rid": rid,
                   "tokens_in": tokens_in, "tokens_out": tokens_out}
            if fallback_note:
                out["fallback_note"] = fallback_note
            return out

        # —— execute ——
        results: list[tuple[dict, dict, str]] = []      # (call, result, note)
        for c in calls:
            name, args = c.get("name") or "", c.get("args") or {}
            sig = audit.args_hash({"t": name, "a": args})
            _emit({"type": "call", "step": step, "tool": name})
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] >= 2:
                # 同一个工具 + 同样的参数再来一次：结果不会变。
                # 以前是直接报错终止 —— 用户拿到一句"模型在原地打转"，明明数据第一次就查到了。
                # 现在改成**喂回一句提示**并跳过这次调用，让它用已有结果作答；
                # 连跳两次还不收敛，再强制它停止调工具、直接回答。
                _dup_skips += 1
                results.append((c, {"ok": False,
                                    "error": "这个查询刚刚已经做过，结果在上一条工具返回里。"
                                             "请直接用那份结果回答，不要重复查询。"}, "dup"))
                if _dup_skips >= 2:
                    msgs.append({"role": "user", "content":
                                 "【系统提示】不要再调用任何工具了，直接用已经查到的结果回答用户。"})
                no_more_tools = _dup_skips >= 2
                continue
            used[name] = used.get(name, 0) + 1
            if used[name] > _MAX_SAME_TOOL:
                return {"ok": False,
                        "error": f"同一个工具（{name}）调了 {_MAX_SAME_TOOL} 次还没收敛，已停下。"
                                 f"多半是问题太宽或参数一直没对上，请换个问法。",
                        "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
            res = dispatch.call(name, args, session=sess, idem=f"{rid}-{step}-{sig[:8]}")
            if name == "export_contracts":
                exported_done = True
            # 单份合同详情：推一条 detail 事件（界面渲染成"合同详情卡"），
            # 并且这一轮不再推表格 —— 用户问的是一份，给他 20 行表格是噪音。
            if name == "contract_detail" and isinstance(res, dict) and res.get("contract"):
                detail_sent = True
                _pay = ((res.get("payments") or {}).get("payments")) or []
                _act = ((res.get("actions") or {}).get("actions")) or []
                _emit({"type": "detail", "step": step, "tool": name,
                       "data": {"contract": res.get("contract") or {},
                                "labels": res.get("labels") or {},
                                "nodes": res.get("node_index") or [],
                                "payment_count": len(_pay),
                                "action_count": len(_act)}})
            _rows_now = _brief_rows(name, args, res)
            if _rows_now and not detail_sent:
                _rows_buf.extend(_rows_now)
                if isinstance(res, dict) and res.get("total"):
                    _rows_total = res.get("total")
            # 导出类工具返回下载链接 → 单独推一条 file 事件，界面渲染成可点的卡片
            if isinstance(res, dict) and res.get("ok") and res.get("url"):
                _emit({"type": "file", "step": step, "tool": name,
                       "url": str(res.get("url") or ""),
                       "filename": str(res.get("filename") or ""),
                       "rows": res.get("rows")})
            _emit({"type": "result", "step": step, "tool": name,
                   "ok": bool(res.get("ok", True)),
                   "rows": [],           # 行统一在 final 前推，见 _rows_buf
                   "total": (res.get("total") if isinstance(res, dict) else None)})
            trace.append({"step": step, "tool": name, "ok": bool(res.get("ok", True)),
                          "ms": 0, "args_hash": sig})

            # —— 观测：两类"必须停下来问人"的结果 ——
            if isinstance(res, dict) and res.get("need_pick"):
                return {"ok": False, "needs_choice": True,
                        "text": str(res.get("error") or "有多份匹配，请选择一份"),
                        "candidates": res.get("candidates") or [],
                        "tool": name, "steps": step, "mode": r.get("mode"),
                        "trace": trace, "rid": rid}
            if isinstance(res, dict) and res.get("needs_confirmation"):
                # ⚠️ res["error"] 是**给模型的指令**（"请把内容原样告诉用户，再带 token 调一次"），
                # 直接当 text 返给界面，用户会看到一段莫名其妙的系统话术（2026-12-09 实测）。
                # 面向用户只用一句人话，具体改什么由确认卡呈现。
                _is_del = "delete" in name
                return {"ok": False, "needs_confirmation": True,
                        "text": ("这次删除需要你确认后才会执行。" if _is_del
                                 else "这条改动需要你确认后才会执行。"),
                        "tool": name, "risk": (res.get("_agent") or {}).get("risk"),
                        "args_hash": (res.get("_agent") or {}).get("args_hash"),
                        "confirm_token": res.get("confirm_token") or "",
                        "pending": res.get("pending") or {},
                        "steps": step, "mode": r.get("mode"), "trace": trace, "rid": rid}
            body, note = _trim_for_model(name, res)
            results.append((c, res, (note + "\n" + body).strip() if note else body))

        # —— replan：把结果按通道协议回填 ——
        if r.get("mode") == "native":
            msgs.append({"role": "assistant", "content": r.get("text") or "",
                         "tool_calls": [{"id": c.get("id") or f"c{i}",
                                         "type": "function",
                                         "function": {"name": c.get("name"),
                                                      "arguments": json.dumps(c.get("args") or {},
                                                                              ensure_ascii=False)}}
                                        for i, (c, _res, _t) in enumerate(results)]})
            for i, (c, _res, body) in enumerate(results):
                msgs.append({"role": "tool", "tool_call_id": c.get("id") or f"c{i}",
                             "content": body})
        else:
            msgs.append({"role": "assistant",
                         "content": json.dumps({"tool": results[0][0].get("name"),
                                                "args": results[0][0].get("args") or {}},
                                               ensure_ascii=False)})
            for _c, _res, body in results:
                msgs.append({"role": "user", "content": "工具结果：\n" + body})

    return {"ok": False,
            "error": f"这件事需要 {max_steps} 步以上才能完成，已停下（避免无限循环）。"
                     f"建议拆成几个小问题分别问。",
            "steps": max_steps, "mode": ch.describe().get("mode"),
            "trace": trace, "rid": rid}
