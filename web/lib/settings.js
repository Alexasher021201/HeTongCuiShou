/* 合同催收系统 · 系统与设置（2026-12-14 从 app.js 抽出，阶段二第三个视图）
 * 上半：设置加载/保存（模型通道 / 向量 / Provider 探测 / 我方信息）。
 * 下半：权限分配（账号增删改、角色、片区）。
 * 依赖 base.js（$）、columns.js；api/toast/dlgAsk 是运行时调用。
 * 含 3 处顶层事件绑定（wb-test / ds-test / pv-refresh），加载时执行 ——
 * index.html 里放在 app.js 之前、body 末尾。*/
"use strict";
/* ---------------- 系统与设置 ----------------
 * DeepSeek/ima 凭证存 runtime/config.json（服务端读写，前端只回显掩码）；
 * Provider 健康探测 + 模型调用审计（原「S3 外发拦截/脱敏统计」已随脱敏功能删除，2026-10-16）。 */
async function loadSettings() {
  // 2026-11-10：企业管理员也能进「系统与设置」，但云端模型/ima/WorkBuddy 三个页面
  // 是超管专属（非超管会被移除）。元素不在就别发请求 —— 否则 /api/settings 403
  // 会弹一条「设置加载失败」，看着像坏了。
  if (!$("#cfg-ds-key")) return;
  try {
    const d = await api("/api/settings");
    const c = d.config;
    $("#cfg-ds-key").value = ""; $("#cfg-ds-key").placeholder = c.deepseek._set ? "已配置（" + c.deepseek.api_key + "），留空不修改" : "sk-…";
    $("#cfg-ds-id").value = c.deepseek.account_id || "";
    $("#cfg-ds-base").value = c.deepseek.base_url || "";
    $("#cfg-ds-model").value = c.deepseek.model || "deepseek-v4.1-flash";
    // 2026-11-25 新增三项：输出长度 / 思考模式 / 温度（原来界面上根本没有，报错却让人来这儿改）
    $("#cfg-ds-maxtok").value = c.deepseek.max_tokens || 8192;
    $("#cfg-ds-temp").value = (c.deepseek.temperature === undefined || c.deepseek.temperature === null)
      ? 0.3 : c.deepseek.temperature;
    $("#cfg-ds-think").value = c.deepseek.thinking ? "1" : "0";
    $("#cfg-ima-cid").value = c.ima.client_id || "";
    $("#cfg-ima-key").value = ""; $("#cfg-ima-key").placeholder = c.ima.api_key ? "已配置，留空不修改" : "";
    // WorkBuddy 自定义连接器回显（密钥只回显掩码，留空不修改）
    const wb = c.workbuddy || {};
    $("#cfg-wb-endpoint").value = wb.endpoint || "";
    $("#cfg-wb-key").value = ""; $("#cfg-wb-key").placeholder = wb._set ? "已配置（" + wb.api_key + "），留空不修改" : "宿主平台签发 Token";
    $("#cfg-wb-model").value = wb.model || "";
    $("#cfg-wb-auth").value = wb.auth_style || "bearer";
    $("#cfg-wb-enabled").value = wb.enabled ? "1" : "0";
    // 2026-11-30：`#wb-rail-*` / `#model-rail-*` 那 8 段回显删除 —— 那些右栏元素在
    // 设置页改版（1.2.187 合并 WorkBuddy、1.2.177 重排）时就没了，每次加载都在
    // `$("#...")` 拿到 null 后跳过，属于纯死代码。状态现在只写 `#ds-meta` / `#wb-meta`。
    // 2026-11-28：AI 行为参数（超时 / 检索片段 / 历史条数）+ WorkBuddy 超时
    const _ai = c.ai || {};
    const _put = (id, v) => { const el = $(id); if (el) el.value = v; };
    _put("#cfg-ai-timeout", _ai.timeout != null ? _ai.timeout : 180);
    _put("#cfg-ai-topk", _ai.top_k != null ? _ai.top_k : 3);
    _put("#cfg-ai-history", _ai.history != null ? _ai.history : 16);
    _put("#cfg-wb-timeout", (c.workbuddy || {}).timeout != null ? c.workbuddy.timeout : 180);
    // 2026-11-28：通道头右侧的一句话状态（模型通道页重设计后，状态从右栏搬到通道头）
    const _dsMeta = $("#ds-meta");
    if (_dsMeta) _dsMeta.textContent = (c.deepseek._set ? "已配置" : "未配置")
      + " · " + (c.deepseek.model || "—")
      + " · " + (c.deepseek.max_tokens || 8192) + " tokens";
    const _wbMeta = $("#wb-meta");
    if (_wbMeta) _wbMeta.textContent = (wb.enabled ? "已启用" : "停用")
      + " · " + (wb._set ? "凭证已配置" : "未配置凭证")
      + " · " + (wb.model || "平台默认");
    const imaConfigured = !!(c.ima.client_id || c.ima.api_key);
    const imaRailState = $("#ima-rail-state");
    if (imaRailState) imaRailState.textContent = imaConfigured ? "已配置" : "未配置";
    refreshProviders();
    kbStatus();          // 向量通道状态（本地索引 + ima 凭证）
  } catch (e) { toast("设置加载失败: " + e.message, "err"); }
}

/* 2026-11-28：设置页拆成独立页面后，保存也按页拆。
 * save_cfg 会合并嵌套字典、跳过空串，所以只发当前页的段是安全的。
 * 以前「保存全部设置」在云端模型卡里，点一下会连 WorkBuddy/ima 一起保存；现在不会了。 */
function deepseekSettingsBody() {
  const body = {deepseek: {}};
  if (!$("#cfg-ds-key")) return body;
  if ($("#cfg-ds-key").value.trim()) body.deepseek.api_key = $("#cfg-ds-key").value.trim();
  body.deepseek.account_id = $("#cfg-ds-id").value.trim();
  body.deepseek.base_url = $("#cfg-ds-base").value.trim();
  body.deepseek.model = $("#cfg-ds-model").value.trim();
  // 输出长度 / 思考模式 / 温度。空着不发（服务端 save_cfg 跳过空串，保留原值）；
  // 思考模式是布尔，false 也要发 —— 否则关掉思考在界面上永远保存不上。
  const mt = parseInt(($("#cfg-ds-maxtok").value || "").trim(), 10);
  if (mt > 0) body.deepseek.max_tokens = Math.max(512, Math.min(mt, 32768));
  const tp = parseFloat(($("#cfg-ds-temp").value || "").trim());
  if (!isNaN(tp)) body.deepseek.temperature = Math.max(0, Math.min(tp, 2));
  body.deepseek.thinking = $("#cfg-ds-think").value === "1";
  // AI 行为参数单独一段（cfg.ai），与 deepseek 平级；空值不发，保留原配置
  const _num = (id) => { const el = $(id); return el ? parseInt((el.value || "").trim(), 10) : NaN; };
  const _to = _num("#cfg-ai-timeout"), _tk = _num("#cfg-ai-topk"), _hs = _num("#cfg-ai-history");
  body.ai = {};
  if (_to > 0) body.ai.timeout = Math.max(30, Math.min(_to, 600));
  if (_tk > 0) body.ai.top_k = Math.max(1, Math.min(_tk, 10));
  if (_hs > 0) body.ai.history = Math.max(4, Math.min(_hs, 40));
  return body;
}

function workbuddySettingsBody() {
  const body = {workbuddy: {}};
  if (!$("#cfg-wb-endpoint")) return body;
  body.workbuddy.endpoint = $("#cfg-wb-endpoint").value.trim();
  if ($("#cfg-wb-key").value.trim()) body.workbuddy.api_key = $("#cfg-wb-key").value.trim();
  body.workbuddy.model = $("#cfg-wb-model").value.trim();
  body.workbuddy.auth_style = $("#cfg-wb-auth").value;
  body.workbuddy.enabled = $("#cfg-wb-enabled").value === "1";
  const _wto = parseInt((($("#cfg-wb-timeout") || {}).value || "").trim(), 10);
  if (_wto > 0) body.workbuddy.timeout = Math.max(30, Math.min(_wto, 600));
  return body;
}

function imaSettingsBody() {
  const body = {ima: {}};
  if (!$("#cfg-ima-cid")) return body;
  body.ima.client_id = $("#cfg-ima-cid").value.trim();
  if ($("#cfg-ima-key").value.trim()) body.ima.api_key = $("#cfg-ima-key").value.trim();
  return body;
}

async function saveSettingsPage(kind, btn, tip) {
  const body = kind === "model" ? deepseekSettingsBody()
    : kind === "wb" ? workbuddySettingsBody()
    : imaSettingsBody();
  const old = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    await api("/api/settings", body);
    toast("设置已保存（runtime/config.json）", "ok");
    if (tip) tip.textContent = "已保存";
    loadSettings();
  } catch (e) {
    toast(e.message, "err");
    if (tip) tip.textContent = e.message;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

// 2026-11-28：设置页取消灰字提示条，保存结果统一用 toast；这里第三列不再指向元素。
const SETTINGS_SAVE_BUTTONS = [
  ["#cfg-save-model", "model", null],
  ["#cfg-save-wb", "wb", "#wb-save-tip"],
  ["#cfg-save-ima", "ima", null],
];
SETTINGS_SAVE_BUTTONS.forEach(function (row) {
  const btn = $(row[0]);
  if (btn) btn.addEventListener("click", function () {
    saveSettingsPage(row[1], btn, $(row[2]));
  });
});
// （原「手打输入脱敏开关」的绑定已随脱敏功能一并删除，2026-10-16）
// WorkBuddy 连接器连通性测试（真实发一条 hi，走 /api/settings/workbuddy_test）
// 2026-11-30：原来写 `$("#wb-tip").textContent`，而 `#wb-tip` 早在 1.2.182 删灰字小条时
// 一起删掉了 —— 点「测试连接」第一行就抛 TypeError（接口根本没发出去）。
// 结果改走 toast，与下面 ds-test 同一套。
$("#wb-test").addEventListener("click", async () => {
  toast("正在测试连接…");
  try {
    const r = await api("/api/settings/workbuddy_test", {});
    if (r.ok) toast(`连接成功 · ${r.model} · ${r.latency_ms} ms`, "ok");
    else toast("失败：" + String(r.error || "").replace(/\n/g, " ").slice(0, 160), "err");
  } catch (e) { toast("失败：" + e.message, "err"); }
});
// 2026-11-28：设置页不再留灰字小条（用户「这种小字也要删」），
// 测试结果改走 toast；顶栏的模型状态与延迟照旧更新。
$("#ds-test").addEventListener("click", async () => {
  toast("正在测试连接…");
  try {
    const r = await api("/api/settings/test", {});
    if (r.ok) toast(`连接成功 · ${r.model} · ${r.latency_ms} ms`, "ok");
    else toast("失败：" + String(r.error || "").replace(/\n/g, " ").slice(0, 160), "err");
    $("#status-model").textContent = r.ok ? "模型在线" : "模型离线";
    $("#status-latency").textContent = (r.latency_ms || "--") + " ms";
  } catch (e) { toast("失败：" + e.message, "err"); }
});
$("#pv-refresh").addEventListener("click", refreshProviders);
async function refreshProviders() {
  // 2026-10-24：非经营部/超管没有设置页（#view-settings 整块被 caps 移除），
  // 本函数操作的元素全部不存在 —— 原来会在 catch 里再访问 $("pv-tip") 的 null，
  // 变成未捕获的 Promise rejection，并把真实错误信息吞掉。
  if (!$("#pv-tip")) return;
  $("#pv-tip").textContent = "探测中…";
  try {
    const d = await api("/api/providers");
    // ⚠️ 关键：`/api/me` 的 caps 回调可能在上面这个 await 期间把 #view-settings 整块移除
    // （非经营部/超管）。开头那一次判空挡不住这个时序，必须在 await 之后再判一次，
    // 否则下面的 $("#pv-tip") 全是 null → 未捕获 rejection。
    if (!$("#pv-tip")) return;
    // 状态中文化 + 着色：正常=绿；未启用/未配置端点=灰（不算故障）；其余=红
    const stMap = { UP: "正常", DISABLED: "未启用", NO_ENDPOINT: "未配置端点", DOWN: "故障" };
    const nameMap = { workbuddy: "WorkBuddy 平台通道",
                      deepseek_local: "DeepSeek 本地通道",
                      deepseek_cloud: "DeepSeek 云端通道" };
    const mutedStates = ["DISABLED", "NO_ENDPOINT"];
    // 2026-11-28 减法版：状态 = 圆点 + 文字，不再用彩色胶囊 + 图例。
    // 颜色只落在 6px 的圆点上，文字保持可读深灰 —— 一屏只有一个颜色焦点。
    const dotCls = (s) => s === "UP" ? "up" : (mutedStates.includes(s) ? "idle" : "bad");
    const cellOf = (status) =>
      `<span class="st-dot ${dotCls(status)}"><i></i>${esc(stMap[status] || status)}</span>`;
    const ms = (v) => (v ? v + " ms" : "—");
    const channels = Object.entries(d.health || {}).map(([n, v]) => ({
      name: nameMap[n] || n, status: v.status, latency: v.latency_ms,
      note: v.error || (v.status === "DISABLED" ? "仅设计声明，未接入主链路"
        : v.status === "NO_ENDPOINT" ? "未填写端点地址" : "")}));
    channels.push({name: "DeepSeek 云端（对话/起草）", status: d.deepseek.ok ? "UP" : "DOWN",
      latency: d.deepseek.latency_ms, note: d.deepseek.error || d.deepseek.model || ""});
    if (d.workbuddy) {
      const w = d.workbuddy;
      channels.push({name: "WorkBuddy 自定义连接器", status: w.status,
        latency: w.latency_ms, note: w.error || "可选备用通道，不用可忽略"});
    }
    const rows = channels.map((c) => [esc(c.name), cellOf(c.status), ms(c.latency), esc(c.note)]);
    const okN = channels.filter((c) => c.status === "UP").length;
    const idleN = channels.filter((c) => mutedStates.includes(c.status)).length;
    const badN = channels.length - okN - idleN;
    $("#pv-table").innerHTML = tableHtml(["服务渠道", "状态", "延迟", "说明"], rows);
    $("#pv-tip").textContent = "上次探测 " + new Date().toLocaleTimeString();
    const ok = d.deepseek && d.deepseek.ok;
    $("#status-model").textContent = ok ? "模型在线" : "模型离线";
    $("#status-provider").textContent = "DeepSeek";
    const a = await api("/api/audit");
    // 今日用量：服务端按审计记录 ts 的日期前缀统计；老响应无 today 字段时兜底为 0
    const st = a.stats || {};
    const td = st.today || {calls: 0, failed: 0, tokens_in: 0, tokens_out: 0};
    const fmt = (n) => Number(n || 0).toLocaleString();
    const bad = Number(st.failed || 0);
    // 2026-11-28：右栏摘要只报一次数。原来「4 张 KPI + 表内徽标 + 健康条 + 两处脚注」
    // 把同一个 5 条通道说了四遍 —— 这是那页看着乱的主因，别再长回来。
    const put = (id, v) => { const el = $(id); if (el) el.textContent = v; };
    put("#pv-n-total", `${channels.length} 条`);
    put("#pv-n-ok", `${okN} 条`);
    put("#pv-n-idle", `${idleN} 条`);
    put("#pv-n-bad", `${badN} 条`);
    put("#pv-n-calls", `${fmt(st.calls)} 次`);
    put("#pv-n-today", `${fmt(td.calls)} 次`);
    put("#pv-n-tokens", `${fmt(st.tokens_in)} / ${fmt(st.tokens_out)}`);
    put("#pv-count", `共 ${channels.length} 条通道${bad ? ` · 历史失败 ${bad} 次` : ""}`);
    // 最近调用：审计文件里的真记录（后端只回最后 20 条），不造指标。
    const recs = (a.rows || []).slice(-8).reverse();
    if ($("#pv-recent")) {
      $("#pv-recent").innerHTML = recs.length
        ? `<table>` + tableHtml(
            ["时间", "模型", "输入", "输出", "结果"],
            recs.map((r) => [
              esc(String(r.ts || "").replace("T", " ").slice(0, 16)),
              esc(r.model || r.provider || "—"),
              fmt(r.tokens_in), fmt(r.tokens_out),
              r.ok === false ? '<span class="st-dot bad"><i></i>失败</span>'
                             : '<span class="st-dot up"><i></i>成功</span>']))
          + `</table>`
        : '<p class="muted" style="margin:0">还没有调用记录。发起一次 AI 问答或起草文书后，这里会出现。</p>';
    }
  } catch (e) { if ($("#pv-tip")) $("#pv-tip").textContent = "探测失败: " + e.message; }
}


/* ---------------------------------- 权限分配 ---------------------------------- */
let USR = { users: [], roles: [], zones: [], status_cn: {},
            companies: [], is_super: false, my_company_id: "" };
let USR_ZONES_NEW = new Set();

/* 表格里每个账号的片区：固定式多选下拉（2026-11-23 用户口径：映射框右边是下拉，
 * 可选已有的也能自己填；自己填的新值存进合同后后端自动纳入字典，这里下次就有了）。
 * 某账号绑定的片区若暂时没有合同在用，`zoneMultiHtml` 会把已绑定值补进候选，
 * 配置不会因为「数据里暂时没有」被冲掉。 */
function usrZoneChips(selected, uid) {
  return zoneMultiHtml(uid, selected || []);
}

function usrCompanyName(cid) {
  if (!cid) return "跨企业";
  const c = (USR.companies || []).find(function (x) { return x.id === cid; });
  return c ? c.name : cid;
}

/* 2026-11-10 企业维护：只有超管看得到；能停用/启用、能删（后端只允许删空企业） */
function usrRenderCompanies() {
  const box = $("#usr-company-box"), list = $("#usr-company-list");
  if (!box || !list) return;
  box.style.display = USR.is_super ? "" : "none";
  if (!USR.is_super) { list.innerHTML = ""; return; }
  const cos = USR.companies || [];
  if (!cos.length) { list.innerHTML = '<span class="muted">还没有企业</span>'; return; }
  list.innerHTML = cos.map(function (c) {
    const off = !!c.status && c.status !== "active";
    const cnt = [];
    if (c.contracts) cnt.push(c.contracts + " 合同");
    if (c.users) cnt.push(c.users + " 账号");
    if (c.pools) cnt.push(c.pools + " 个池");
    return '<span class="usr-co' + (off ? " is-off" : "") + '" data-co="' + esc(c.id) + '">'
      + '<b>' + esc(c.name) + '</b>'
      + '<span class="muted">（' + (cnt.length ? cnt.join(" / ") : "空企业") + '）</span>'
      + (off ? ' <span class="role-tag">已停用</span>' : '')
      + ' <button class="btn" type="button" data-cstat="' + esc(c.id) + '">' + (off ? "启用" : "停用") + '</button>'
      + ' <button class="btn" type="button" data-cdel="' + esc(c.id) + '" style="color:var(--danger)">删除</button>'
      + '</span>';
  }).join('<span class="muted"> &nbsp;|&nbsp; </span>');
}

function usrRender() {
  // 2026-11-23：片区候选只有一个来源 —— 后端 /api/users 的 `zones`（= `_zone_values()`）。
  // 设置页与台账页谁后渲染谁刷新它，两边永远是同一份数据，前端不另存清单。
  if (Array.isArray(USR.zones)) ZONES_LIST = USR.zones.slice();
  // 2026-11-10 多企业：超管建账号时要选企业；企业管理员自动落在本企业，下拉不显示
  const csel = $("#usr-company");
  const cfield = $("#usr-company-field");
  if (cfield) cfield.style.display = USR.is_super ? "" : "none";
  if (csel) {
    if (USR.is_super) {
      csel.style.display = "";
      csel.innerHTML = '<option value="">（不归属企业）</option>'
        + USR.companies.map(function (c) {
            return '<option value="' + esc(c.id) + '">' + esc(c.name) + '</option>';
          }).join("");
      if (USR.my_company_id) csel.value = USR.my_company_id;
    } else {
      csel.style.display = "none";
    }
  }
  const cadd = $("#usr-company-add");
  if (cadd) cadd.style.display = USR.is_super ? "" : "none";
  usrRenderCompanies();
  const setKpi = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  setKpi("#perm-kpi-users", (USR.users || []).length);
  setKpi("#perm-kpi-companies", (USR.companies || []).length);
  setKpi("#perm-kpi-zones", (USR.zones || []).length);
  const box = $("#usr-zones");
  if (box) {
    box.innerHTML = '<span class="muted" style="margin-right:6px">片区（仅片区经理需要）：</span>'
      + zoneMultiHtml("", Array.from(USR_ZONES_NEW), "nzone");
  }
  const tb = $("#usr-table");
  if (!tb) return;
  const head = '<thead><tr><th>姓名</th><th>登录账号</th><th>身份</th><th>企业</th><th>片区</th>'
    + '<th title="台账 contracts.owner 列里对应的名字，权限就按它匹配；留空即用姓名">台账归属名</th>'
    + '<th>状态</th><th>操作</th></tr></thead>';
  const rows = USR.users.length ? USR.users.map(function (u) {
    const st = u.status === "active" ? "正常" : (USR.status_cn[u.status] || u.status);
    return '<tr data-urow="' + esc(u.user_id) + '">'
      + '<td><input type="text" data-f="name" value="' + esc(u.name) + '" style="width:100px"></td>'
      + '<td><input type="text" data-f="account" value="' + esc(u.account || "") + '" style="width:120px" placeholder="未设账号"></td>'
      + '<td><select data-f="role" data-uid="' + esc(u.user_id) + '">'
      + USR.roles.map(function (r) {
          return '<option value="' + esc(r.key) + '"' + (u.role === r.key ? " selected" : "") + '>' + esc(r.label) + '</option>';
        }).join("")
      + '</select></td>'
      + '<td>' + esc(usrCompanyName(u.company_id)) + '</td>'
      + '<td style="min-width:230px">'
      + ((u.role === "zone" || u.role === "clerk")
          ? usrZoneChips(u.zones, u.user_id)
          : '<span class="muted">不需要</span>')
      + '</td>'
      + '<td><input type="text" data-f="owner_key" value="'
      + esc(u.owner_key && u.owner_key !== u.name ? u.owner_key : "") + '" placeholder="' + esc(u.name) + '"'
      + ' title="台账 owner 列里对应的名字；留空=用姓名" style="width:100px"></td>'
      + '<td><span class="role-tag ' + esc(u.role) + '">' + esc(st) + '</span></td>'
      + '<td style="white-space:nowrap">'
      + '<button class="btn" type="button" data-usave="' + esc(u.user_id) + '">保存</button> '
      + '<button class="btn" type="button" data-upwd="' + esc(u.user_id) + '">重置密码</button> '
      + '<button class="btn" type="button" data-ustat="' + esc(u.user_id) + '">'
      + (u.status === "disabled" ? "启用" : "停用") + '</button> '
      + '<button class="btn" type="button" data-udel="' + esc(u.user_id) + '" style="color:var(--danger)">删除</button>'
      + '</td></tr>';
  }).join("")
    : '<tr><td colspan="8" class="muted" style="padding:18px;text-align:center">还没创建任何账号。上面填姓名 + 账号 + 初始密码后点「创建账号」。</td></tr>';
  tb.innerHTML = head + '<tbody>' + rows + '</tbody>';
}

async function usrLoad() {
  const tb = $("#usr-table");
  if (!tb) return;
  try {
    const d = await api("/api/users");
    USR = { users: d.users || [], roles: d.roles || [], zones: d.zones || [],
            status_cn: d.status_cn || {}, companies: d.companies || [],
            is_super: !!d.is_super, my_company_id: d.company_id || "" };
    usrRender();
  } catch (e) {
    // 浏览器 fetch 失败时只会抛 "Failed to fetch" 这种英文裸串，业务人员看不懂。
    // 2026-10-23 用户截图反馈：以为是功能坏了，其实是服务没启动。
    const raw = String(e && e.message || "");
    const msg = /failed to fetch|networkerror|load failed/i.test(raw)
      ? "连不上服务 —— 请确认「启动合同管理系统.bat」那个黑窗口还开着（地址 http://127.0.0.1:8771）"
      : (raw || "未知错误");
    tb.innerHTML = '<tbody><tr><td class="muted">读取失败：' + esc(msg) + '</td></tr></tbody>';
  }
}

function usrCollectRow(uid) {
  const tr = document.querySelector('[data-urow="' + uid + '"]');
  if (!tr) return null;
  const role = tr.querySelector('[data-f="role"]');
  const zones = Array.from(tr.querySelectorAll('input[data-uuid="' + uid + '"]:checked')).map(function (x) { return x.dataset.uzone; });
  const nm = tr.querySelector('[data-f="name"]');
  const ok = tr.querySelector('[data-f="owner_key"]');
  const ac = tr.querySelector('[data-f="account"]');
  return {
    user_id: uid,
    name: nm ? nm.value : "",
    account: ac ? ac.value : "",
    owner_key: ok ? ok.value : "",
    role: role ? role.value : "clerk",
    zones: zones,
  };
}

(function usrBind() {
  // 2026-11-10：超管建企业（企业管理员只能管本企业，不能建企业）
  const cadd = $("#usr-company-add");
  if (cadd) cadd.addEventListener("click", async function () {
    const name = prompt("新企业名称（建好后在右侧下拉里选中，再建该企业的「企业管理员」）");
    if (!name || !String(name).trim()) return;
    const r = await api("/api/company_save", { name: String(name).trim() });
    if (!r.ok) { alert(r.error || "创建失败"); return; }
    await usrLoad();
  });

  const add = $("#usr-add");
  if (add) add.addEventListener("click", async function () {
    const tip = $("#usr-tip");
    const row = {
      name: ($("#usr-name") || {}).value || "",
      role: ($("#usr-role") || {}).value || "clerk",
      // 2026-10-23 用户口径：「台账责任人名」这一栏对使用者是多余概念，创建时不再让填。
      // 传空串即可 —— 后端 users.py 有兜底：owner_key 为空时自动取姓名（owner_key_of）。
      // 个别台账里写法与姓名不同（如「张三（南山）」）的，到下方表格里该列再单独改。
      owner_key: "",
      account: ($("#usr-account") || {}).value || "",
      password: ($("#usr-password") || {}).value || "",
      zones: Array.from(USR_ZONES_NEW),
      // 2026-11-10：超管必须选企业；企业管理员后端强制本企业，这里传空也不影响
      company_id: USR.is_super ? (($("#usr-company") || {}).value || "") : USR.my_company_id,
    };
    if (!row.name.trim()) { if (tip) tip.textContent = "请先填姓名"; return; }
    if (!row.account.trim()) { if (tip) tip.textContent = "请填登录账号"; return; }
    if (String(row.password).length < 6) { if (tip) tip.textContent = "初始密码至少 6 位"; return; }
    try {
      const r = await api("/api/users_save", row);
      if (!r.ok) { if (tip) tip.textContent = r.error || "保存失败"; return; }
      if (tip) tip.textContent = "已创建账号：" + row.account + "（请把账号密码告诉本人）";
      ["#usr-name", "#usr-account", "#usr-password"].forEach(function (s) {
        const el = $(s); if (el) el.value = "";
      });
      USR_ZONES_NEW.clear();
      await usrLoad();
    } catch (e) { if (tip) tip.textContent = e.message; }
  });

  // 2026-11-10 企业维护：停用/启用、删除（只有超管能看到这些按钮）
  const cbox = $("#usr-company-box");
  if (cbox) cbox.addEventListener("click", async function (e) {
    const tip = $("#usr-tip");
    const st = e.target.closest("[data-cstat]");
    if (st) {
      const c = (USR.companies || []).find(function (x) { return x.id === st.dataset.cstat; });
      if (!c) return;
      const next = (c.status && c.status !== "active") ? "active" : "disabled";
      if (next === "disabled" && !confirm("停用「" + c.name + "」？\n停用后该企业所有账号立即无法登录，数据保留但在列表里不再出现。")) return;
      try {
        const r = await api("/api/company_save", { id: c.id, name: c.name, status: next });
        if (r && r.ok === false) { alert(r.error || "操作失败"); return; }
        if (tip) tip.textContent = "「" + c.name + "」已" + (next === "active" ? "启用" : "停用");
        await usrLoad();
      } catch (err) { alert(err.message); }
      return;
    }
    const del = e.target.closest("[data-cdel]");
    if (del) {
      const c = (USR.companies || []).find(function (x) { return x.id === del.dataset.cdel; });
      if (!c) return;
      const cnt = (c.contracts || 0) + (c.users || 0) + (c.pools || 0);
      if (cnt > 0) {
        alert("「" + c.name + "」下还有 " + (c.contracts || 0) + " 条合同、"
              + (c.users || 0) + " 个账号、 " + (c.pools || 0) + " 个池，不能删除。\n"
              + "请先迁走或清空这些数据，或改用「停用」。");
        return;
      }
      // 2026-11-10 用户口径：删企业要「二次输入 + 通知确认留痕」。
      // 第 1 步：在这里手动输入企业名；第 2 步：去右上角铃铛点「确认删除」才真删。
      const typed = prompt("删除企业「" + c.name + "」不可恢复。\n"
                         + "请手动输入企业名「" + c.name + "」确认：");
      if (typed == null) return;
      if (String(typed).trim() !== c.name) { alert("企业名对不上，已取消。"); return; }
      try {
        const r = await api("/api/company_del_request",
                            { id: c.id, confirm_name: String(typed).trim() });
        if (r && r.ok === false) { alert(r.error || "提交失败"); return; }
        if (tip) tip.textContent = r.message || "已提交，请到铃铛确认";
        alert((r.message || "已提交") + "\n\n（铃铛在右上角小喇叭：点「确认删除」才真正生效，点「取消」则作废）");
        await bellLoad();
        await usrLoad();
      } catch (err) { alert(err.message); }
    }
  });

  const zones = $("#usr-zones");
  if (zones) zones.addEventListener("change", function (e) {
    const cb = e.target.closest("input[data-nzone]");
    if (!cb) return;
    const role = ($("#usr-role") || {}).value || "clerk";
    // 项目负责人只能选一个片区（它只是新建数据时的默认片区，不影响可见范围）
    if (cb.checked && role === "clerk") {
      zones.querySelectorAll("input[data-nzone]").forEach(function (o) {
        if (o !== cb) o.checked = false;
      });
      USR_ZONES_NEW.clear();
    }
    if (cb.checked) USR_ZONES_NEW.add(cb.dataset.nzone); else USR_ZONES_NEW.delete(cb.dataset.nzone);
    // 上面可能直接改过别的 checkbox（项目负责人只能选一个），面板的 ✓ 要跟着重刷。
    zpRefresh(zones.querySelector("[data-zp]"));
  });

  // 2026-10-23 用户口径：超级管理员/经营部**不选片区**，只有片区经理/项目负责人才选。
  // 切换身份时立即显隐，避免"经营部建账号时还得面对一排片区复选框"。
  const roleSel = $("#usr-role");
  function usrSyncZoneUi() {
    const role = (roleSel || {}).value || "clerk";
    const need = (role === "zone" || role === "clerk");   // 企业管理员不看片区
    const box = $("#usr-zones"), field = $("#usr-zones-field");
    if (field) field.style.display = need ? "" : "none";
    if (box) box.style.display = need ? "" : "none";
    if (!need) USR_ZONES_NEW.clear();
  }
  if (roleSel) { roleSel.addEventListener("change", usrSyncZoneUi); usrSyncZoneUi(); }

  const tb = $("#usr-table");
  if (tb) tb.addEventListener("click", async function (e) {
    const sv = e.target.closest("[data-usave]");
    if (sv) {
      const uid = sv.dataset.usave;
      const row = usrCollectRow(uid);
      if (!row) return;
      const tip = $("#usr-tip");
      try {
        const r = await api("/api/users_save", row);
        if (tip) tip.textContent = r.ok ? (row.name + " 已保存") : (r.error || "保存失败");
        if (r.ok) await usrLoad();
      } catch (err) { if (tip) tip.textContent = err.message; }
      return;
    }
    const del = e.target.closest("[data-udel]");
    if (del) {
      if (!confirm("确定删除这个人的账号？删除后该账号立即失效、无法再登录。")) return;
      try {
        const r = await api("/api/users_delete", { user_id: del.dataset.udel });
        if (r && r.ok === false) { alert(r.error || "删除失败"); return; }
        await usrLoad();
      } catch (err) { alert(err.message); }
      return;
    }

    // 重置口令：管理员设新密码后把密码告诉本人
    const pw = e.target.closest("[data-upwd]");
    if (pw) {
      const uid = pw.dataset.upwd;
      const row = usrCollectRow(uid);
      if (!row) return;
      const p1 = prompt("给「" + (row.name || "该用户") + "」设置新密码（至少 6 位）：");
      if (p1 == null) return;
      if (String(p1).length < 6) { alert("密码至少 6 位"); return; }
      row.password = p1;
      try {
        const r = await api("/api/users_save", row);
        const tip = $("#usr-tip");
        if (tip) tip.textContent = r.ok ? "密码已重置，请告知本人" : (r.error || "重置失败");
      } catch (err) { alert(err.message); }
      return;
    }

    // 停用 / 启用
    const st = e.target.closest("[data-ustat]");
    if (st) {
      const uid = st.dataset.ustat;
      const u = (USR.users || []).find(function (x) { return x.user_id === uid; });
      if (!u) return;
      const next = u.status === "disabled" ? "active" : "disabled";
      try {
        await api("/api/users_save", { user_id: uid, name: u.name, role: u.role,
                                       zones: u.zones, owner_key: u.owner_key,
                                       account: u.account, status: next });
        await usrLoad();
      } catch (err) { alert(err.message); }
    }
  });
})();

