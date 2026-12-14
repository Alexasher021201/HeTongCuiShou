/* 合同催收系统 · 驾驶舱（2026-12-14 从 app.js 抽出，阶段二第一个视图）
 * 数据筛选（DASH_FILTERS/DASH_META/df*）+ loadDashboard 渲染。
 * 依赖 base.js（$）、format.js；api/toast/tf* 是运行时调用（app.js 里定义）。
 * 注意：本文件含 3 处事件绑定，加载时执行 —— index.html 里必须放在 app.js **之前**、
 *       且在 body 末尾（此时 DOM 已就绪）。*/
"use strict";
/* ============ 驾驶舱「数据筛选」（2026-10-16 用户要求，第二次改版） ============
 * 与 Excel 的自动筛选同款交互：每个筛选框点开是**复选列表 + 搜索框 + 计数 +（空白）**，
 * 同一列多选（OR）、列间 AND。
 * 关键：**级联** —— 某个框筛完之后，**其余框的可选值只在当前结果集里出现**（服务端 _dash_cascade
 * 按"除本列以外的其它条件"重算，所以本列已勾的值不会把自己筛没；被别的条件排除的已选值会保留一行、计数 0）。
 * 选一下即整屏联动：KPI / 四张图 / 今日预警清单 / 每个框的可选值 一起刷新。
 * 筛选框本身**不写死**：列名、类型、可选值全部来自后端按「导入的那张表」的表头现算的结果。
 * ⚠️「模型调用」KPI 是机器用量（审计累计），与项目筛选无关，恒为全量。 */
let DASH_FILTERS = {};   // { 列名: {kind:"list",values:[],blank} | {kind:"num",ranges:[]} | {kind:"date",months:[]} }
let DASH_META = [];      // 服务端返回的级联筛选项（含 values/blank/total）
let DF_OPEN = null;      // 当前打开面板的列名
let DF_SEARCH = "";      // 面板搜索词（重载后就地刷新时保留）
let DF_SCROLL = 0;       // 面板列表滚动位置（同上）

function dfActive(name) {
  // 只要这列上挂着条件就算生效（含"一个都不勾"＝0 行的空选，与 Excel 一致）
  return !!DASH_FILTERS[name];
}
function dfSummary(name) {
  const f = DASH_FILTERS[name];
  if (!f) return "全部";
  if (f.kind === "list") {
    const nv = (f.values || []).length;
    if (!nv) return f.blank ? "（空白）" : "已选 0 项（无匹配）";
    const n = nv + (f.blank ? 1 : 0);
    return n === 1 && nv === 1 ? String(f.values[0]).slice(0, 18) : `已选 ${n} 项`;
  }
  if (f.kind === "num") return `已选 ${(f.ranges || []).length} 档`;
  return `已选 ${(f.months || []).length} 个月`;
}
/* 2026-11-13 用户口径：点「履约状态分布」的柱子 → 弹出这一档的项目清单。
 * 数据来自 /api/dashboard 的 funnel[i].projects（后端限 50 个）+ project_total；
 * 超过 50 个时提示「另有 N 个未列出」，引导去筛选或导出，不在这里发新请求。 */
function dashStagePanel(f) {
  if (!f) return;
  const old = document.getElementById("dash-stage-panel");
  if (old) old.remove();
  const names = f.projects || [];
  const total = Number(f.project_total || 0);
  const wrap = document.createElement("div");
  wrap.id = "dash-stage-panel";
  wrap.className = "dash-stage-mask";
  wrap.innerHTML = '<div class="dash-stage-box">'
    + '<div class="dash-stage-head"><b>' + esc(f.stage || "") + '</b>'
    + '<span class="muted">共 ' + total + ' 个项目 · 合同 ' + Number(f.count || 0) + ' 份</span>'
    + '<button type="button" class="dash-stage-x" title="关闭">×</button></div>'
    + '<div class="dash-stage-list">'
    + (names.length
        ? names.map((n, i) => '<div class="dash-stage-item"><span class="ord">' + (i + 1) + '</span>'
            + esc(n) + '</div>').join("")
        : '<div class="muted" style="padding:12px 0">这一档没有项目</div>')
    + (total > names.length
        ? '<div class="muted" style="padding:10px 0 4px">…另有 ' + (total - names.length)
          + ' 个项目未列出（可用筛选或「报表导出」看全部）</div>'
        : "")
    + '</div></div>';
  document.body.appendChild(wrap);
  const close = () => {
    const el = document.getElementById("dash-stage-panel");
    if (el) el.remove();
  };
  wrap.addEventListener("click", (e) => {
    if (e.target === wrap || (e.target.classList && e.target.classList.contains("dash-stage-x"))) close();
  });
  const onEsc = (e) => {
    if (e.key === "Escape") { close(); document.removeEventListener("keydown", onEsc); }
  };
  document.addEventListener("keydown", onEsc);
}

function renderDashFilters(f) {
  const box = $("#dash-filters");
  if (!box) return;
  const cols = f.columns || [];
  DASH_META = cols;
  if (!cols.length) {
    box.innerHTML = '<div class="muted" style="grid-column:1/-1">没读到导入表的表头 —— '
      + '先去「催收作战台」点一次「按源表重建」，这里会自动出现筛选框。</div>';
  } else {
    box.innerHTML = cols.map((c, i) => {
      const on = dfActive(c.name);
      return `<div class="df-item"><label class="f" title="${esc(c.name)}">${esc(c.name)}</label>`
        + `<button type="button" class="df-btn${on ? " on" : ""}" data-df-btn="${i}"`
        + ` title="${esc(c.name)}：点开勾选（可搜索、可多选）${on ? " —— 当前：" + esc(dfSummary(c.name)) : ""}">`
        + `${esc(dfSummary(c.name))}</button></div>`;
    }).join("");
  }
  const clr = $("#dash-filter-clear");
  const n = Object.keys(DASH_FILTERS).filter(dfActive).length;
  if (clr) clr.disabled = !n;
  const tip = $("#dash-filter-tip");
  if (tip) {
    const kept = f.kept == null ? "—" : f.kept, total = f.total == null ? "—" : f.total;
    const un = f.unmatched || 0;
    let html = n
      ? `筛选后 ${kept} / ${total} 份合同（${n} 个条件）`
        + (un ? ` · 另有 ${un} 份在导入表里没有同名项目，未参与筛选` : "")
      : `共 ${total} 份合同` + (un ? ` · 其中 ${un} 份在导入表里没有同名项目` : "");
    // 2026-11-13 用户口径：「点开显示完整的项目，不点开就显示三家项目」。
    // 项目 ≤3 个时直接把名字列出来；多了只给数量，点开看完整名单
    // （用原生 <details>，不需要额外 JS，也不怕 1 万条时的渲染开销）。
    const pj = f.projects || null;
    if (pj && pj.total > 0) {
      const names = (pj.names || []).map(esc);
      if (pj.total <= 3) {
        html += ` · 项目：${names.join("、")}`;
      } else {
        html += ` · <details class="df-proj"><summary>${pj.total} 个项目</summary>`
             + `<div class="df-proj-list">${names.join("<br>")}`
             + (pj.more ? `<div class="muted">…另有 ${pj.more} 个项目未列出</div>` : "")
             + `</div></details>`;
      }
    }
    tip.innerHTML = html;
  }
  const src = $("#dash-filter-src");
  if (src) {
    // 2026-10-19 第三十二轮用户口径：删掉「点框勾选 / 可搜索 / …（N 项）」这段说明小字，只留「来源」。
    src.textContent = cols.length
      ? (f.source ? `来源：${f.source}` : "")
      : "按导入表表头自动生成";
  }
  if (DF_OPEN) dfRefreshPop();     // 面板开着 → 就地刷新（保留搜索词与滚动位置）
}

/* ---------------- 筛选面板（复选 + 搜索，样式沿用表格筛选的 .cq-* 一套） ---------------- */
const dfCurOf = (name) => DASH_FILTERS[name] || null;
function dfKeyOf(c) { return c.kind === "list" ? "values" : c.kind === "num" ? "ranges" : "months"; }

function dfPopHtml(c) {
  const cur = dfCurOf(c.name);
  const key = dfKeyOf(c);
  const vals = c.values || [];
  const picked = cur && Array.isArray(cur[key]) ? new Set(cur[key]) : new Set(vals.map(v => v.v));
  const blankOn = cur ? !!cur.blank : (c.blank > 0);
  const dim = c.kind === "list"
    ? `共 ${vals.length} 个取值${c.blank ? ` · 另有 ${c.blank} 行为空` : ""} · 当前结果 ${c.total} 份`
    : c.kind === "num"
      ? `按金额档勾选（可跨档多选）· 当前结果 ${c.total} 份`
      : `按月份勾选 · 当前结果 ${c.total} 份`;
  return `<div class="cq-pop-head"><span class="cq-pop-title">${esc(c.name)}</span>`
    + '<button type="button" class="cq-pop-x" data-df-close aria-label="关闭">×</button></div>'
    + '<div class="cq-pop-body">'
    + `<div class="cq-dim">${dim}</div>`
    + `<input type="search" class="cq-search" data-df-search autocomplete="off"`
    + ` placeholder="搜索取值（搜完点「全选」一次勾中这批）" value="${esc(DF_SEARCH)}">`
    + '<div class="cq-list" data-df-list>'
    + `<label class="cq-item cq-item-top"><input type="checkbox" data-df-all><b>全选</b>`
    + `<span class="cq-n">${vals.length}</span></label>`
    + vals.map(v => `<label class="cq-item" data-v="${esc(v.v)}">`
        + `<input type="checkbox" data-df-val="${esc(v.v)}"${picked.has(v.v) ? " checked" : ""}>`
        + `<span class="cq-t">${esc(v.label == null ? v.v : v.label)}</span>`
        + `<span class="cq-n">${v.n}</span></label>`).join("")
    + (c.kind === "list" && (c.blank > 0 || blankOn)
        ? `<label class="cq-item" data-v=""><input type="checkbox" data-df-blank${blankOn ? " checked" : ""}>`
          + `<span class="cq-t">（空白）</span><span class="cq-n">${c.blank || 0}</span></label>` : "")
    + "</div></div>"
    + '<div class="cq-pop-foot"><button type="button" class="btn small" data-df-reset'
    + `${dfActive(c.name) ? "" : " disabled"}>清除本列</button>`
    + '<span class="muted" data-df-count></span>'
    + '<button type="button" class="btn small primary" data-df-close>完成</button></div>';
}
function dfPlacePop() {
  const pop = cqPopEl();
  if (!pop || pop.hidden || !DF_OPEN) return;
  const i = DASH_META.findIndex(c => c.name === DF_OPEN);
  const btn = i < 0 ? null : document.querySelector(`#dash-filters [data-df-btn="${i}"]`);
  if (!btn) return;
  const r = btn.getBoundingClientRect();
  const w = pop.offsetWidth || 300;
  pop.style.top = Math.round(r.bottom + 6) + "px";
  pop.style.left = Math.min(Math.max(8, Math.round(r.left) - 10), Math.max(8, window.innerWidth - w - 8)) + "px";
}
function dfClose() {
  const pop = cqPopEl();
  DF_OPEN = null; DF_SEARCH = ""; DF_SCROLL = 0;
  if (pop) { pop.hidden = true; pop.innerHTML = ""; }
}
function dfOpenPop(name) {
  const pop = cqPopEl();
  const c = DASH_META.find(x => x.name === name);
  if (!pop || !c) return;
  if (DF_OPEN === name) { dfClose(); return; }
  closeTfPop();                       // 关掉表格那边的面板（共用同一个浮层）
  DF_OPEN = name; DF_SEARCH = ""; DF_SCROLL = 0;
  pop.hidden = false;
  pop.innerHTML = dfPopHtml(c);
  dfBindPop(c);
  dfPlacePop();
}
function dfSyncAll(pop) {
  const boxes = [...pop.querySelectorAll(".cq-item:not(.cq-item-top)")].filter(it => !it.hidden);
  const all = pop.querySelector("[data-df-all]");
  if (!all) return;
  const on = boxes.filter(it => it.querySelector("input").checked).length;
  all.checked = boxes.length > 0 && on === boxes.length;
  all.indeterminate = on > 0 && on < boxes.length;
}
function dfApplySearch(pop) {
  const kw = String(DF_SEARCH || "").trim().toLowerCase();
  pop.querySelectorAll(".cq-item:not(.cq-item-top)").forEach(it => {
    it.hidden = !!kw && !String(it.dataset.v || "").toLowerCase().includes(kw);
  });
  dfSyncAll(pop);
}
function dfCommit(name) {
  const pop = cqPopEl();
  if (!pop) return;
  const c = DASH_META.find(x => x.name === name);
  if (!c) return;
  const key = dfKeyOf(c);
  const vals = [...pop.querySelectorAll("[data-df-val]")].filter(cb => cb.checked).map(cb => cb.dataset.dfVal);
  const bl = pop.querySelector("[data-df-blank]");
  const blank = !!(bl && bl.checked);
  const allShown = pop.querySelectorAll("[data-df-val]").length;
  const blankExists = !!bl;
  // 「全都勾上」＝没有条件（与 Excel 的"全选"等价）→ 直接删掉这列条件
  const noFilter = vals.length >= allShown && (!blankExists || blank);
  if (noFilter) delete DASH_FILTERS[name];
  else if (c.kind === "list") DASH_FILTERS[name] = {kind: "list", values: vals, blank: blank};
  else DASH_FILTERS[name] = {kind: c.kind, [key]: vals, blank: false};
  const reset = pop.querySelector("[data-df-reset]");
  if (reset) reset.disabled = !dfActive(name);
  const cnt = pop.querySelector("[data-df-count]");
  if (cnt) cnt.textContent = `当前命中 ${c.total} 份`;
  dfReloadSoon();
}
function dfBindPop(c) {
  const pop = cqPopEl();
  if (!pop) return;
  pop.querySelectorAll("[data-df-close]").forEach(b => b.addEventListener("click", dfClose));
  const reset = pop.querySelector("[data-df-reset]");
  if (reset) reset.addEventListener("click", () => { delete DASH_FILTERS[c.name]; dfReloadSoon(); });
  const search = pop.querySelector("[data-df-search]");
  if (search) {
    search.addEventListener("input", () => { DF_SEARCH = search.value; dfApplySearch(pop); });
    search.addEventListener("keydown", e => e.stopPropagation());
  }
  const all = pop.querySelector("[data-df-all]");
  if (all) all.addEventListener("change", () => {
    pop.querySelectorAll(".cq-item:not(.cq-item-top)").forEach(it => {
      if (!it.hidden) it.querySelector("input").checked = all.checked;
    });
    dfCommit(c.name);
  });
  pop.querySelectorAll(".cq-item:not(.cq-item-top) input").forEach(cb =>
    cb.addEventListener("change", () => { dfSyncAll(pop); dfCommit(c.name); }));
  const list = pop.querySelector("[data-df-list]");
  if (list) list.scrollTop = DF_SCROLL;
  dfApplySearch(pop);
}
/* 重载后就地刷新面板：保留搜索词与滚动位置 */
function dfRefreshPop() {
  const pop = cqPopEl();
  if (!pop || pop.hidden || !DF_OPEN) return;
  const c = DASH_META.find(x => x.name === DF_OPEN);
  if (!c) { dfClose(); return; }
  const list = pop.querySelector("[data-df-list]");
  if (list) DF_SCROLL = list.scrollTop;
  pop.innerHTML = dfPopHtml(c);
  dfBindPop(c);
  dfPlacePop();
}
async function dfReload() {
  await loadDashboard();          // 重画 KPI / 四图 / 预警清单 / 面板按钮 / 级联可选值
}
/* 连点几下（勾多值）时合并成一次请求：250ms 内的改动只发一次，避免"中间态"闪烁 */
let DF_TIMER = null;
function dfReloadSoon() {
  if (DF_TIMER) clearTimeout(DF_TIMER);
  DF_TIMER = setTimeout(() => { DF_TIMER = null; dfReload(); }, 250);
}
$("#dash-filters").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-df-btn]");
  if (!btn) return;
  const c = DASH_META[Number(btn.dataset.dfBtn)];
  if (c) dfOpenPop(c.name);
});
$("#dash-filter-clear").addEventListener("click", () => { DASH_FILTERS = {}; dfReload(); });

/* 一键导出报表（2026-10-30）：导出**当前筛选后**的合同明细 + 四张看板图。
 *
 * 为什么改成 POST：要把 4 张 ECharts 画布导成 PNG 一起塞进 Excel，
 * base64 体积几百 KB，放 GET 的 query 里会超长（部分代理直接 414）。
 *
 * 图的来源是**当前页面上真实的图**（charts 实例池），所以「筛选后」看到什么图，
 * Excel 里就是什么图，不会出现「表是筛过的、图是全量的」这种错配。 */
if ($("#dash-export")) $("#dash-export").addEventListener("click", async () => {
  const btn = $("#dash-export");
  const oldTxt = btn.textContent;
  btn.disabled = true; btn.textContent = "导出中…";
  try {
    const hasF = Object.keys(DASH_FILTERS).length > 0;
    // 四张图按看板上的顺序命名；图集只认真正的 ECharts 实例
    const names = ["履约状态分布", "诉讼时效已过", "账龄分布", "回款与利息"];
    // 2026-11-24 用户报「导出表格的图表异常」：导出件里四张图既没有标题、也没有口径说明，
    // 离开页面就认不出哪个是哪个（红色/黄色代表什么天数、账龄从哪天算起全丢了）。
    // 现在标题取卡片 h3 的正文字、说明取 h3 里的 .hint，一起送给后端写进「看板」页。
    const cardMeta = (c, i) => {
      let t = names[i] || ("图" + (i + 1)), s = "";
      try {
        const el = (c && c.getDom) ? c.getDom() : null;
        const card = el && el.closest ? el.closest(".card") : null;
        const h3 = card ? card.querySelector("h3") : null;
        if (h3) {
          const hint = h3.querySelector(".hint");
          s = hint ? String(hint.textContent || "").trim() : "";
          const full = String(h3.textContent || "").trim();
          t = (s ? full.replace(s, "") : full).trim() || t;
        }
      } catch (e) { /* 取不到就用兜底名 */ }
      return {t: t, s: s};
    };
    const imgs = [];
    /* 2026-11-24 用户实报「导出的时候图表会页面爆炸一次」。
     *
     * 上一版的做法是「把屏上的图临时放大到 1200×700 → 抓图 → 还原」。可卡片只有
     * 598×300（`.chart{width:100%;height:300px}`，没有 overflow:hidden），画布一放大就
     * 溢出容器，整页高度跟着跳——用户看到的就是"爆炸"一下。
     *
     * 现在改成**离屏渲染**：在屏幕外 -100000px 处临时建一个 1200×700 的 echarts 实例，
     * 把当前图的 option 灌进去、关掉动画、抓完立刻 dispose。屏上一根像素都不动。
     * 只有离屏失败（拿不到 option / 没有 echarts）才退回老的「临时放大 + 还原」，
     * 那种情况下页面还会抖一次，但那是兜底路径，正常数据走不到。
     */
    const EXP_W = 1200, EXP_H = 700;
    const grabOffscreen = (c) => {
      if (!c || typeof c.getOption !== "function" || !window.echarts) return null;
      let holder = null, ghost = null, url = null;
      try {
        const opt = c.getOption();
        if (!opt) return null;
        holder = document.createElement("div");
        holder.style.cssText = "position:fixed;left:-100000px;top:0;width:" + EXP_W + "px;height:"
          + EXP_H + "px;visibility:hidden;";
        document.body.appendChild(holder);
        ghost = echarts.init(holder, null, {width: EXP_W, height: EXP_H, renderer: "canvas"});
        opt.animation = false;
        ghost.setOption(opt, true);
        if (ghost.getZr && ghost.getZr().flush) ghost.getZr().flush();
        url = ghost.getDataURL({type: "png", pixelRatio: 2, backgroundColor: "#fff"});
      } catch (e) {
        url = null;
      } finally {
        try { if (ghost) ghost.dispose(); } catch (e) {}
        try { if (holder && holder.parentNode) holder.parentNode.removeChild(holder); } catch (e) {}
      }
      return (url && url.length > 100) ? url : null;
    };

    const pending = [];      // 离屏失败的图，走兜底
    (charts || []).forEach((c, i) => {
      const mt = cardMeta(c, i);
      const url = grabOffscreen(c);
      if (url) imgs.push({name: mt.t, sub: mt.s, b64: url, w: 900, h: 525});
      else pending.push({c: c, mt: mt});
    });

    if (pending.length) {
      const saved = pending.map(p => {
        try { return [p.c.getWidth && p.c.getWidth(), p.c.getHeight && p.c.getHeight()]; } catch (e) { return []; }
      });
      pending.forEach(p => { try { p.c.resize({width: EXP_W, height: EXP_H, silent: true}); } catch (e) {} });
      await new Promise(r => setTimeout(r, 400));
      pending.forEach((p) => {
        try {
          if (p.c.getZr && p.c.getZr().flush) p.c.getZr().flush();
          const url = p.c.getDataURL({type: "png", pixelRatio: 2, backgroundColor: "#fff"});
          if (url && url.length > 100) imgs.push({name: p.mt.t, sub: p.mt.s, b64: url, w: 900, h: 525});
        } catch (e) { /* 某张图没画出来就跳过，不影响其它 */ }
      });
      pending.forEach((p, k) => {
        try {
          const s2 = saved[k] || [];
          p.c.resize({width: s2[0] || undefined, height: s2[1] || undefined, silent: true});
        } catch (e) {}
      });
    }

    const body = {scope: SCOPE_STATE || "all", images: imgs};
    if (hasF) body.flt = DASH_FILTERS;

    const r = await fetch("/api/dashboard_export", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    // 2026-11-16：没有数据时后端回 JSON 而不是文件（用户实报「导出的啥都没有」，
    // 其实是在晨越池页签导出、那个池还没有合同）。这里把原因如实弹出来。
    if ((r.headers.get("Content-Type") || "").indexOf("application/json") >= 0) {
      const j = await r.json().catch(function () { return {}; });
      throw new Error(j.error || "导出失败");
    }
    const blob = await r.blob();

    // 文件名优先从响应头取（后端已按 UTF-8 编码中文名）
    let fname = "合同明细.xlsx";
    const cd = r.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename\*=UTF-8''([^;]+)/i);
    if (m) { try { fname = decodeURIComponent(m[1]); } catch (e) {} }

    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 8000);
    toast("已导出：" + fname + (imgs.length ? `（含 ${imgs.length} 张图）` : ""), "ok");
  } catch (e) {
    toast("导出失败：" + e.message, "err");
  } finally {
    btn.disabled = false; btn.textContent = oldTxt;
  }
});
window.addEventListener("resize", dfPlacePop);

/* ---------------- 驾驶舱看板 ----------------
 * 数据全部来自 /api/dashboard（与台账同源的只读投影，CQRS，不改任何数据）。
 * 一屏回答四个问题：催收推进到哪一层 / 哪几份时效最危险 / 逾期的钱陈了多久 / 回款结构如何；
 * 预警清单（今日待办）2026-11-28 移到智能工作台页，本函数只把数据交给 renderTodoCard()。
 * 图表用 ECharts 按需初始化，切回视图时 resize。
 * ⚠️ 2026-10-16 用户要求（"你看着修"）的四处修正：
 *   ① 账龄图数字格式化（原来柱子上是 10726236.130000003 这种浮点尾巴）；
 *   ② 时效图只画最紧急前 15 份 + 带合同简称（原来 25 份全挤在一起，名字被抽稀、标签互相压）；
 *   ③ 把 146 条预警待办真正列出来（接口里一直有 d.alerts，页面上从来没渲染）；
 *   ④ 各图加一句"为什么长这样"的说明（漏斗右半边全 0 = 还没登记动作；天数不详 = 没填竣工验收报告时间）。
 * ⚠️ 口径更新（2026-10-16 用户新定，**覆盖**此前"只认应付日、不拿验收日推算"）：
 *   账龄起算日 = **竣工验收报告时间**（节点自带应付日时以应付日为准）；两者都没有 →「逾期·天数不详」。 */
async function loadDashboard() {
  try {
    // 生效的筛选条件随请求发过去（GET ?flt=<JSON>）：服务端按导入表的列先筛合同，再重算全部数字
    // 2026-10-20：统计口径 scope 一并随请求（all/ledger/main，默认合算）。
    const qs = [];
    if (Object.keys(DASH_FILTERS).length) qs.push("flt=" + encodeURIComponent(JSON.stringify(DASH_FILTERS)));
    qs.push("scope=" + encodeURIComponent(SCOPE_STATE || "all"));
    const act = "?" + qs.join("&");
    const d = await api("/api/dashboard" + act);
    renderDashFilters(d.filter || {});
    // 是否正在筛选：下面每张图的说明文案要跟着换（"全台账 237 份"在筛选后就是错话）
    const fOn = Object.keys(DASH_FILTERS).length > 0;
    $("#dash-kpis").innerHTML = [
      // 「逾期未付」= 有逾期节点的合同，其未付之和 —— 与首页 KPI **同一口径**（见
      // generate_dashboard.gen_dashboard_snapshot 里的 overdue_unpaid）。
      // ⚠️ 2026-10-16 修正：原来这一格填的是 d.recovery.unpaid（= **全部未回款** 83,044,918.54），
      // 标题却写「逾期未付」，与首页的 18,263,673.49 对不上。回款结构那三个数仍在下方饼图里。
      ["逾期未付", fmtUnpaid((d.recovery || {}).overdue_unpaid || 0)],
      ["利息累计", fmtY(d.interest_total)], ["预警待办", d.alerts.length],
      // 原第 4 个 KPI 是「S3 实际外发」——随脱敏/分级删除（2026-10-16），换成模型调用次数
      // （来自审计文件，即「这台机器一共找过模型多少次」，运维看得懂也用得上）。
      // 它是机器用量、不是项目数据，所以**不随本项目筛选变化**（鼠标停上去有说明）。
      ["模型调用", ((d.system || {}).router || {}).calls || 0,
       "审计里的累计模型调用次数 —— 机器用量，与上面的项目筛选无关"],
    ].map(x => `<div class="card kpi"${x[2] ? ` title="${esc(x[2])}"` : ""}>`
      + `<div class="label">${x[0]}</div><div class="value">${x[1]}</div></div>`).join("");

    // 金额显示口径：图上用「万元」（2 位小数、带千分位），悬浮时给精确到分的原值。
    const yuan = (v) => "¥" + Number(v || 0).toLocaleString("zh-CN",
      {minimumFractionDigits: 2, maximumFractionDigits: 2});
    const wan = (v) => (Number(v || 0) / 10000).toLocaleString("zh-CN",
      {minimumFractionDigits: 2, maximumFractionDigits: 2});
    // 2026-10-28：名字直接取**服务端随数据带回来的** `name`，不再靠 contractLabel 反查
    // （原来 nameOfDisp 映射建不上时，Y 轴只剩内部编号，认不出是哪份合同）。
    const barLabel = (x) => {
      const nm = String(x.name || "").trim();
      if (!nm) return x.contract || "";
      return nm.length > 16 ? nm.slice(0, 16) + "…" : nm;
    };

    charts.forEach(c => c.dispose()); charts = [];
    const mk = (id) => { const c = echarts.init($(id)); charts.push(c); return c; };
    // 🚨 2026-11-13 用户口径（实报「筛选后其他图表显示异常」）：
    // 数据为空时原来照样画一个空坐标轴，页面上一块白板，看着像功能坏了。
    // 现在改为居中文案说明「为什么空」。返回哑对象，让后面链式的 .setOption() 空转，
    // 这样每个图只需把 mk( 换成 mkOr( 并补两个参数，不用重排整段渲染代码。
    const mkOr = (id, empty, msg) => {
      if (!empty) return mk(id);
      const c = echarts.init($(id));
      charts.push(c);
      c.setOption({
        graphic: {type: "text", left: "center", top: "middle",
                  style: {text: msg, fontSize: 13, fill: "#8b97b1", align: "center"}},
        xAxis: {show: false}, yAxis: {show: false}, series: []
      });
      // 2026-11-17：哑对象原来只给 setOption/dispose，导出时 getDom/getDataURL 都不存在，
      // 空图会被 try/catch 静默跳过 —— 用户看到「导出的图少了」。补上导出需要的三个方法。
      return {setOption: () => {}, dispose: () => c.dispose(),
              getDom: () => c.getDom(), getWidth: () => c.getWidth(), getHeight: () => c.getHeight(),
              getDataURL: (o) => c.getDataURL(o)};
    };
    if (window.echarts) {
      /* 看板1 履约状态分布：逾期 / 逾期预警 / 质保金延期 / 待审核 / 正常履约
 * —— 2026-11-09 起与台账、催收队列同一套五态，不再用「催收动作层级」那套。
 * 2026-11-13 用户口径：悬停要看到这一档的 3 个项目名，点击柱子弹出完整项目清单。 */
      const cFunnel = mkOr("#ch-funnel", !(d.funnel || []).some(x => Number(x.count) > 0),
           "当前筛选范围内没有合同");
      cFunnel.setOption({
        // 2026-11-13 用户口径：项目名**竖排**（一行一个），不要横着用「、」串成一行 —— 太长会撑出画布。
        // confine + max-width 保证 tooltip 不出图表范围、超长名字自动折行。
        tooltip: {trigger: "axis", confine: true,
                  extraCssText: "max-width:420px;white-space:normal;line-height:1.8;",
                  formatter: (ps) => {
          const i = (ps && ps.length) ? ps[0].dataIndex : 0;
          const f = (d.funnel || [])[i] || {};
          const amt = Number(f.amount || 0).toLocaleString("zh-CN",
            {minimumFractionDigits: 2, maximumFractionDigits: 2});
          const out = [`<b>${esc(f.stage || "")}</b>`,
                       `合同数：<b>${Number(f.count || 0)}</b>`,
                       `涉及金额：<b>${amt}</b>`];
          const pj = f.projects || [];
          if (pj.length) {
            out.push("项目：");
            pj.slice(0, 3).forEach((n, k) => out.push(`　${k + 1}. ${esc(n)}`));
            if ((f.project_total || 0) > 3) {
              out.push(`<span style="color:#8b97b1">…共 ${f.project_total} 个项目，点柱子看全部</span>`);
            }
          }
          return out.join("<br/>");
        }},
        xAxis: {type: "category", data: d.funnel.map(x => x.stage), axisLabel: {fontSize: 11}},
        yAxis: [{type: "value", name: "合同数"}, {type: "value", name: "金额(万元)", axisLabel: {formatter: v => (v / 10000).toLocaleString()}}],
        series: [{type: "bar", name: "合同数", data: d.funnel.map(x => x.count), itemStyle: {color: "#2f6bff"}},
                 {type: "line", name: "涉及金额", yAxisIndex: 1, data: d.funnel.map(x => x.amount), itemStyle: {color: "#d97706"}}]});
      // 点柱子 → 该档的项目清单浮层（哑对象没有 .on，空态自动跳过）
      if (cFunnel.on) cFunnel.on("click", (p) => dashStagePanel((d.funnel || [])[p.dataIndex]));
      const l1to4 = (d.funnel || []).filter(x => /^L[1-4]/.test(x.stage)).reduce((a, x) => a + x.count, 0);
      const noAct = (d.funnel || []).find(x => x.stage === "逾期未动作");
      // ⚠️ 2026-10-19 第三十二轮修：原文案把「actions.csv **0 条**」写死了 —— 台账里一旦登记了动作，
      //    这句话就是假信号（实测已有 4 条，仍显示"0 条"）。改成用**服务端回传的真实计数**（d.action_stats，
      //    与筛选范围同口径）：有动作但都没登记回执凭证（confirmed_by 空）＝ 事实未发生 → 不计入 L1~L4。
      const aSt = d.action_stats || {};
      const actTotal = Number(aSt.total || 0);
      $("#funnel-note").innerHTML = (l1to4 === 0 && noAct && noAct.count > 0)
        ? (actTotal === 0
            ? `⚠ 台账里<b>还没有任何催收动作记录</b>，系统无法判断催收做到哪一层 ——`
              + ` 所以 ${noAct.count} 份逾期合同全部计入「逾期未动作」。这不是"没做过"，是<b>"没登记"</b>：`
              + ` 在「催收作战台 → 动作留痕」登记后，这里会自动按 L1~L4 分层。`
            : `⚠ 台账里已有 <b>${actTotal}</b> 条动作记录，但都<b>还没登记回执凭证</b>（口头答应 ≠ 事实已发生），`
              + ` 所以 ${noAct.count} 份逾期合同仍计入「逾期未动作」。在动作留痕里补上 EMS 单号/登记号/案号后，这里会自动按 L1~L4 分层。`)
        : "";

      /* 看板2 诉讼时效剩余：只画最紧急的前 15 份（按剩余天数升序＝最危险在前） */
      // 2026-10-29 用户口径：图里只画**已超过时效**的合同，days = 已超期天数（正数，越大越久）。
      // 排序按超期时长**降序**：数值最大的排最前 → ECharts 类目轴 index 0 在最底部，
      // 所以画面上「越往下 = 超期越久」。
      const bars = (d.statute_bars || []).slice().sort((a, b) => b.days - a.days);
      // 2026-10-29：**每档各取最多 5 份**，否则「取超期最久的 15 份」会被 >365 天的红色包圆，
      // 黄（≤180）和橙（181~365）永远进不了图，分档等于没做。
      const PER_TIER = 5;
      const top = [];
      ["yellow", "orange", "red"].forEach(col => {
        top.push(...bars.filter(b => b.color === col).slice(0, PER_TIER));
      });
      top.sort((a, b) => b.days - a.days);
      mkOr("#ch-statute", !(d.statute_bars || []).length,
           "当前筛选范围内没有已过诉讼时效的合同").setOption({
        tooltip: {trigger: "axis", formatter: (ps) => {
          const p = ps[0], b = top[p.dataIndex] || {};
          // 2026-10-28 用户口径：悬停要看**完整信息**，不是只有编号和天数。
          const L = [];
          L.push(`<b>${esc(b.name || b.contract || "—")}</b>`);
          L.push(`<span style="color:#8a8f99">编号 ${esc(b.contract || "—")}</span>`);
          if (b.counterparty) L.push(`业主：${esc(b.counterparty)}`);
          if (b.zone) L.push(`片区：${esc(b.zone)}`);
          if (b.progress) L.push(`进度：${esc(b.progress)}`);
          if (b.acceptance_date) L.push(`竣工验收：${esc(b.acceptance_date)}`);
          // 2026-11-28：主数改成「扣 2 年后的逾期天数」，与台账/待办同口径。
          if (b.settle_due) L.push(`应清之日（竣工 + 2 年）：${esc(b.settle_due)}`);
          if (b.amount != null) L.push(`合同额：${yuan(b.amount)}`);
          if (b.unpaid != null) L.push(`未收：${yuan(b.unpaid)}`);
          L.push(`<b>逾期 ${b.days} 天</b>`);
          return L.join("<br/>");
        }},
        grid: {left: 240, right: 80, bottom: 46},
        // 2026-10-28：轴名原来贴在轴末端（右下角），会和最后一条柱子的「已过 N 天」标签压在一起
        // （实测 1125 天那条被「剩余天数」盖住）→ 挪到轴中间、下方留白。
        xAxis: {type: "value", name: "逾期天数（已扣 2 年）", nameLocation: "middle", nameGap: 26},
        yAxis: {type: "category", data: top.map(barLabel), axisLabel: {fontSize: 11}},
        series: [{type: "bar", data: top.map(x => ({value: x.days, itemStyle: {color: x.color}})),
                  label: {show: true, position: "right", fontSize: 11,
                          formatter: p => { const b = top[p.dataIndex]; return (b && b.label) || b.days; }},
                  // 15 条挤在一起时，"已过 N 天 / N 天" 会互相压 —— 让 ECharts 自动隐藏压住的那个
                  // （被隐藏的值鼠标停上去仍在 tooltip 里看得到）
                  labelLayout: {hideOverlap: true}}]});
      // 2026-11-28 用户口径：这张图不要小字说明；横轴/标签/配色统一为扣 2 年后的逾期天数。

      /* 看板3 账龄分布：逾期的钱"陈"了多久（金额用万元，标签不再出现浮点尾巴） */
      // 固定画满 AGING_ORDER 全部 4 档（缺的补 0）：保证各档**始终有位置**，
      // 没有数据就是真 0（不是把柱子藏起来造成"这栏不存在"的错觉）。
      const agingKeys = AGING_ORDER.slice();
      const agingVals = agingKeys.map(k => Number((d.aging || {})[k] || 0));
      mkOr("#ch-aging", !Object.values(d.aging || {}).some(v => Number(v) > 0),
           "当前筛选范围内没有逾期欠款，无法分账龄").setOption({
        tooltip: {trigger: "axis", formatter: (ps) => `${ps[0].name}<br/>${yuan(ps[0].value)}`},
        xAxis: {type: "category", data: agingKeys, axisLabel: {fontSize: 11}},
        yAxis: {type: "value", name: "万元", axisLabel: {formatter: v => (v / 10000).toLocaleString()}},
        series: [{type: "bar", data: agingVals, itemStyle: {color: "#2f6bff"},
                  label: {show: true, position: "top", formatter: p => wan(p.value) + " 万"}}]});
      const unknown = d.aging[AGING_UNKNOWN_KEY] || 0;
      const agingTotal = Object.values(d.aging).reduce((a, v) => a + Number(v || 0), 0);
      const notes = [];
      // ⚠️ 2026-10-16 用户新口径（覆盖当天早些时候"只认应付日、不拿验收日推算"的说法）：
      //    账龄起算日＝**竣工验收报告时间**；节点自带应付日的以应付日为准；两者都没有 →「天数不详」。
      notes.push(`账龄起算＝<b>竣工验收报告时间</b>（口径 2026-10-16 用户新定）`
        + `，节点自带应付日的以应付日为准。`);
      // 365 天以内全空时把话说明白：不是平台没这一栏，是这笔钱都陈了更久（真有数据会自动落档）。
      const within365 = ["1-180天", "181-365天"]
        .reduce((a, k) => a + Number((d.aging || {})[k] || 0), 0);
      if (within365 <= 0 && agingTotal > 0) {
        notes.push(`「365 天以内」两档（1-180 / 181-365 天）当前均为 0 —— `
          + `已逾期的钱都在 <b>365 天以上</b>或<b>天数不详</b>；有更近的逾期款落进来时会自动填档。`);
      }
      if (unknown > 0) {
        notes.push(`「逾期·天数不详」<b>${yuan(unknown)}</b>＝这些合同台账里<b>没填竣工验收报告时间</b>`
          + `（也没有应付日）—— 系统不替您猜天数，补上日期即自动落档。`);
      }
      if (unknown > 0 && unknown < agingTotal) {
        notes.push(`其余 ${yuan(agingTotal - unknown)} 已按竣工验收报告时间落进对应天数档。`);
      }
      if (agingTotal > 0) {
        notes.push(`账龄合计 ${yuan(agingTotal)}＝逾期未付，金额一分不少。`);
      }
      $("#aging-note").innerHTML = notes.join("");

      /* 看板4 回款与利息：利息停用期间不画那个恒为 0 的扇区 */
      const interest = Number(d.interest_total || 0);
      const slices = [{name: "已回款", value: d.recovery.paid, itemStyle: {color: "#16a34a"}},
                      {name: "未回款", value: d.recovery.unpaid, itemStyle: {color: "#dc2626"}}];
      if (interest > 0) slices.push({name: "逾期利息", value: interest, itemStyle: {color: "#d97706"}});
      mkOr("#ch-recovery", !d.recovery || (!Number(d.recovery.paid) && !Number(d.recovery.unpaid)),
           "当前筛选范围内没有回款数据").setOption({
        tooltip: {trigger: "item", formatter: (p) => `${p.name}：${yuan(p.value)}（${p.percent}%）`},
        series: [{type: "pie", radius: ["45%", "70%"], data: slices, label: {formatter: "{b}\n{d}%"}}]});
      $("#recovery-note").innerHTML = interest > 0 ? "" :
        `当前<b>暂不计息</b>（<span class="mono">config.yaml → interest.enabled=false</span>），`
        + `所以「逾期利息」恒为 0、不再单列一扇区；恢复计息后它会自动出现。`
        + `注意这里的「未回款」${yuan(d.recovery.unpaid)} 是<b>全部未回款</b>（含未到期），`
        + `与上面 KPI 的「逾期未付」${yuan(d.recovery.overdue_unpaid)} 是两个不同指标。`;
    }

    /* 今日待办：一份合同一行（接口已按合同合并 alert_groups）。
     * 2026-11-28 用户口径：「我说这个位置放今日待办」—— 卡片在**智能工作台**页下半屏，
     * 这里只负责把数据交过去；渲染与 AI 悬浮窗的「待办」页签共用 renderTodoCard()。 */
    renderTodoCard(d.alert_groups || [], Number(d.alert_group_total || 0), fOn);
    // 「证据完整度」表已按用户口径删除（2026-10-15：不要实体档案目录，原件现实管理）；
    // 「系统运行」（Provider 健康 · 模型调用审计）卡片也已删 —— 同名信息在「系统与设置」页有完整入口。
  } catch (e) { toast("驾驶舱加载失败: " + e.message, "err"); }
}
/* 2026-11-13 用户口径：驾驶舱「预警清单」点合同号不再载入对话上下文（功能已整体移除）。 */

/* ================= AI 悬浮助手（2026-11-28）=================
 * 用户口径：「AI 助手就是对话，怎么会有待办」—— 窗口里**只有对话**（2026-11-28 定稿）。
 * 设计：
 *   · 右下角一颗球，**不带数字角标**（2026-11-28 用户两次明确：待办页签和 95 的标签都去掉）；
 *   · 点球展开 420×640 窗口，再点收起；拖标题栏移动，位置记在 localStorage；
 *   · 窗口内容 = 原来内嵌在智能工作台的聊天区（DOM 整体搬过来，逻辑零改动）；
 *   · 今日待办在智能工作台页下半屏，与这个窗口无关。
 */
// 挂 window 上：dashLoad() 在文件更靠前的位置就会写它，用局部 var/let 都踩过坑
// （实测运行时 AI_TODO 是 undefined，整块数据拿不到）。读写一律走 window.AI_TODO。
window.AI_TODO = window.AI_TODO || { groups: [], total: 0, fOn: false };
window.AI_LOADING = false;

/* 今日待办表（2026-12-01 接入 tf 引擎）
 * 用户口径：① 表格加高到约 10 行并分页（原来 360px、且只列前 50 个、翻不了页）；
 *          ② 顶部加「全部 / 红 / 黄」筛选按钮，横着放在标题右边；
 *          ③ 标题 + 灰字说明 + 统计挤成三行，改成一标题行（右侧按钮）+ 一行统计。
 * 只传 table/pager，**不传** chips/clear/tip —— 这三个控件这张表没有，传空串会在
 * tfRegister / tfChips 里 `$("")` 抛错（2026-12-01 已在别处踩过一次）。 */
