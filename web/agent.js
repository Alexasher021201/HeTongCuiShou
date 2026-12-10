/* 智能体独立页（2026-12-09）
 * 与「智能工作台」里那个悬浮面板同后端、同口径，只是换了个更宽的宿主。
 * 三条纪律照旧：① 表格画工具返回的行，不画模型描述；② 写操作先出确认卡，
 * 点「确认执行」由前端直接调 /api/agent/confirm（参数在服务端票据里，不经模型）；
 * ③ 模型输出先转义再渲染，防注入。 */
"use strict";

const $ = (s) => document.querySelector(s);
const API = {
  me: "/api/me", chat: "/api/agent/chat", confirm: "/api/agent/confirm",
};
let UID = "";
// 池名是数据（`pool` 表），不写死：启动时拉一次，卡面上显示"润达池"而不是"ledger"
let POOL_NAMES = {};
function poolNameOf(key) { return POOL_NAMES[key] || key || ""; }
let SESSIONS = [];
let ACTIVE = null;
let BUSY = false;

/* ---------------- 存储：会话（本地，按账号） ---------------- */
const SKEY = () => "htcs.agent.sessions.v1." + (UID || "anon");
const AKEY = () => "htcs.agent.active.v1." + (UID || "anon");

function loadSessions() {
  try { SESSIONS = JSON.parse(localStorage.getItem(SKEY()) || "[]") || []; } catch (e) { SESSIONS = []; }
  if (!Array.isArray(SESSIONS)) SESSIONS = [];
  try { ACTIVE = localStorage.getItem(AKEY()) || ""; } catch (e) { ACTIVE = ""; }
  if (!SESSIONS.some(s => s.id === ACTIVE)) ACTIVE = SESSIONS.length ? SESSIONS[0].id : "";
}
function saveSessions() {
  try {
    localStorage.setItem(SKEY(), JSON.stringify(SESSIONS.slice(0, 40)));
    localStorage.setItem(AKEY(), ACTIVE || "");
  } catch (e) {}
}
function newSession() {
  const s = { id: "s" + Date.now().toString(36), title: "新对话", ts: Date.now(), msgs: [] };
  SESSIONS.unshift(s);
  ACTIVE = s.id;
  saveSessions();
  renderConvList();
  renderThread();
  $("#input").focus();
}
function curSession() {
  let s = SESSIONS.find(x => x.id === ACTIVE);
  if (!s) { s = { id: "s" + Date.now().toString(36), title: "新对话", ts: Date.now(), msgs: [] }; SESSIONS.unshift(s); ACTIVE = s.id; }
  return s;
}

/* ---------------- 小工具 ---------------- */
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function money(v) {
  const n = Number(String(v == null ? "" : v).replace(/,/g, ""));
  return isFinite(n) && String(v).trim() !== ""
    ? n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : (v || "");
}

/* ---------------- Markdown（先转义再解析） ---------------- */
function mdInline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https?:[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
}

function mdToHtml(src) {
  const lines = esc(String(src == null ? "" : src)).split(/\r?\n/);
  const out = [];
  let i = 0, list = null;
  const closeList = () => {
    if (!list) return;
    out.push("<" + list.tag + ">" + list.items.map(x => "<li>" + x + "</li>").join("") + "</" + list.tag + ">");
    list = null;
  };
  while (i < lines.length) {
    const ln = lines[i];
    if (/^```/.test(ln.trim())) {
      closeList(); i++;
      const buf = [];
      while (i < lines.length && !/^```/.test(lines[i].trim())) { buf.push(lines[i]); i++; }
      i++;
      out.push("<pre><code>" + buf.join("\n") + "</code></pre>");
      continue;
    }
    if (/\|/.test(ln) && i + 1 < lines.length &&
        /^\s*\|?[\s:-]*\|[\s:|-]*$/.test(lines[i + 1]) && /-/.test(lines[i + 1])) {
      closeList();
      const cells = r => r.replace(/^\s*\|/, "").replace(/\|\s*$/, "").split("|").map(c => c.trim());
      const head = cells(ln); i += 2;
      const rows = [];
      while (i < lines.length && /\|/.test(lines[i]) && lines[i].trim()) { rows.push(cells(lines[i])); i++; }
      out.push("<table><thead><tr>" + head.map(h => "<th>" + h + "</th>").join("") +
               "</tr></thead><tbody>" + rows.map(r => "<tr>" + r.map(c => "<td>" + c + "</td>").join("") + "</tr>").join("") +
               "</tbody></table>");
      continue;
    }
    const h = ln.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      closeList();
      const lv = Math.min(h[1].length + 1, 5);
      out.push("<h" + lv + ">" + mdInline(h[2]) + "</h" + lv + ">");
      i++; continue;
    }
    const ul = ln.match(/^\s*[-*+]\s+(.*)$/);
    if (ul) {
      if (!list || list.tag !== "ul") { closeList(); list = { tag: "ul", items: [] }; }
      list.items.push(mdInline(ul[1])); i++; continue;
    }
    const ol = ln.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ol) {
      if (!list || list.tag !== "ol") { closeList(); list = { tag: "ol", items: [] }; }
      list.items.push(mdInline(ol[1])); i++; continue;
    }
    if (/^\s*(?:&gt;|>)\s?/.test(ln)) {
      closeList();
      out.push("<blockquote>" + mdInline(ln.replace(/^\s*(?:&gt;|>)\s?/, "")) + "</blockquote>");
      i++; continue;
    }
    if (/^\s*(-{3,}|\*{3,})\s*$/.test(ln)) { closeList(); out.push("<hr>"); i++; continue; }
    if (!ln.trim()) { closeList(); i++; continue; }
    closeList(); out.push("<p>" + mdInline(ln) + "</p>"); i++;
  }
  closeList();
  return '<div class="md">' + out.join("") + "</div>";
}

/* 去掉"界面/表格已渲染/点卡片"这类句子 —— 只用于给模型的上下文 */
function stripUiClaims(t) {
  return String(t || "").split(/(?<=[。；！？\n])/).filter(s => !/(界面|页面|表格|卡片)/.test(s)).join("").trim();
}

/* ---------------- 复制 ---------------- */
async function copyText(t) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(t); return true; }
  } catch (e) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = t; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    const ok = document.execCommand("copy"); ta.remove(); return ok;
  } catch (e) { return false; }
}

/* ---------------- 渲染 ---------------- */
const TOOL_CN = {
  pools: "池清单", overview: "首页态势", ledger_list: "台账列表", contract_detail: "合同详情",
  contract_payments: "收款明细", contract_actions: "催收流水", contract_search: "搜合同",
  alerts: "告警清单", dashboard: "驾驶舱", collection_queue: "催收队列", import_fields: "导入字段",
  kb_search: "知识库检索", contract_add: "新增登记", contract_edit: "台账修改", nodes_set: "登记节点",
  payment_add: "登记收款", progress_set: "改项目状态", node_delete: "删除节点",
  node_attach_upload: "上传凭证", node_attach_delete: "删除凭证",
};
const toolName = (t) => TOOL_CN[t] || t || "工具";

const FIELD_CN = {
  name: "项目名称", counterparty: "甲方全称", amount: "实际合同额", amount_type: "金额性质",
  zone: "所属片区", progress: "项目进度", sign_date: "签订日期", delivery_date: "交付日期",
  acceptance_date: "竣工验收日", pay_term_days: "约定付款期限", status: "合同状态",
  cp_type: "业主类型", dispute_clause: "争议解决方式", arbitrator: "仲裁机构",
  interest_clause: "逾期利率条款", paid_amount: "已回款金额",
};

function renderConvList() {
  const box = $("#conv-list");
  if (!SESSIONS.length) { box.innerHTML = '<div class="conv" style="cursor:default">还没有对话</div>'; return; }
  box.innerHTML = SESSIONS.map(s =>
    `<div class="conv${s.id === ACTIVE ? " active" : ""}" data-id="${esc(s.id)}">` +
    `<span class="t">${esc(s.title || "新对话")}</span><span class="del" data-del="${esc(s.id)}">×</span></div>`).join("");
  box.querySelectorAll(".conv[data-id]").forEach(el => el.addEventListener("click", (e) => {
    if (e.target.dataset.del) return;
    ACTIVE = el.dataset.id; saveSessions(); renderConvList(); renderThread();
  }));
  box.querySelectorAll("[data-del]").forEach(el => el.addEventListener("click", (e) => {
    e.stopPropagation();
    const id = el.dataset.del;
    SESSIONS = SESSIONS.filter(s => s.id !== id);
    if (ACTIVE === id) ACTIVE = SESSIONS.length ? SESSIONS[0].id : "";
    saveSessions(); renderConvList(); renderThread();
  }));
}

function bubbleUser(text) {
  const d = document.createElement("div");
  d.className = "msg user";
  d.innerHTML = `<div class="bubble-user">${esc(text)}</div>`;
  return d;
}

function botShell() {
  const d = document.createElement("div");
  d.className = "msg bot";
  d.innerHTML =
    '<div class="bot-head"><span class="bot-avatar">AI</span>' +
    '<span class="bot-meta">智能体</span></div>' +
    '<div class="bot-body">' +
    '<div class="steps"></div><div class="rows"></div><div class="files"></div>' +
    '<div class="say"></div><div class="card"></div>' +
    "</div>";
  return d;
}

function step(el, label, cls) {
  const s = document.createElement("span");
  s.className = "step" + (cls ? " " + cls : "");
  s.innerHTML = '<i class="dot"></i>' + esc(label);
  el.appendChild(s);
  // 步骤多的时候只留最近 4 条 + 一个「…」：一次问答可能七八步，
  // 全铺出来会占两行、把正文顶下去（截图实测）。
  const real = Array.from(el.children).filter(x => !x.classList.contains("more"));
  if (real.length > 4) {
    real[0].remove();
    if (!el.querySelector(".more")) {
      const m = document.createElement("span");
      m.className = "step more";
      m.textContent = "…";
      el.insertBefore(m, el.firstChild);
    }
  }
  return s;
}

/* 导出件：一个能点的下载卡。链接 2 小时有效、需登录 —— 卡片上直接写清楚，
 * 免得用户转发给同事打不开还以为坏了。 */
function fileCard(evt) {
  const name = evt.filename || "导出文件";
  const kb = evt.rows ? `共 ${evt.rows} 条 · ` : "";
  return `<a class="file-card" href="${esc(evt.url)}" download>
    <span class="file-ico">↓</span>
    <span class="file-body"><b>${esc(name)}</b><span>${kb}点这里下载，链接 2 小时内有效</span></span>
  </a>`;
}

/* 单份合同详情卡（2026-12-10 用户口径）：用户点明某一份时，把他能看的字段**全列出来**，
 * 而不是给他 20 行台账让他自己找。字段名用服务端给的 labels（含动态列），
 * 全量字段折起来，默认只露"钱、状态、日期"这几类。 */
const DL = "dl-key";   // 只是标记，别删（历史消息 rerender 时按它认领）

function detailCard(data, opts) {
  const c = (data && data.contract) || {};
  const L = (data && data.labels) || {};
  const nodes = (data && data.nodes) || [];
  const key = ["contract_id", "name", "counterparty", "district", "zone", "amount",
               "paid_amount", "progress", "sign_date", "acceptance_date", "status"];
  const money = ["amount", "amount_orig", "amount_cy", "paid_amount", "unpaid_by_contract",
                 "unpaid_by_invest", "invoice_unpaid"];
  const fmt = (k, v) => {
    const s = String(v == null ? "" : v).trim();
    if (!s || s === "/" || s === "-") return "—";
    if (money.indexOf(k) >= 0) {
      const n = Number(s.replace(/,/g, ""));
      if (isFinite(n)) return n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    return s;
  };
  // 服务端 labels 取的是「导入字段表」，contract_id/district 这类系统列不在里面 —— 兜底
  const EXTRA_CN = { contract_id: "合同编号", contract_no: "档案编号", district: "区",
                     zone: "所属片区", status: "合同状态", paid_amount: "已回款金额",
                     amount: "实际合同额", name: "项目名称", counterparty: "业主",
                     progress: "项目进度", sign_date: "签订日期", acceptance_date: "竣工验收日",
                     id: "内部编号" };
  const label = (k) => L[k] || FIELD_CN[k] || EXTRA_CN[k] || k;
  const NODE_ST = { PAID: "已付", UNPAID: "未付", PART: "部分", PARTIAL: "部分",
                    WAIT: "待付", CANCEL: "作废", "": "—" };
  const nst = (v) => NODE_ST[String(v || "").toUpperCase()] || String(v || "—");

  const kv = (k, v, cls) => `<div class="dl-kv ${cls || ""} ${money.indexOf(k) >= 0 ? "money" : ""}"><span class="dl-k">${esc(label(k))}</span>`
    + `<span class="dl-v">${esc(fmt(k, v))}</span></div>`;
  const shown = key.filter(k => k in c).map(k => kv(k, c[k])).join("");
  const rest = Object.keys(c).filter(k => key.indexOf(k) < 0 && k !== "id" && k !== "nodes"
                    && String(c[k] || "").trim() !== "" && String(c[k]) !== "/");
  const restHtml = rest.map(k => kv(k, c[k])).join("");

  const nodeRows = nodes.length
    ? `<div class="dl-sec">应收节点 ${nodes.length} 个</div>
       <table class="dl-tbl"><thead><tr><th>节点</th><th>名称</th><th class="num">金额</th>
       <th class="num">已收</th><th>应付日</th><th>状态</th></tr></thead><tbody>`
      + nodes.map(n => `<tr><td>${esc(n.node_no || "")}</td><td>${esc(n.desc || "")}</td>`
          + `<td class="num">${esc(fmt("amount", n.amount))}</td>`
          + `<td class="num">${esc(fmt("paid_amount", n.paid_amount))}</td>`
          + `<td>${esc(n.due_date || "—")}</td><td>${esc(nst(n.status))}</td></tr>`).join("")
      + `</tbody></table>`
    : `<div class="dl-sec">还没有应收节点</div>`;

  const tail = `收款明细 ${data.payment_count || 0} 笔 · 催收动作 ${data.action_count || 0} 条`;
  const html = `<div class="dl-card">
      <div class="dl-hd"><b>${esc(c.contract_id || "")}</b>
        <span>${esc(c.name || "")}</span></div>
      <div class="dl-grid">${shown}</div>
      ${nodeRows}
      <div class="dl-more${opts && opts.open ? " open" : ""}">
        <button type="button" class="dl-toggle">全部字段（${rest.length} 项）</button>
        <div class="dl-grid dl-rest">${restHtml}</div>
      </div>
      <div class="dl-ft">${esc(tail)}</div>
    </div>`;
  return html;
}

/* 详情卡里的折叠按钮（事件委托，历史重绘也不用重绑） */
function bindDetail(box) {
  box.querySelectorAll(".dl-toggle").forEach(b => {
    b.addEventListener("click", () => {
      const m = b.closest(".dl-more");
      m.classList.toggle("open");
      b.textContent = m.classList.contains("open")
        ? "收起字段" : "全部字段（" + m.querySelectorAll(".dl-kv").length + " 项）";
    });
  });
}

function rowsTable(rows, total) {
  const head = ["合同编号", "项目名称", "业主单位", "实际合同额", "项目进度"];
  const th = head.map((h, i) => `<th${i === 3 ? ' class="num"' : ""}>${esc(h)}</th>`).join("");
  const body = rows.map(r => "<tr>" +
    `<td><a class="cid" data-cid="${esc(r.cid)}" data-ref="${esc(r.ref)}" data-name="${esc(r.name)}">${esc(r.cid)}</a></td>` +
    `<td>${esc(r.name)}</td><td>${esc(r.cp)}</td>` +
    `<td class="num">${esc(money(r.amt))}</td><td>${esc(r.prog)}</td></tr>`).join("");
  const note = (total && Number(total) > rows.length)
    ? `<div class="tbl-note">共 ${esc(String(total))} 条，这里显示前 ${rows.length} 条；要看全部请去台账筛选。</div>` : "";
  return `<div class="tbl-wrap"><table class="tbl"><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table></div>${note}`;
}

function bindCid(root) {
  root.querySelectorAll(".cid").forEach(a => a.addEventListener("click", () => {
    // 台账在另一个页面，带着编号过去，由它定位并闪亮那一行
    const q = "?open=" + encodeURIComponent(a.dataset.cid) +
              "&ref=" + encodeURIComponent(a.dataset.ref || "") +
              "&name=" + encodeURIComponent(a.dataset.name || "");
    window.open("/" + q, "_blank");
  }));
}

/* 每条回答底部：复制 + 重发（2026-12-10 用户口径：断线后只能手动再打一遍太麻烦）。
 * `question` 是这条回答对应的用户提问；没有（比如开场白）就不给重发按钮。 */
function addCopy(botEl, text, question) {
  const acts = document.createElement("div");
  acts.className = "acts";
  const b = document.createElement("button");
  b.className = "act"; b.type = "button"; b.textContent = "复制";
  b.addEventListener("click", async () => {
    const ok = await copyText(text);
    b.textContent = ok ? "已复制" : "复制失败";
    setTimeout(() => { b.textContent = "复制"; }, 1500);
  });
  acts.appendChild(b);

  const q = String(question || "").trim();
  if (q) {
    const re = document.createElement("button");
    re.className = "act act-retry"; re.type = "button"; re.textContent = "重发";
    re.title = "把这句话重新发一次";
    re.addEventListener("click", () => {
      if (BUSY) return;                 // 正在跑就别叠加
      $("#input").value = q;
      send();
    });
    acts.appendChild(re);
  }
  botEl.querySelector(".bot-body").appendChild(acts);
}

function renderThread() {
  const s = curSession();
  const wrap = $("#wrap");
  wrap.innerHTML = "";
  if (!s.msgs.length) {
    wrap.appendChild(emptyState());
    $("#top-title").textContent = "新对话";
    return;
  }
  $("#top-title").textContent = s.title || "对话";
  let lastQ = "";
  s.msgs.forEach(m => {
    if (m.r === "user") { lastQ = m.c; wrap.appendChild(bubbleUser(m.c)); return; }
    const el = botShell();
    el.querySelector(".say").innerHTML = mdToHtml(m.c);
    if (m.detail) {
      el.querySelector(".rows").innerHTML = detailCard(m.detail);
      bindDetail(el);
    } else if (m.rows && m.rows.length) {
      el.querySelector(".rows").innerHTML = rowsTable(m.rows, m.total);
      bindCid(el);
    }
    if (m.file && m.file.url) el.querySelector(".files").innerHTML = fileCard(m.file);
    addCopy(el, m.c, lastQ);
    wrap.appendChild(el);
  });
  scrollBottom();
}

const EXAMPLES = [
  ["有多少份逾期合同", "按池、按片区分别列出金额"],
  ["润达池龙岗片区前 10 个合同", "列成表，点编号能跳台账"],
  ["把 001 的甲方改成…", "改数据前会先让你确认"],
  ["诉讼时效中断有哪些法定事由", "查知识库原文"],
];
function emptyState() {
  const d = document.createElement("div");
  d.className = "empty";
  d.innerHTML = "<h1>问台账，或者直接让它改</h1>" +
    "<p>它真的会去查数据、调接口；改数据前会先让你确认。</p>" +
    '<div class="examples">' + EXAMPLES.map(([a, b]) =>
      `<div class="ex"><b>${esc(a)}</b><span>${esc(b)}</span></div>`).join("") + "</div>";
  d.querySelectorAll(".ex").forEach((el, i) => el.addEventListener("click", () => {
    $("#input").value = EXAMPLES[i][0];
    send();
  }));
  return d;
}

function scrollBottom() {
  const t = $("#thread");
  t.scrollTop = t.scrollHeight;
}

/* ---------------- 发送 ---------------- */
async function send() {
  if (BUSY) return;
  const text = $("#input").value.trim();
  if (!text) return;
  const s = curSession();
  // 历史必须带上去：不带的话模型每一轮都是"失忆"的 ——
  // 实测「我要龙岗区的所有合同」→ 它问哪个池 → 用户答"润达" → 它又问"你要哪个区"。
  // 历史要**先洗一遍**：本地存着早期版本说过的"界面已渲染/点卡片"，
  // 模型会把这些当范例照着说（2026-12-09 实测）。发之前把这类句子剔掉。
  const hist = s.msgs.slice(-12).map(m => ({
    role: m.r === "user" ? "user" : "assistant",
    content: m.r === "user" ? m.c : stripUiClaims(m.c),
  }));
  if (!s.msgs.length) s.title = text.slice(0, 18) + (text.length > 18 ? "…" : "");
  s.msgs.push({ r: "user", c: text });
  s.ts = Date.now();
  saveSessions(); renderConvList();

  const wrap = $("#wrap");
  if (wrap.querySelector(".empty")) wrap.innerHTML = "";
  wrap.appendChild(bubbleUser(text));
  $("#input").value = "";
  autoGrow();
  $("#top-title").textContent = s.title;

  const bot = botShell();
  wrap.appendChild(bot);
  const stepsEl = bot.querySelector(".steps");
  const rowsEl = bot.querySelector(".rows");
  const fileEl = bot.querySelector(".files");
  const sayEl = bot.querySelector(".say");
  const cardEl = bot.querySelector(".card");
  step(stepsEl, "正在理解你的问题…", "live");
  scrollBottom();

  BUSY = true;
  $("#send").disabled = true;
  const t0 = Date.now();
  let finalText = "";
  let wd = null;              // 看门狗定时器（finally 里要清，必须在 try 外声明）

  try {
    // 看门狗（2026-12-10 线上"卡住"）：模型或网络卡死时，流可能**静默断掉**，
    // 前端拿不到 final，转圈就永远停在那里。这里盯着"多久没新事件"：
    //   45 秒 → 把进行中的步骤改成"仍在等待"；180 秒 → 主动掐断并报错可重试。
    const AC = new AbortController();
    let lastEvt = Date.now();
    let gotFinal = false;
    wd = setInterval(() => {
      const idle = Date.now() - lastEvt;
      const live = stepsEl.querySelector(".step.live");
      if (idle > 45000 && live) live.textContent = "模型响应较慢，仍在等待…（" + Math.round(idle / 1000) + "s）";
      if (idle > 180000) AC.abort();
    }, 5000);

    const resp = await fetch(API.chat, {
      method: "POST", headers: { "Content-Type": "application/json" },
      signal: AC.signal,
      // 固定 DeepSeek：智能体靠原生工具调用干活，连接器通道不支持 function calling，
      // 用它会出现"没调工具却声称已生成文件"的幻觉。
      body: JSON.stringify({ message: text, stream: true, history: hist,
                             provider: "deepseek" }),
    });
    if (resp.status === 401) { location.href = "/login"; return; }
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        let evt; try { evt = JSON.parse(line); } catch (e) { continue; }
        lastEvt = Date.now();
        if (evt.type === "ping") continue;      // 心跳：只用来续命，不显示
        if (evt.type === "call") {
          const live = stepsEl.querySelector(".step.live");
          if (live) { live.classList.remove("live"); live.classList.add("ok"); }
          step(stepsEl, "调用「" + toolName(evt.tool) + "」…", "live");
        } else if (evt.type === "result") {
          const live = stepsEl.querySelector(".step.live");
          if (live) {
            live.classList.remove("live");
            live.classList.add(evt.ok ? "ok" : "warn");
            if (!evt.ok) live.textContent += "（没成功）";
          }
        } else if (evt.type === "detail") {
          // 单份合同：整块详情卡，整轮不画表格
          rowsEl.innerHTML = detailCard(evt.data || {});
          bindDetail(rowsEl);
          bot._detail = evt.data || {};
          bot._rows = null;
        } else if (evt.type === "rows" && evt.rows && evt.rows.length) {
          rowsEl.innerHTML = rowsTable(evt.rows, evt.total);
          bindCid(rowsEl);
          bot._rows = evt.rows; bot._total = evt.total;
        } else if (evt.type === "file") {
          if (evt.url) {
            bot._file = { url: evt.url, filename: evt.filename, rows: evt.rows };
            fileEl.insertAdjacentHTML("beforeend", fileCard(evt));
          }
        } else if (evt.type === "final") {
          gotFinal = true;
          handleFinal(evt.data || {}, bot, stepsEl, sayEl, cardEl, t0, text);
        }
      }
    }
    if (!gotFinal) {
      // 连接被掐断（代理超时/网络抖动）时，流会"正常结束但没有 final"
      throw new Error("连接中断：这次没有等到结果，点重试再发一次");
    }
  } catch (e) {
    const live = stepsEl.querySelector(".step.live");
    if (live) live.classList.remove("live");
    step(stepsEl, e && e.name === "AbortError" ? "超时" : "中断", "warn");
    sayEl.innerHTML = '<div class="err">'
      + esc(e && e.name === "AbortError" ? "等了 3 分钟没有响应，已停止。" : ("出错了：" + e.message))
      + '</div><div class="err-acts"><button class="act act-retry" type="button">重发</button></div>';
    const _rb = sayEl.querySelector(".act-retry");
    if (_rb) _rb.addEventListener("click", () => {
      if (BUSY) return;
      $("#input").value = text;
      send();
    });
  } finally {
    clearInterval(wd);
    BUSY = false;
    $("#send").disabled = false;
    scrollBottom();
  }

  const sayText = sayEl.innerText.trim();
  if (sayText) {
    finalText = sayEl.querySelector(".md") ? sayEl.querySelector(".md").dataset.md || "" : "";
    if (!finalText) finalText = sayText;
  }
}

function handleFinal(d, bot, stepsEl, sayEl, cardEl, t0, question) {
  const live = stepsEl.querySelector(".step.live");
  if (live) { live.classList.remove("live"); live.classList.add("ok"); }
  const secs = ((Date.now() - t0) / 1000).toFixed(1);

  if (d.needs_confirmation) {
    step(stepsEl, "需要你确认", "done");
    if (d.text && d.text.indexOf("属于不可逆操作") < 0) sayEl.innerHTML = mdToHtml(d.text);
    renderConfirm(cardEl, d, sayEl);
    return;
  }
  if (d.needs_choice) {
    step(stepsEl, "有多份匹配", "done");
    const items = (d.candidates || []).map(c =>
      `<li><b>${esc(c.pool || "")}</b> · ${esc(c.contract_id)} · ${esc(c.name || "")}</li>`).join("");
    sayEl.innerHTML = mdToHtml("这个编号在两个池里都有，请说明看哪一份：") + "<ul>" + items + "</ul>";
    return;
  }
  if (d.ok) {
    step(stepsEl, "完成 · " + secs + " 秒", "done");
    sayEl.innerHTML = mdToHtml(d.text || "（没有内容）");
    addCopy(bot, d.text || "", question);
    const s = curSession();
    // 文件/表格挂在消息元素上（send 与 handleFinal 是两个函数，不能共用局部变量）
    s.msgs.push({ r: "bot", c: d.text || "", file: bot._file || null,
                  rows: bot._rows || null, total: bot._total || null,
                  detail: bot._detail || null });
    saveSessions();
    return;
  }
  step(stepsEl, "没完成", "warn");
  sayEl.innerHTML = '<div class="err">' + esc(d.error || "没得到结果") + "</div>";
}

function renderConfirm(cardEl, d, sayEl) {
  const p = d.pending || {};
  const a = p.args || {};

  // 卡片头/按钮文案按动作区分：删除是不可逆的，按钮就该写"确认删除"
  let hd = "需要你确认后才会执行" + (p.title ? "：" + esc(p.title) : "");
  let okText = "确认执行";
  let body = "";

  if (p.tool === "contract_delete") {
    hd = "需要你确认后才会删除";
    okText = "确认删除";
    body = `<div class="sub">合同 <b>${esc(a.contract_id || "")}</b>`
      + (a.pool ? "（" + esc(poolNameOf(a.pool)) + "）" : "") + `</div>`
      + `<div class="sub">会连同它的应收节点与收款明细一起删除，<b>不可恢复</b>。</div>`
      + (a.reason ? `<div class="sub">原因：${esc(a.reason)}</div>` : "");
  } else if (p.tool === "contract_edit" && a.changes) {
    body = `<div class="sub">合同 <b>${esc(a.contract_id || "")}</b></div><ul>` +
      Object.keys(a.changes).map(k =>
        `<li>${esc(FIELD_CN[k] || k)} → <b>${esc(a.changes[k])}</b></li>`).join("") + "</ul>";
  } else if (p.tool === "nodes_set" && Array.isArray(a.nodes)) {
    body = `<div class="sub">合同 <b>${esc(a.contract_id || "")}</b>，共 ${a.nodes.length} 个节点</div><ul>` +
      a.nodes.map(n => `<li><b>${esc(n.desc || "")}</b> ${esc(n.amount || "")} 元</li>`).join("") + "</ul>";
  } else if (p.tool === "node_delete") {
    body = `<div class="sub">合同 <b>${esc(a.contract_id || "")}</b>，删除节点 <b>${esc(a.node_id || "")}</b></div>`;
  } else if (p.tool === "node_attach_delete") {
    body = `<div class="sub">合同 <b>${esc(a.contract_id || "")}</b> 节点 <b>${esc(a.node_id || "")}</b>` +
           `${a.file_name ? "，凭证 " + esc(a.file_name) : "（全部凭证）"}</div>`;
  } else {
    body = "<pre>" + esc(JSON.stringify(a, null, 2)) + "</pre>";
  }
  cardEl.innerHTML =
    `<div class="confirm">
       <div class="confirm-hd">${hd}</div>
       <div class="confirm-bd">${body}</div>
       <div class="confirm-ft">
         <button class="btn-ok" type="button">${okText}</button>
         <button class="btn-no" type="button">取消</button>
         <span class="ttl">5 分钟内有效</span>
       </div>
     </div>`;
  const ok = cardEl.querySelector(".btn-ok");
  const no = cardEl.querySelector(".btn-no");
  no.addEventListener("click", () => { cardEl.innerHTML = '<div class="sub">已取消，没有改动任何数据。</div>'; });
  ok.addEventListener("click", async () => {
    ok.disabled = true; no.disabled = true; ok.textContent = "执行中…";
    try {
      const r = await fetch(API.confirm, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm_token: d.confirm_token }),
      }).then(x => x.json());
      if (r && r.ok) {
        const bad = ((r.verify || {}).checks || []).filter(c => !c.same);
        cardEl.innerHTML = `<div class="done">已执行${bad.length ? "，但回读对不上：" + esc(bad.map(c => c.field).join("、")) : "，并已回读核对"}</div>` +
          (r.note ? `<div class="sub">${esc(r.note)}</div>` : "");
        const s = curSession();
        s.msgs.push({ r: "bot", c: "已执行「" + (p.title || "操作") + "」并回读核对。" });
        saveSessions();
      } else {
        cardEl.innerHTML = '<div class="err">没执行成功：' + esc((r && r.error) || "未知原因") + "</div>";
        ok.disabled = false; no.disabled = false; ok.textContent = "确认执行";
      }
    } catch (e) {
      cardEl.innerHTML = '<div class="err">执行失败：' + esc(e.message) + "</div>";
      ok.disabled = false; ok.textContent = "确认执行";
    }
    scrollBottom();
  });
}

/* ---------------- 输入框 ---------------- */
function autoGrow() {
  const ta = $("#input");
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 180) + "px";
}

/* ---------------- 启动 ---------------- */
(async function boot() {
  try {
    const me = await fetch(API.me).then(r => r.json());
    const u = (me && me.user) || {};
    if (!u.user_id && !u.account) { location.href = "/login"; return; }
    UID = u.user_id || u.account || "";
    $("#who").textContent = (u.name || u.owner_key || "已登录") + " · " + (me.role_cn || u.role || "");
  } catch (e) {
    location.href = "/login";
    return;
  }
  try {
    const ps = await fetch("/api/pools").then(r => r.json());
    (ps.pools || []).forEach(p => { POOL_NAMES[p.key] = p.name || p.key; });
  } catch (e) {}
  loadSessions();
  renderConvList();
  renderThread();
  if (!SESSIONS.length) newSession();

  $("#btn-new").addEventListener("click", () => { newSession(); $("#side").classList.remove("open"); });
  $("#btn-clear").addEventListener("click", () => {
    if (!window.confirm("清空当前对话？")) return;
    const s = curSession(); s.msgs = []; s.title = "新对话";
    saveSessions(); renderConvList(); renderThread();
  });
  $("#send").addEventListener("click", send);
  $("#input").addEventListener("input", autoGrow);
  $("#input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  const sel = $("#sel-provider");
  if (sel) {
    sel.value = "deepseek";
    sel.disabled = true;
    sel.title = "智能体需要工具调用能力，固定使用 DeepSeek";
  }
  $("#btn-menu").addEventListener("click", () => $("#side").classList.toggle("open"));
  $("#thread").addEventListener("click", () => $("#side").classList.remove("open"));
})();
