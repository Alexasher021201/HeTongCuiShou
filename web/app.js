/* 合同管理与催收系统 1.0 —— 前端逻辑（原生 JS，无构建）
 *
 * 页面结构（与人力资源管理系统同款布局）：
 *   侧边栏导航 → 六大视图：智能工作台 / 催收作战台 / 驾驶舱看板 /
 *   台账与数据 / 文书工作台 / 系统与设置
 *
 * 数据流：所有业务数据经 /api/* 由 server.py 提供，
 *   确定性引擎（巡检/利息/时效/驾驶舱/文书填充）在服务端执行，前端只做展示与表单。
 */
"use strict";
/* ============ 通用工具 ============ */
const $ = (s) => document.querySelector(s);          // 单元素选择器
const $$ = (s) => document.querySelectorAll(s);      // 多元素选择器
// 金额格式化：千分位 + 两位小数 + ¥ 前缀（与台账 Decimal 口径一致展示）
const fmtY = (v) => "¥" + Number(v || 0).toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
// HTML 转义：所有服务端文本插入 DOM 前必须经过，防注入
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// 未付金额：>0 时标红强调（数值为服务端 Decimal 计算所得，仅格式化后拼 HTML，无注入面）
const fmtUnpaid = (v) => Number(v || 0) > 0 ? `<span class="amt-unpaid">${fmtY(v)}</span>` : fmtY(v);
/* ===================================================================
 * 逾期状态「唯一判定 + 唯一渲染」（2026-11-06 用户口径）
 * -------------------------------------------------------------------
 * 用户原话：「先确认他们的数据来源是一样的，都是一个模块被映射过去的，
 *            一旦有一个节点改动，其他地方显示的数据肯定也是改动过的数据，
 *            因为他们本就是一体的，只不过显示的方式不一样。」
 *
 * 所以四个展示位（智能工作台·合同概况 / 润达池 / 晨越池 / 催收作战台·催收队列）
 * 全部读同一个字段 `overdue_status`（后端 contract_brief 的五态状态机），
 * 并且全部调同一个渲染函数 ovdCell()。前端**不再**用节点到期个数自己判一遍
 * ——历史上就是因为工作台按「节点是否到期」判、台账按新状态机判，
 * 同一份合同一处写「未逾期」一处写「逾期 1238天」。
 *
 * 五态与配色：逾期红 / 逾期预警橙 / 质保金延期蓝 / 待审核灰 / 正常履约绿。
 * 顺序（sort）用于默认排序与筛选面板的取值排序：越该管越靠前。
 * =================================================================== */
const OVD_STYLE = {
  "逾期":      { cls: "ovd-red",   txt: "逾期",     sort: 5 },
  "逾期预警":  { cls: "ovd-amber", txt: "逾期预警", sort: 4 },
  "质保金延期": { cls: "ovd-blue",  txt: "质保金延期", sort: 3 },
  "待审核":    { cls: "ovd-grey",  txt: "待审核",   sort: 2 },
  "正常履约":  { cls: "ovd-green", txt: "正常履约", sort: 1 },
};
function ovdMeta(st) {
  const k = String(st == null ? "" : st).trim();
  return OVD_STYLE[k] || { cls: "ovd-grey", txt: k, sort: 0 };
}
/* 天数只在「能算出来」时显示：逾期 / 质保金延期 / 逾期预警三类。
 * 逾期预警多数没有竣工验收报告 → 天数空着（用户原话「这个时间不好判断，我也没办法」）。 */
function ovdDaysTxt(st, days) {
  const d = Number(String(days == null ? "" : days).trim());
  if (!isFinite(d) || d <= 0) return "";
  const k = String(st || "").trim();
  if (k !== "逾期" && k !== "质保金延期" && k !== "逾期预警") return "";
  return Math.floor(d) + "天";
}
/* 返回 [筛选用纯文本, 显示 HTML] —— 四张表都用它，保证同一合同逐字一致。
 * 第四个参数 `basis` 是「天数从哪天起算」（后端 overdue_days_basis 给）：届满 / 竣工 / 空。
 * 只做显示，判定一律在后端 —— 前端不许按天数自己猜这里该写哪种口径。 */
/* 台账专用的「紧凑版」逾期单元格（2026-12-01 用户口径）
 * 用户原话：「最右侧逾期状态里面过宽，我能理解它是想全部显示逾期的信息，
 *            但是后面的天数以及质保期2年已扣除可以不用全部显示出来」。
 * 做法：单元格里只留状态胶囊（逾期 / 逾期预警 / 质保金延期 / 正常履约），
 *      天数与口径说明挪进悬停提示 —— 信息没丢，列宽从 ~200px 收到表头文字那么宽。
 * ⚠️ 只给台账两张表用（lgOvdCell）。首页 / 催收队列 / 驾驶舱待办横向空间够，
 *    那三处继续用 ovdCell 直接显示天数，别跟着改。 */
function ovdCellCompact(st, days, reason, basis) {
  const meta = ovdMeta(st);
  if (!meta.txt) return ["—", "—"];
  const dTxt = ovdDaysTxt(st, days);
  const basisTxt = basis === "届满" ? "保修期 2 年，已扣除"
    : (basis === "竣工" ? "按竣工日计" : "");
  const full = meta.txt + (dTxt ? " " + dTxt : "")
    + (dTxt && basisTxt ? "（" + basisTxt + "）" : "");
  const tip = String(reason || "").trim();
  // 2026-12-01 用户口径：列里只显示胶囊，但**点一下要能看到完整信息**
  // （「保修期 2 年，已逾期 xxx 天」就是 1.2.205 那版直接写在格子里的那段）。
  // 做法：完整文案挂在 data-ovd-full 上，单元格「看全文」浮层优先读它
  // （见 cell-pop 委托），title 仍留一份给鼠标悬停。
  return [meta.txt,
    `<span class="ovd-badge ${meta.cls}" title="${esc(full)}"`
      + ` data-ovd-full="${esc(tip ? full + " · " + tip : full)}">`
      + `${esc(meta.txt)}</span>`];
}

function ovdCell(st, days, reason, basis) {
  const meta = ovdMeta(st);
  if (!meta.txt) return ["—", "—"];
  const dTxt = ovdDaysTxt(st, days);
  const tip = String(reason || "").trim() || meta.txt;
  // 2026-11-26 用户口径：「按届满日计」→「保修期 2 年，已扣除」（直白说清这个天数扣过两年）。
  const basisTxt = basis === "届满" ? "保修期 2 年，已扣除"
    : (basis === "竣工" ? "按竣工日计" : "");
  const note = (dTxt && basisTxt)
    ? `<span class="ovd-note">（${basisTxt}）</span>` : "";
  return [
    dTxt ? (meta.txt + " " + dTxt) : meta.txt,
    `<span class="ovd-badge ${meta.cls}" title="${esc(tip)}">${esc(meta.txt)}</span>`
      + (dTxt ? `<span class="ovd-days">${dTxt}</span>` : "") + note,
  ];
}

/* 未收款徽标（2026-11-06 口径收敛）：只区分「有欠款 / 无欠款」两档。
 *
 * 为什么去掉了原来的第三档「已逾期」：
 *   ① 逾期与否已经由独立的「逾期状态」列表达（五态，红/橙/蓝/灰/绿），
 *      在未付金额后面再挂一个红标是同一条信息说两遍；
 *   ② 更要紧的是，原来这里用 `overdue_count`（节点是否到期，老口径）来判，
 *      而逾期状态列用 `overdue_status`（新状态机）——同一行左右两格互相打脸
 *      （截图里「未付 ¥127,314.80 已逾期」旁边「逾期」列却写「未逾期」）。
 *   现在这一个函数只回答「还欠不欠钱」，签名的第二个参数保留只为兼容旧调用。
 * 判据：`unpaid`（服务端 contract_brief 算的未收，Decimal 转字符串）> 0。
 */
function unpaidBadge(unpaid) {
  if (!(Number(unpaid || 0) > 0)) {
    return '<span class="unpaid-badge paid" title="该合同已结清，无未收款">无欠款</span>';
  }
  return '<span class="unpaid-badge owing" title="有未收款，尚未结清">有欠款</span>';
}
/* 徽标挂在哪一列：源表列名候选（按优先级取第一个存在的）。
 * 同一合同只挂一个徽标 —— 源表常有「未收款金额（依据合同额）」和「（依据实际投资额）」两列，
 * 两个都挂会重复。找不到任何未收款列时，该表不显示徽标（不硬塞新列，用户 2026-10-22 明确
 * 不接受系统自造表头）。 */
const UNPAID_COL_PREFER = ["未收款金额（依据实际投资额）", "未收款金额（依据合同额）", "未收款", "未付"];

/* 2026-11-30：`CONTRACT_STATUS_CN` / `DISPUTE_CN` / `NODE_STATUS_CN` 与三个 `*Cn()`
 * 包装删除 —— 台账早就不存这三个英文码值列（状态由后端下发中文/徽章），
 * 这三组映射从改版后全仓 0 调用。 */

/* 合同编号「界面显示」转换：CY-0001 → 001（去前缀，不足 3 位补零）。
 * 解析不出纯数字的（历史兜底 CY-R0007、人工输入的 HT-2026-001）原样返回，不猜。
 * 只用于展示，绝不能用于 <option value> / API 入参。 */
function dispCid(cid) {
  const s = String(cid == null ? "" : cid).trim();
  // 2026-11-16：与后端 `compute.disp_contract_no` **完全同规则**。
  // 2026-11-27 用户口径：「档案编号不填直接提交应该是 001 而不是 cy001」——
  // 自动编号显示改成 3 位起（001/002/…），不再显示成裸 `1`。
  // 源表自带编号（CY-JL-2019-001、HT-2026-001）正则不匹配，原样返回，不猜。
  const m = /^CY-0*(\d+)$/i.exec(s);
  return m ? String(Number(m[1])).padStart(3, "0") : s;
}

/* 未编号合同的判定：编号留空登记时，服务端用「项目名称」当档案键（见 server.py 的 _safe_name）。
 * 下面的规则必须与后端 _safe_name() 完全一致，否则前端认不出「未编号」。
 * ⚠️ CONTRACTS 在文件下方才声明，这里只在函数体内引用，调用时已完成初始化。 */
const safeKey = (s) => String(s == null ? "" : s).trim().replace(/[\\/:*?"<>|]+/g, "_") || "未命名项目";
const isUnnumbered = (c) => !!c && String(c.contract_id || "") === safeKey(c.name);

/* 列表 / 下拉 / 看板统一用它取显示文本：未编号 → 「—」，否则 CY-0001 → 1。
 * 只作用于输出文本，绝不能用于 <option value> / API 入参。 */
function contractLabel(cid) {
  const key = String(cid == null ? "" : cid);
  // 2026-11-12：优先显示源表原编号。内部键重复时会带 -2 后缀，
  // 但用户口径「表什么样导入就什么样」，界面上不能出现系统自己造的后缀。
  if (CONTRACT_NO[key]) return CONTRACT_NO[key];
  const c = (CONTRACTS || []).find(x => x.contract_id === key);
  if (c && c.contract_no) return c.contract_no;
  if (c && isUnnumbered(c)) return "—";
  return dispCid(key);
}

/* 手动登记标记「手」：**唯一渲染出口** + 自绘气泡提示（2026-11-27 用户口径）。
 * 用户原话：「鼠标移动上去首先是问号在鼠标右边然后两秒后显示注释；改为鼠标旁边的问号
 *            简单就能去掉就去掉，注释出现的时间快，并且鼠标移动到那个标签内就会显示注释，
 *            而不是鼠标要移动到正中心才显示注释」。
 * 原生 title 的三宗罪：① cursor:help → 鼠标旁挂一个问号；② 悬停 1~2 秒才弹；
 * ③ 悬浮判定按元素盒算，10px 的小标签很难命中，用户以为要怼到正中心。
 * 改为 data-tip + 下方全局气泡：进标签即出（0 延迟）、整个标签面（含外扩 3px 热区）都算命中。
 * 三处挂标（合同编号列 / 工作台序号列 / 台账序号列）一律调本函数，别再内联 title。 */
const SRC_BADGE_HTML = '<span class="src-badge" data-tip="手动登记（非源表导入）">手</span>';
function srcBadgeHTML() { return SRC_BADGE_HTML; }

/* 全局自绘气泡：任何带 data-tip 的元素，鼠标一进去立刻出提示（不受表格 innerHTML 重绘影响，
 * 事件委托在 document 上；气泡是 position:fixed，台账 td 的 overflow:hidden 裁不到它）。 */
(function bindDataTip() {
  let tip = null;
  const ensure = () => {
    if (!tip) {
      tip = document.createElement("div");
      tip.className = "src-tip";
      document.body.appendChild(tip);
    }
    return tip;
  };
  const hide = () => { if (tip) tip.classList.remove("on"); };
  const show = (el) => {
    const t = ensure();
    t.textContent = el.getAttribute("data-tip") || "";
    t.classList.add("on");                    // 先显示才能量到宽高，再定位（无动画延迟）
    const r = el.getBoundingClientRect();
    const w = t.offsetWidth, h = t.offsetHeight;
    // 默认挂在标签正下方居中；右/下越界时贴边或翻到上方
    let left = r.left + r.width / 2 - w / 2;
    left = Math.max(6, Math.min(left, window.innerWidth - w - 6));
    let top = r.bottom + 6;
    if (top + h > window.innerHeight - 6) top = r.top - h - 6;
    t.style.left = left + "px";
    t.style.top = Math.max(6, top) + "px";
  };
  // 只监听 mouseover：进入带 data-tip 的元素就显示，进入别的元素就收起
  //（等价于「整个标签面都是热区」，不再依赖 mouseout 配对，表格重绘也不会残留）
  document.addEventListener("mouseover", (e) => {
    const el = e.target && e.target.closest ? e.target.closest("[data-tip]") : null;
    if (el) show(el); else hide();
  });
  window.addEventListener("scroll", hide, true);
  document.addEventListener("mousedown", hide, true);
})();

/* 合同编号单元格：显示编号 + 「手」小图标（仅手动登记的行）。
 * 用户 2026-10-16 口径：手动导入/登记的项目，在主档序号后加一个「手」小标，便于和源表导入行区分。
 * ⚠️ 只作用于**显示**（html 列），筛选用文本（rows 列）保持纯净 → 不影响编号列筛选。 */
function cidCell(c) {
  const base = esc(contractLabel(c && c.contract_id));
  if (String((c && c.source) || "") === "manual") return base + srcBadgeHTML();
  return base;
}

/* 节点编号显示：CY-0001-01 → 001-01；009#12-01 → 009-01（与合同编号同一口径）。
   `#合同id` 是内部键，不对外露；未编号合同的节点原样返回。 */
function dispNodeId(nid) {
  const s = String(nid == null ? "" : nid).trim();
  // 与 dispCid 同规则，也与后端 compute.disp_node_no 逐字一致
  const h = /^(.+)#\d+-(\d+)$/.exec(s);
  if (h) return h[1] + "-" + h[2];
  const m = /^CY-0*(\d+)-(\d+)$/i.exec(s);
  return m ? String(Number(m[1])).padStart(3, "0") + "-" + m[2] : s;
}

/* 诉讼时效展示：statute_remaining 为正＝还剩 N 天；为负＝时效**已过** N 天（不能写成「-N 天」）。*/
function statuteText(v) {
  if (v == null || v === "") return "—";
  const n = Number(v);
  if (!isFinite(n)) return "—";
  return n < 0 ? `已过 ${Math.abs(n)} 天` : `${n} 天`;
}

// 项目现实进度 → 收款语义色标（与 core/ledger.py 的 classify_progress 一一对应）：
//   在建/进行中=绿 · 待验收=黄 · 已完工/已完工待决算=红 · 已竣工=红(应付) · 已结清=灰
// 服务端已回传 progress / progress_label / progress_color，前端只做展示。
function progTag(c) {
  const p = String((c && c.progress) || "").trim();
  if (!p) return '<span class="muted">未登记</span>';
  const col = (c && c.progress_color) || "none";
  const label = esc((c && c.progress_label) || "");
  return `<span class="prog-tag prog-${esc(col)}" title="${label}">${esc(p)}</span>`;
}

/* 进度**原文**（催收队列快照里没带服务端枚举，只有财务报告原样字符串）→ 色标。
   ⚠️ 判定顺序必须与 core/ledger.py::classify_progress 逐条一致，
   否则同一个「已完工有竣工报告」在两处会显示成两种颜色。只影响展示，不参与任何判定。
   2026-11-13 配色方案 A：红色只留给「逾期状态」列 —— 在建绿 / 待验收蓝 / 已完工·已竣工橙 / 已结清灰。 */
function progColorOf(s) {
  const p = String(s || "").trim();
  if (!p) return "none";
  if (p.includes("完结") || p.includes("结清")) return "grey";
  if (p.includes("待决算") || p.includes("等决算")) return "orange";
  if (p.includes("待验收") || p.includes("待审计")) return "blue";
  if (p.includes("已竣工")) return "orange";
  if (p.includes("在建") || p.includes("施工") || p.includes("进行中")) return "green";
  if (p.includes("已完") || p.includes("完工")) return "orange";
  if (p.includes("竣工")) return "orange";
  if (p.includes("验收")) return "blue";
  return "none";
}
function progDot(v) {
  const p = String(v == null ? "" : v).trim();
  if (!p) return '<span class="muted">—</span>';
  return `<span class="prog-tag prog-${progColorOf(p)}">${esc(p)}</span>`;
}

/* toast 右下角轻提示：msg 文本，cls 可选 ok/err */
function toast(msg, cls) {
  const t = document.createElement("div");
  t.className = "toast " + (cls || "");
  t.textContent = msg;
  $("#toast").appendChild(t);
  setTimeout(() => t.remove(), 3200);
}

/* 统一 API 调用：GET 传 null，POST 传对象；非 2xx 抛错 */
/* 页面内数据缓存（2026-11-19）
 * 目的：切走再切回来不重复请求、不重复解析 524KB 的合同 JSON。
 * 只在内存里（关掉标签页即失效），不做本地持久化 —— 共用电脑上不会留下别人的数据。
 * 失效：任何写请求成功后整体清空（写操作都走 api(path, body)，这里是唯一入口）。
 * 有效期 20 秒：兜住"别人改了、你没操作"的情况，避免长时间显示旧数。 */
const _API_CACHE = new Map();
const _API_TTL = 20000;
function _cacheGet(path) {
  const hit = _API_CACHE.get(path);
  if (!hit) return null;
  if (Date.now() - hit.at > _API_TTL) { _API_CACHE.delete(path); return null; }
  return hit.json;
}
function _cacheSet(path, json) { _API_CACHE.set(path, { at: Date.now(), json: json }); }
function apiCacheClear() { _API_CACHE.clear(); }
/* 换账号/退出登录：连同 ETag 与上次正文一起清，避免把上一个人的数据留在内存里 */
function apiCacheReset() {
  _API_CACHE.clear(); _API_LAST.clear();
  try { _API_ETAG.clear(); } catch (e) {}
}

const _API_LAST = new Map();     // path → 上一次成功拿到的 JSON（供 304 复用）
/* ETag 只放内存：同一页面内重复请求时服务器可回 304。
 * 不放 sessionStorage/localStorage —— 刷新后没有正文可复用，反而会拿到空数据；
 * 也避免把数据长期留在浏览器里（共用电脑）。 */
const _API_ETAG = new Map();

async function api(path, body, fresh) {
  // fresh=true：跳过内存缓存直取服务端。给「接口结构刚变过」的页面用 ——
  // 否则页面一直跑着旧 JS 时会抱着旧响应不放（知识库页就踩过：新字段全空）。
  if (!body && !fresh) {
    const hit = _cacheGet(path);
    if (hit) return hit;
  }
  let opt;
  if (body) {
    opt = {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  } else {
    const et = _API_ETAG.get(path);
    opt = et ? {headers: {"If-None-Match": et}} : {};
  }
  const r = await fetch(path, opt);
  if (!body && r.status === 304) {
    // 内容没变：用上次那份，不再解析正文（服务器也只回了响应头）
    const last = _API_LAST.get(path);
    if (last) { _cacheSet(path, last); return last; }
    // 没有正文（例如刚刷新过页面）：重新要一次完整数据，别把空对象当结果
    const r2 = await fetch(path, {});
    const j2 = await r2.json().catch(() => ({}));
    if (r2.ok) {
      _cacheSet(path, j2); _API_LAST.set(path, j2);
      const et2 = r2.headers.get("ETag");
      if (et2) _API_ETAG.set(path, et2);
    }
    return j2;
  }
  const j = await r.json().catch(() => ({}));
  if (body) apiCacheClear();          // 写了东西 → 缓存整体作废，下次读重新取
  else if (r.ok) {
    _cacheSet(path, j);
    _API_LAST.set(path, j);
    const et = r.headers.get("ETag");
    if (et) _API_ETAG.set(path, et);
  }
  // 2026-10-23：登录过期/未登录 → 直接跳登录页，别在页面上弹一堆看不懂的错
  if (r.status === 401 && j && j.login) {
    location.replace("/login");
    throw new Error("未登录");
  }
  if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
  return j;
}

/* 防重复提交（2026-10-15 全量自检加固）：
 * 服务端的台账写路径已经「加锁 + 原子落盘」（见 core/ledger.py 顶部说明），
 * 这里再挡一层 —— 同一个接口上的写请求在客户端串行化，双击「一键导入 / 登记 / 追加」
 * 不会同时打出两个并发写；不同接口之间互不排队（例如「立即巡检」跑着时仍可登记，
 * 由服务端锁保证串行正确）。GET 完全不受影响。 */
const _apiRaw = api;
// 2026-11-04：只读身份（领导）的前端兜底 —— 万一某个写按钮没被藏掉，点下去也发不出请求。
// 2026-11-10：只读身份也能调的白名单。新增 /api/feedback ——
// 用户口径「他们只能看数据，发送信息提醒是可以的」：反馈只发通知，不改任何数据。
// 2026-11-13 方案 B：只读白名单**不再硬编码**，改由后端 /api/me 的 caps.readonly_allow 下发。
// 这里只是 /api/me 返回之前的最小兜底（登录/退出），拿到 caps 后整体替换。
// 起因：原来前后端各写一份，11-11 后端加了 /api/chat 前端没同步 → 领导点 AI 被本地拦掉。
let _RO_ALLOW = ["/api/login", "/api/logout"];
/* 2026-11-13：`/api/logout` 原来不在白名单里 → 只读身份（领导/片区经理/项目负责人）
 * 点「退出」时请求被这层拦掉、又被 catch 静默吞掉，随后仍然 location.replace("/login")。
 * 表面退出成功，实际服务端会话没删、cookie 还在 —— 同一台电脑上再打开 `/` 就能
 * 不经密码直接回到刚才那个账号（共享电脑上的身份接管）。退出登录不属于"修改数据"。 */
const _apiChains = new Map();
api = function (path, body) {
  if (!body) return _apiRaw(path, body);                 // GET 直接放行
  if (window.CAN_WRITE === false && _RO_ALLOW.indexOf(path) < 0) {
    if (typeof toast === "function") toast("当前身份为只读：只能查看和反馈问题，不能修改数据", "err");
    return Promise.reject(new Error("read-only"));
  }
  const prev = _apiChains.get(path) || Promise.resolve();
  const run = () => _apiRaw(path, body);
  const next = prev.then(run, run);                      // 前一个失败也不阻塞后一个
  _apiChains.set(path, next.catch(() => {}));
  return next;
};

/* ---------------- 导航 ---------------- */
// 视图元信息：切换侧边栏时同步顶栏标题与副标题
const VIEW_META = {
  chat: ["智能工作台", "巡检 · 起草 · 对话 · 人工执行"],
  workbench: ["催收作战台", "预警队列 · 节点利息 · 动作留痕"],
  // 2026-11-28：预警清单（今日待办）已移到智能工作台页下半屏，副标题跟着改，不写不存在的东西
  dashboard: ["驾驶舱看板", "4 张图表 + 数据筛选 · 与台账同源（CQRS 只读投影）"],
  ledger: ["台账与数据", "唯一事实源 · append-only 留痕"],
  drafts: ["文书工作台", "台账取数 · 模板填充 · 草稿库"],
  settings: ["系统与设置", "账号 · 模型 · 知识 · 审计"],
};
let SETTINGS_PAGE = "perm";          // 当前设置页；侧栏子项 = 页面，不再滚动锚点
const SETTINGS_SCROLL = {};          // 每个设置页自己的滚动位置，切回来不跳顶
let charts = [];   // ECharts 实例池：切视图时 resize，重建时先 dispose
// 侧边栏点击 → 激活对应视图并按需懒加载该视图数据
$$(".nav-item").forEach(el => el.addEventListener("click", () => {
  // data-href = 跳出 SPA 的入口（目前只有「智能体（全屏）」）。
  // 必须在这里就 return，否则下面会去找 #view-agent 这个不存在的视图而报错。
  if (el.dataset.href) { window.open(el.dataset.href, "_blank"); return; }
  // 切页面时先收起节点抽屉（2026-11-18）：抽屉开着还锁着 body 滚动，
  // 不关就换页会留下"页面滚不动"的假故障。
  if (typeof closeNodePop === "function") closeNodePop();
  $$(".nav-item").forEach(x => x.classList.remove("active"));
  // 2026-11-28 用户口径「高亮同时两种标签」：只清主项不够 ——
  // 切到文书工作台时，设置组的子项（云端模型…）还带着 .active，侧栏就同时亮两处。
  $$(".nav-sub-item").forEach(x => x.classList.remove("active"));
  el.classList.add("active");
  const v = el.dataset.view;
  $$(".view").forEach(x => x.classList.remove("active"));
  $("#view-" + v).classList.add("active");
  $("#view-title").textContent = VIEW_META[v][0];
  $("#view-sub").textContent = VIEW_META[v][1];
  charts.forEach(c => c.resize());
  // 2026-11-23：表格在隐藏状态下量不到列宽，切到可见后补量（见 tfLockWidths / tfRelockStale）。
  setTimeout(function () { if (typeof tfRelockStale === "function") tfRelockStale(); }, 0);
  if (v === "dashboard") loadDashboard();
  // 2026-11-28：今日待办卡在智能工作台页下半屏，进这页时若还没数据就取一次
  if (v === "chat" && typeof ensureTodoLoaded === "function") ensureTodoLoaded();
  if (v === "ledger") {
    // 2026-11-10 多池：进页面先同步池名单（标题/所有下拉/自建池卡片），再加载两池数据
    Promise.resolve(typeof loadPools === "function" ? loadPools(true) : null)
      .then(function () {
        if (typeof renderPoolTitles === "function") renderPoolTitles();
        if (typeof renderPoolSelects === "function") renderPoolSelects();
        if (typeof renderExtraPoolCards === "function") return renderExtraPoolCards();
      })
      .catch(function () {})
      // 2026-11-30：池名单到位后把「当前池」筛选择项填上，并保证只显示选中的那个池
      .then(function () {
        if (typeof lgFillScope === "function") { lgFillScope(); lgApplyScope(); }
        loadLedger();
      });
    ctBoot(); edBoot();
  }
  // 催收作战台：催收队列（财务报告快照）+ 动作日志（原 loadWorkbench 已随「巡检与预警队列」
  // 卡片一并移除；预警队列改由智能工作台承载）。
  if (v === "workbench") { loadCollectionQueue(); loadActionsTable(); }
  if (v === "drafts") { loadDraftView(); loadAppInfo(); }
  if (v === "settings") {
    // 不在这里 loadSettings：企业管理员没有凭证页，提前发 /api/settings 会 403 弹红条。
    // 打开具体凭证页时由 showSettingsPage 再拉；权限页只拉账号。
    if (typeof usrLoad === "function") usrLoad();
    if (typeof loadAuditEvents === "function") loadAuditEvents();   // 操作日志（2026-11-10）
    showSettingsPage(SETTINGS_PAGE, {refresh: false});
  }
}));

/* ---- 设置页切换（2026-11-28）：子项切 panel，不 scrollIntoView ----
 * 7 个 panel 始终留在 DOM（只切 display），这样 loadSettings / usrLoad /
 * loadAuditEvents / kbStatus / refreshProviders 里的元素引用不会因切页丢失。 */
function showSettingsPage(key, opts) {
  const panels = Array.from(document.querySelectorAll("#view-settings .settings-panel"));
  if (!panels.length) return;
  let panel = panels.find(function (p) { return p.dataset.settingsPanel === key; });
  if (!panel) {
    panel = panels[0];
    key = panel.dataset.settingsPanel;
  }
  const content = document.querySelector(".content");
  const view = document.getElementById("view-settings");
  const inSettings = !!(view && view.classList.contains("active"));
  const prev = document.querySelector("#view-settings .settings-panel.active");
  if (inSettings && prev && content && prev !== panel) SETTINGS_SCROLL[prev.dataset.settingsPanel] = content.scrollTop;
  panels.forEach(function (p) { p.classList.toggle("active", p === panel); });
  document.querySelectorAll("#nav-sub-settings .nav-sub-item").forEach(function (it) {
    // 2026-11-28：只在「当前视图确实是设置页」时才点亮子项。
    // 原来初始化时就 toggle，默认停在智能工作台也会亮一个「权限分配」，
    // 侧栏于是同时出现两个高亮（用户截图：「高亮同时两种标签」）。
    it.classList.toggle("active", inSettings && it.dataset.settingsPage === key);
  });
  SETTINGS_PAGE = key;
  const group = document.querySelector('.nav-group[data-group="settings"]');
  if (group) group.classList.add("open");
  if (inSettings && content) content.scrollTop = SETTINGS_SCROLL[key] || 0;
  if (opts && opts.refresh === false) return;
  if (key === "perm" && typeof usrLoad === "function") usrLoad();
  if (key === "audit" && typeof loadAuditEvents === "function") loadAuditEvents();
  if (key === "vector" && typeof kbStatus === "function") kbStatus();
  if (key === "provider" && typeof refreshProviders === "function") refreshProviders();
  // 2026-11-28：WorkBuddy 已并进「模型通道」页，不再有独立 wb 面板；
  // 它的字段随 model 页一起加载/回填（保存仍按 workbuddy 段发）。
  if ((key === "model" || key === "ima") && typeof loadSettings === "function") loadSettings();
}

/* ---- 系统与设置：页面化侧栏（2026-11-28）----
 * 默认展开。点父项右侧箭头只收起/展开、不切页；点父项正文进设置页并恢复上次页面；
 * 点子项 = 切到对应 panel（不是滚动锚点）。权限联动见 caps 回调。 */
(function bindSettingsSubNav() {
  const group = document.querySelector('.nav-group[data-group="settings"]');
  if (!group) return;
  const parent = group.querySelector('.nav-item[data-view="settings"]');
  const caret = group.querySelector(".nav-caret");
  const items = Array.from(group.querySelectorAll(".nav-sub-item"));

  // 箭头：阻止冒泡，别触发父项的切页
  if (caret) caret.addEventListener("click", function (e) {
    e.stopPropagation();
    group.classList.toggle("open");
  });
  // 父项：切页时自动展开（原本的导航监听仍会照常切视图）
  if (parent) parent.addEventListener("click", function () {
    group.classList.add("open");
  });
  // 子项：切换设置页
  items.forEach(function (it) {
    it.addEventListener("click", function (e) {
      e.stopPropagation();
      if (!parent || !parent.classList.contains("active")) {
        if (parent) parent.click();
      }
      showSettingsPage(it.dataset.settingsPage || "perm");
      // 窄屏：点完子项收起抽屉，让出屏幕看设置页
      if (window.innerWidth <= 900) document.body.classList.remove("nav-open");
    });
  });
  // 首次进入按当前页激活；HTML 里 perm 已 active，这里只负责同步状态
  showSettingsPage(SETTINGS_PAGE, {refresh: false});
})();

/* ---------------- 智能工作台 ---------------- */
/* 合同金额单元格：源表写的是文字（如「中标下浮率：25 %」）时**原样显示原文**，
 * 2026-11-12 用户死律「表什么样导入就什么样」——不能显示成 ¥0.00 让人以为数据变了。
 * 计算仍按 0 参与（数字列存的就是 0）。 */
function fmtAmtCell(c) {
  const a = Number((c || {}).amount || 0);
  const t = String((c || {}).amount_type || "").trim();
  if (!a && t && !/^-?[\d.,]+$/.test(t)) {
    // 2026-11-16 用户口径：原文照显，同时把 0 也标出来 —— 「原文（0.00）」
    return `<span class="amt-text" title="源表金额列原文：${esc(t)}">${esc(t)}</span>`
      + `<span class="muted">（${a.toFixed(2)}）</span>`;
  }
  return fmtYOpt((c || {}).amount);
}

let CONTRACTS = [];
// 内部键 → 源表原编号（2026-11-12：界面显示原编号，不显示内部 -2 后缀）
let CONTRACT_NO = {};
async function loadContractNos() {
  try {
    const d = await api("/api/contract_nos");
    CONTRACT_NO = (d && d.ok && d.map) ? d.map : {};
  } catch (e) { /* 拿不到就退回原逻辑 */ }
}
/* 2026-11-27：WB_LIB_SET 删除（库已下线，工作台恒为整个池）。 */
/* ---------------- 库切换：文书 / 工作台（2026-10-26） ---------------- */
/* ===================================================================
 * 文书「合同」选择器（2026-11-24 用户口径）
 * -------------------------------------------------------------------
 * 用户原话：「没有欠款就不能生成，但是要显示标签状态啊……把逾期状态拿过来，
 *            就在后面欠款…逾期状态标签也带上，就放在这个下拉栏的最右边」。
 *
 * 背景：后端 api_draft 对「未付金额 ≤ 0」的合同会直接拒生成（算不出催收金额）。
 * 所以选合同时必须一眼能看出哪份有欠款、哪份已经逾期 —— 否则用户选完、
 * 点「生成草稿」才被拒，白跑一趟。
 *
 * 做法：原生 <select> 的 option 放不了 HTML、也做不了右对齐，换成自定义菜单。
 *      · 每行 = 左「编号 · 项目名」+ 右「欠款金额 / 无欠款」+「逾期状态标签」；
 *      · 标签**只调 ovdCell()**（台账/工作台/队列同一套五态判定与配色），
 *        这里绝不自算一遍，否则又是「一处说未逾期、一处说逾期 1238 天」；
 *      · 选中值仍存在隐藏的 input#dr-contract 里 → 其余读 .value 的代码不用改。
 * =================================================================== */
/* 2026-11-26：合同下拉加「搜索 + 筛选」。
 * f.pay  = "" | "owing" | "none"（有欠款 / 无欠款）
 * f.st   = "" | 状态原文（正常履约 / 逾期 / 逾期预警 / 质保金延期 …）
 * ⚠️ 状态一律按 `overdue_status` 原文**整串相等**比，不按逾期天数分档：
 *    按天数分档会出现「逾期 93天」「逾期 1062天」各成一栏，同一类业务状态被切成十几份。
 *    （用户 2026-11-26 11:13 明确否掉按天数分栏。） */
const DR = { list: [], cid: "", f: { q: "", pay: "", st: "" } };
const DR_ST_ORDER = ["正常履约", "逾期预警", "逾期", "质保金延期", "待审核"];
const DR_ST_EMPTY = "__none__";      // 「状态为空」单独一档，不能和「全部」共用一个空值
const DR_ROW_H = 34;                 // 行高（CSS 里写死），虚拟滚动按它算可视窗口

/* 搜索词归一：把 `·`（还有 `・` `•`）当空格，压掉连续空白，转小写。
 * ⚠️ 2026-11-26 用户报「删一个字就没结果」：框里选中后显示的是
 *    `CY-JL-2019-003 · 矮岭、万科…`，而索引里编号和名称之间是**空格**，
 *    两者差一个 `·` → 整条标签当搜索词永远 0 命中，删掉一个字也一样。
 *    hay 与搜索词都过这一道，`·` 就不再是障碍。 */
function drNorm(s) {
  return String(s == null ? "" : s)
    .replace(/[·・•]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

/* 建索引：搜索串 + 状态清单独算一次 —— 原来每次按键都重新拼 contractLabel()，
 * 5,000 份实测一次按键就要 57ms，其中一多半花在重复拼串上。 */
function drIndex() {
  const seen = [];
  DR.list.forEach(c => {
    const cid = String((c || {}).contract_id || "");
    const nm = String((c || {}).name || "");
    // 把**显示用的整条标签**（含 ` · `）也并进索引，用户从框里复制/回删一段也能搜到
    c.__hay = drNorm(cid + " " + nm + " " + String((c || {}).counterparty || "")
      + " " + contractLabel(cid) + " · " + nm);
    const s = String((c || {}).overdue_status || "").trim();
    if (s && seen.indexOf(s) < 0) seen.push(s);
  });
  DR.sts = DR_ST_ORDER.filter(s => seen.indexOf(s) >= 0)
    .concat(seen.filter(s => DR_ST_ORDER.indexOf(s) < 0).sort());
  DR.hasEmptySt = DR.list.some(c => !String((c || {}).overdue_status || "").trim());
  DR.counts = null;
  DR.view = null;
}

/* 一趟出结果：命中列表 + 两组计数。
 * 计数口径：欠款组按「搜索 + 状态已生效」算，状态组按「搜索 + 欠款已生效」算
 * —— 这样点下去不会出现 0 结果的意外，也不会出现「筛完发现另一组数字不跟着变」。 */
function drCompute() {
  const q = drNorm(DR.f.q);          // 与 __hay 同一套归一（`·` 当空格），否则标签搜不到
  const pay = DR.f.pay, st = DR.f.st;
  const out = [];
  let payTotal = 0, payOwing = 0, stTotal = 0;
  const stCnt = Object.create(null);
  for (let i = 0; i < DR.list.length; i++) {
    const c = DR.list[i];
    if (q && (c.__hay || "").indexOf(q) < 0) continue;
    const key = String((c || {}).overdue_status || "").trim() || DR_ST_EMPTY;
    const ow = Number((c || {}).unpaid || 0) > 0;
    const payOk = !pay || (pay === "owing" ? ow : !ow);
    const stOk = !st || key === st;
    if (stOk) { payTotal++; if (ow) payOwing++; }
    if (payOk) { stTotal++; stCnt[key] = (stCnt[key] || 0) + 1; }
    if (payOk && stOk) out.push(c);
  }
  DR.view = out;
  DR.counts = { payTotal: payTotal, payOwing: payOwing, stTotal: stTotal, stCnt: stCnt };
}

function drChip(type, val, text, n, active) {
  return `<button type="button" class="cp-chip${active ? " active" : ""}"`
    + ` data-drf="${type}" data-v="${esc(val)}">${esc(text)}`
    + (n == null ? "" : `<i>${n}</i>`) + `</button>`;
}

/* 筛选条（两组：欠款 / 状态）。计数用 drCompute 那一趟算好的，不再自己跑 filter。 */
function drFilterBarHtml() {
  const k = DR.counts || { payTotal: 0, payOwing: 0, stTotal: 0, stCnt: {} };
  const stChips = (DR.sts || []).map(s => drChip("st", s, s, k.stCnt[s] || 0, DR.f.st === s));
  if (DR.hasEmptySt) {
    stChips.push(drChip("st", DR_ST_EMPTY, "未标注", k.stCnt[DR_ST_EMPTY] || 0,
      DR.f.st === DR_ST_EMPTY));
  }
  return `<div class="cp-frow"><span class="cp-flabel">欠款</span>`
    + drChip("pay", "", "全部", k.payTotal, !DR.f.pay)
    + drChip("pay", "owing", "有欠款", k.payOwing, DR.f.pay === "owing")
    + drChip("pay", "none", "无欠款", k.payTotal - k.payOwing, DR.f.pay === "none")
    + `</div><div class="cp-frow"><span class="cp-flabel">状态</span>`
    + drChip("st", "", "全部", k.stTotal, !DR.f.st)
    + stChips.join("")
    + `</div>`;
}

/* 菜单外壳只建一次（筛选条 / 「不携带」/ 列表）；条件变了只重画筛选条与列表，外壳不重建。
 * 2026-11-26 用户口径：**菜单里不再放搜索框** —— 外面的合同框本身就能打字筛选
 * （`#dr-contract-view` 的 input 事件 → drRenderContractMenu），再放一个纯属重复。 */
function drEnsureShell(menu) {
  if (menu.querySelector(".cp-list")) return;
  menu.innerHTML = '<div class="cp-filters" data-drf-bar></div>'
    + '<div class="cp-none">'
    + '<button type="button" class="menu-item cp-item" data-cid="" role="option">'
    + '<span class="cp-name">不携带</span></button></div>'
    + '<div class="cp-list" role="presentation"></div>';
  // 虚拟滚动：滚一下只重画可视窗口，DOM 行数恒定在三四十行（5,000 份也是这个量）
  const box = menu.querySelector(".cp-list");
  let raf = 0;
  box.addEventListener("scroll", () => {
    if (raf) return;
    raf = requestAnimationFrame(() => { raf = 0; drPaintList(menu); });
  });
}

/* 条件变了：重算 → 回到顶部 → 重画筛选条与列表 */
function drRefresh(menu) {
  menu = menu || $("#dr-contract-menu");
  if (!menu) return;
  // 换池 / 换库后整类状态可能消失：选中的状态已经不在这份名单里 → 退回「全部」，
  // 否则会卡在「一个筛选都不亮、列表却空着」的死局里没法恢复。
  if (DR.f.st && DR.f.st !== DR_ST_EMPTY && (DR.sts || []).indexOf(DR.f.st) < 0) DR.f.st = "";
  if (DR.f.st === DR_ST_EMPTY && !DR.hasEmptySt) DR.f.st = "";
  drCompute();
  const box = menu.querySelector(".cp-list");
  if (box) box.scrollTop = 0;
  drPaintFilters(menu);
  drPaintList(menu);
}

function drPaintFilters(menu) {
  menu = menu || $("#dr-contract-menu");
  const bar = menu && menu.querySelector("[data-drf-bar]");
  if (bar) bar.innerHTML = drFilterBarHtml();
}

/* 只渲染可视窗口 ± 8 行；上下用空 div 撑出滚动高度 */
function drPaintList(menu) {
  menu = menu || $("#dr-contract-menu");
  const box = menu && menu.querySelector(".cp-list");
  if (!box) return;
  if (!DR.view) drCompute();
  const hit = DR.view;
  const h = DR_ROW_H;
  const viewH = box.clientHeight || 320;
  const top = box.scrollTop || 0;
  const start = Math.max(0, Math.floor(top / h) - 8);
  const end = Math.min(hit.length, Math.ceil((top + viewH) / h) + 8);
  let html = "";
  if (!hit.length) {
    html = '<div class="muted" style="padding:8px 10px;font-size:12px">'
      + '当前筛选下没有合同，试试放宽条件</div>';
  } else {
    if (start > 0) html += '<div class="cp-spacer" style="height:' + (start * h) + 'px"></div>';
    for (let i = start; i < end; i++) html += drRowHtml(hit[i]);
    if (end < hit.length) {
      html += '<div class="cp-spacer" style="height:' + ((hit.length - end) * h) + 'px"></div>';
    }
  }
  box.innerHTML = html;
  box.querySelectorAll(".cp-item").forEach(b =>
    b.classList.toggle("selected", (b.getAttribute("data-cid") || "") === DR.cid));
  const none = menu.querySelector(".cp-none .cp-item");
  if (none) none.classList.toggle("selected", !DR.cid);
}

/* 当前选中合同的显示文本（编号 · 项目名） */
function drLabelOf(cid) {
  const c = DR.list.find(x => String(x.contract_id) === String(cid || ""));
  return c ? (contractLabel(c.contract_id) + " · " + (c.name || "")) : "";
}

/* 一行菜单项：右侧是「欠款 + 逾期状态」，欠款 0 的写「无欠款」（对应后端会拒生成） */
function drRowHtml(c) {
  const cid = String((c || {}).contract_id || "");
  const unpaid = (c || {}).unpaid;
  const owing = Number(unpaid || 0) > 0;
  const badge = ovdCell((c || {}).overdue_status, (c || {}).overdue_days_new,
                        (c || {}).overdue_reason, (c || {}).overdue_days_basis)[1];
  const on = cid === DR.cid ? " selected" : "";
  const label = contractLabel(cid) + " · " + ((c || {}).name || "");
  return `<button type="button" class="menu-item cp-item${on}" data-cid="${esc(cid)}" role="option"`
    + ` title="${esc(label)}">`
    + `<span class="cp-name">${esc(label)}</span>`
    + `<span class="cp-right">`
    + `<span class="cp-amt${owing ? " owing" : ""}">`
    + (owing ? "欠款 " + fmtY(unpaid) : "无欠款") + `</span>`
    + badge
    + `</span></button>`;
}

/* 重画菜单（filter 为空＝清空搜索词）。打开菜单、框里打字都走这里。
 * 搜索词只存在 DR.f.q 一处 —— 菜单里没有第二个输入框要同步。 */
function drRenderContractMenu(filter) {
  const menu = $("#dr-contract-menu");
  if (!menu) return;
  DR.f.q = String(filter == null ? "" : filter);
  drEnsureShell(menu);
  drRefresh(menu);
}

/* 落定选中值：隐藏 input（唯一取值处）+ 显示框 + 菜单高亮，三处一起改 */
function drCommit(cid, keepBox) {
  DR.cid = String(cid || "");
  const hid = $("#dr-contract");
  if (hid) hid.value = DR.cid;
  const box = $("#dr-contract-view");
  // keepBox：用户正在框里打字，只认下选中值、**别动他手里的字**（否则删一半被弹回整条标签）
  if (box && !keepBox) box.value = drLabelOf(DR.cid);
  $$("#dr-contract-menu .cp-item").forEach(b =>
    b.classList.toggle("selected", (b.getAttribute("data-cid") || "") === DR.cid));
}

/* 交给渲染器的唯一入口：列表 + 想保留的选中值（不在新列表里就退回「不携带」）
 * 只在菜单**正开着**时才重画那 250 行 —— 关着的时候重画纯属白烧 CPU（每次刷新概览都会调到这里）。
 * ⚠️ 2026-11-26：概览刷新会走到这里，原来是无条件 drCommit → 把输入框盖成整条标签。
 *    用户正在框里删字时若赶上一次刷新，字就被抹掉了（「怎么删都删不干净」的另一条路径）。
 *    现在：焦点在框里就只改选中值、不碰输入框。失焦后 drRestoreBox 会自己对齐，不会留脏值。 */
function drSetContracts(list, keep) {
  DR.list = Array.isArray(list) ? list : [];
  drIndex();                 // 搜索串与状态清单在换名单时算一次，不是每次按键算
  const k = String(keep == null ? DR.cid : keep);
  const box = $("#dr-contract-view");
  const typing = !!box && document.activeElement === box;
  drCommit(DR.list.some(c => String(c.contract_id) === k) ? k : "", typing);
  const menu = $("#dr-contract-menu");
  // 名单变了（切池 / 切库 / 刷新）→ 重画列表，但保留用户已经选好的筛选条件
  if (menu && !menu.hidden) drRenderContractMenu(DR.f.q);
}

/* 菜单宽度按可视区夹一次。绝对定位是 left:0（贴着下拉框左边），宽度写死会从右边
 * 溢出 —— 实测 390 px 窄屏溢出 7 px。纯 CSS 的 100vw 治不了：它不知道这个下拉
 * 离左边有多远（窄屏下是 39 px）。所以打开时量一次、写 inline max-width。 */
function drFitMenu() {
  const menu = $("#dr-contract-menu"), box = $("#dr-contract-view");
  if (!menu || !box) return;
  const vw = window.innerWidth || document.documentElement.clientWidth || 0;
  const room = Math.max(240, vw - box.getBoundingClientRect().left - 12);
  menu.style.maxWidth = Math.min(room, 820) + "px";
}
window.addEventListener("resize", () => {
  const m = $("#dr-contract-menu");
  if (m && !m.hidden) drFitMenu();
});

function drCloseContractMenu() {
  const m = $("#dr-contract-menu"), b = $("#dr-contract-caret");
  if (m) m.hidden = true;
  const box = $("#dr-contract-view");
  if (b) { b.classList.remove("active"); b.setAttribute("aria-expanded", "false"); }
  if (box) box.setAttribute("aria-expanded", "false");
}
function drToggleContractMenu() {
  const m = $("#dr-contract-menu"), b = $("#dr-contract-caret"), box = $("#dr-contract-view");
  if (!m) return;
  const open = !m.hidden;
  closeAllMenus();                       // 全页同一时刻只允许一个菜单展开
  if (open) return;
  if (box) box.value = drLabelOf(DR.cid) || "";   // 上次没选中就还原，别留着半截筛选词
  // 先显示再画：虚拟滚动要量 .cp-list 的可视高度，hidden 时量到 0 会只画一小截
  m.hidden = false;
  drRenderContractMenu("");
  drFitMenu();                                  // 量一次可视区再定宽，窄屏不溢出
  if (b) { b.classList.add("active"); b.setAttribute("aria-expanded", "true"); }
  if (box) box.setAttribute("aria-expanded", "true");
  const sel = m.querySelector(".cp-item.selected");
  if (sel && sel.scrollIntoView) sel.scrollIntoView({block: "nearest"});
}

$("#dr-contract-caret").addEventListener("click", e => {
  e.stopPropagation();
  drToggleContractMenu();
});
$("#dr-contract-view").addEventListener("click", e => {
  e.stopPropagation();
  if ($("#dr-contract-menu").hidden) drToggleContractMenu();
});
/* 菜单内点击不要冒泡到 document（那里 closeAllMenus 会把菜单关掉，点筛选按钮就白点了） */
$("#dr-contract-menu").addEventListener("click", e => e.stopPropagation());
/* Esc 关闭合同菜单：在框里打字筛选时想退出，只能点外面太别扭 */
document.addEventListener("keydown", e => {
  const m = $("#dr-contract-menu");
  if (e.key === "Escape" && m && !m.hidden) drCloseContractMenu();
});
/* 菜单项：事件委托，点哪项选哪项；筛选按钮只改条件，不关菜单 */
$("#dr-contract-menu").addEventListener("click", e => {
  const chip = e.target.closest("[data-drf]");
  if (chip) {
    const type = chip.getAttribute("data-drf");
    const v = chip.getAttribute("data-v") || "";
    if (type === "pay") DR.f.pay = (DR.f.pay === v ? "" : v);
    else if (type === "st") DR.f.st = (DR.f.st === v ? "" : v);
    drRefresh();
    return;
  }
  const it = e.target.closest(".cp-item");
  if (!it) return;
  drCommit(it.getAttribute("data-cid") || "");
  drCloseContractMenu();
});
/* 输入法合成中不处理（否则会把拼音当筛选词，还会打断合成）。
 * ⚠️ 2026-11-26 用户报「没法搜中文」：真机上中文是在**合成阶段**落进框里的，
 *    `compositionend` 之后**不一定再补一个 input 事件**（实测无头 Chrome 就是这样），
 *    而原来 compositionend 只把标志位翻回 false、什么也不做 → 框里明明写着「龙岗」，
 *    筛选条件还是空、列表原样 250 行。所以 compositionend 必须自己再筛一次。
 *    （台账编辑框 6196 行那套就是这个写法，这里照着来。） */
let _drComposing = false;
$("#dr-contract-view").addEventListener("compositionstart", () => { _drComposing = true; });
$("#dr-contract-view").addEventListener("compositionend", () => {
  _drComposing = false;
  drBoxFilter();                                  // 合成结束补筛一次，别等那个可能不来的 input
});
/* 框里打字 = **只筛选，不改写输入框**。
 * ⚠️ 2026-11-26 用户报「删到这个点就恢复原样，怎么删都删不干净」：
 *    原来这里有一句「整串正好等于某份合同的编号/显示文本 → drCommit() 直接选中」，
 *    drCommit 会把框覆盖成整条标签 —— 于是从选中值往回退格，删到只剩编号那一刻，
 *    框被弹回整条标签，再删又弹回，永远删不干净。
 *    现在「打字即选中」只挂在**回车**上（下面 keydown），删字不会动输入框。
 *    「框里写着 A、实际生成 B」这个风险仍有两道保险：失焦 drRestoreBox() + 生成前 drValue()。 */
function drBoxFilter() {
  const box = $("#dr-contract-view");
  if (!box) return;
  const t = String(box.value || "").trim();
  const menu = $("#dr-contract-menu");
  if (menu && menu.hidden) { menu.hidden = false; $("#dr-contract-caret").classList.add("active"); }
  drRenderContractMenu(t);
}
/* 回车 = 认下这一条（整串正好是编号或显示文本时）。点行选中仍是主路径。 */
$("#dr-contract-view").addEventListener("keydown", e => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const t = String($("#dr-contract-view").value || "").trim();
  if (!t) return;
  const hit = DR.list.find(c => {
    const cid = String(c.contract_id || "");
    return cid.toLowerCase() === t.toLowerCase() || drLabelOf(cid) === t;
  });
  if (hit) { drCommit(hit.contract_id); drCloseContractMenu(); }
});
$("#dr-contract-view").addEventListener("input", () => {
  if (_drComposing) return;
  drBoxFilter();
});
/* 失焦：没选中就还原成当前值（空 = 不携带），免得框里留着一个不存在的合同号。
 * ⚠ blur 在无头/未获焦的文档里不派发（本项目踩过：见「我方公司」那段注释），
 *   所以同时挂 focusout（会冒泡），并且生成草稿前还会再对齐一次（drValue）。 */
function drRestoreBox() {
  const box = $("#dr-contract-view");
  if (!box) return;
  if (String(box.value || "").trim() !== drLabelOf(DR.cid)) drCommit(DR.cid);
}
$("#dr-contract-view").addEventListener("blur", () => setTimeout(drRestoreBox, 140));
$("#dr-contract-view").addEventListener("focusout", () => setTimeout(drRestoreBox, 140));

/* 读「当前选中的合同」的唯一入口（生成草稿用）。
 * 先按框里的字对齐一次：整串正好是某份合同的编号/显示文本 → 就选它；
 * 否则把框还原成已选值。这样「框里写着 A、实际生成 B」不会发生。 */
function drValue() {
  const box = $("#dr-contract-view");
  const t = box ? String(box.value || "").trim() : "";
  if (t) {
    const hit = DR.list.find(c => {
      const cid = String(c.contract_id || "");
      return cid.toLowerCase() === t.toLowerCase() || drLabelOf(cid) === t;
    });
    if (hit) drCommit(hit.contract_id);
    else if (t !== drLabelOf(DR.cid)) drCommit(DR.cid);
  } else if (DR.cid) {
    drCommit("");
  }
  return DR.cid;
}

async function drLoadContracts() {
  const el = $("#dr-contract");
  if (!el) return;
  try {
    // 2026-11-26：`fields=picker` 只取编号/名称/业主/未付/状态 —— 全量 brief 实测
    // 2,183 字节/份，5,000 份要传 10.7MB；精简后约 1/14，下拉框只用得上这几个字段。
    // 2026-11-27：库概念下线，不再传 `&lib=`。
    const d = await api("/api/contracts?fields=picker");
    const list = Array.isArray(d.contracts) ? d.contracts : [];
    drSetContracts(list, el.value);
  } catch (e) { toast("合同列表加载失败：" + e.message, "err"); }
}

/* 2026-11-27：wbApplyLib() 删除 —— 库概念下线，工作台恒显示整个池，没有「按库过滤」这回事。 */

async function loadOverview() {
  try {
    const d = await api("/api/overview?scope=" + encodeURIComponent(SCOPE_STATE || "all"));
    // ⚠️ CONTRACTS 固定为「润达池」列表（供 动作留痕 / 文书 / 上下文菜单 / 润达池节点下拉等通用选择器），
    //    不随统计口径 scope 变 —— 否则 scope=主表 时会把润达池下拉盖成晨越池数据（串池）。
    //    首页 KPI 与「合同概况」表用 scope 口径的 d.contracts，与 CONTRACTS 解耦。
    try { CONTRACTS = (await api("/api/contracts")).contracts; await loadContractNos(); } catch (e) {}
    if (!POOL_CONTRACTS.length) loadMainPool();   // 晨越池列表兜底拉取（供驾驶舱名称/编号映射、节点下拉）
    const k = d.kpis;
    $("#wb-kpis").innerHTML = [
      ["在管合同", k.contracts], ["逾期合同", k.overdue],
      // 2026-11-27：第五张卡「逾期预警」。**只读后端 kpis.overdue_warning**，前端不再
      //   自己 filter(overdue_status === "逾期预警") 数一遍 —— 那是第二套口径，状态机一改就漂。
      //   红线：这类是「欠钱但竣工未满两年」（线上 11-27 为 76 份），与「逾期合同」（满两年且
      //   未付>10%，线上 21）并列，不合并、不累加，五态口径各算各的。
      ["逾期预警", k.overdue_warning == null ? "—" : k.overdue_warning],
      // 2026-11-26：合同级逾期未付改名 overdue_unpaid（dashboard 同源）；
      // 节点级的 past_due_amount 不再与它撞名（旧两名都叫 overdue_amount）。
      ["逾期未付", fmtY(k.overdue_unpaid)],
      // 暂不计息时（config.yaml interest.enabled=false）标注「未计息」，免得看到 0.00 以为是算错
      [k.interest_enabled === false ? "利息累计(未计息)" : "利息累计(重算)", fmtY(k.interest_total)],
    ].map(x => `<div class="card kpi"><div class="label">${x[0]}</div><div class="value">${x[1]}</div></div>`).join("");
    // 「今日预警」卡已按用户要求整块删除（2026-10-15）：d.alerts 不再上首页。
    // 预警本身没丢 —— 巡检照跑，「驾驶舱看板」的「预警待办」KPI 与巡检输出里都还在。
    // 「合同概况」= 逐列筛选表（2026-10-15 用户要求，列序也是用户口径）：
    // 编号 / 项目名称 / 业主 / 项目进度 / 逾期 / 未付 / 时效剩余 / 片区（片区放最右）。
    // 与「台账与数据 → 合同主档」「催收作战台 → 催收队列」同一套筛选引擎：
    // rows = 筛选用文本（数字列必须是裸数字、日期列必须是 ISO），html = 单元格显示。
    // 2026-11-06：片区不再是「另发一次队列快照、按项目名称反查」——
    // 那样①多一次请求、②同名合同会串（第二个同名拿第一个的片区）、
    // ③台账里改了片区这里不变。现在直接读合同自身的 zone（合同对象已有该字段）。
    const rows = [], html = [];
    // 2026-11-27：库已下线，不再按库过滤
    const _wbList = d.contracts;
    // 2026-11-24：**不再逐列写死取值与渲染**。按 WB_VIEW 的顺序去列字典取
    // 「筛选值 + 单元格」，与台账 / 主表池同一套函数 —— 同一列在三个页面必然
    // 同表头、同筛选类型、同金额格式；工作台只是少显示几列（用户 11-24 口径）。
    _wbList.forEach(c => {
      const r = [], h = [];
      WB_VIEW.forEach(id => {
        const e = COL[id];
        r.push(colGet(e, c));
        const cell = colCellHtml(e, c);
        h.push(WB_DECOR[id] ? WB_DECOR[id](cell, c) : cell);
      });
      rows.push(r); html.push(h);
    });
    tfSetData(F_WB, WB_COLS, rows, html);
    tfRender(F_WB);
    // 合同下拉：
    //   · 「动作留痕」按所选池过滤（润达池用 CONTRACTS、晨越池用 POOL_CONTRACTS）；
    //   · 「文书」恒润达池（文书草稿只服务润达池）。
    // 空选项「不携带」只给可以不带合同的两处；应收节点必须选一个已登记合同。
    // 2026-11-24：文书那个下拉换成自定义菜单（右侧带欠款 + 逾期状态标签），
    // 这里不再自己拼 <option>，一律交给 drSetContracts() —— 列表渲染只有一个源。
    drSetContracts(CONTRACTS, $("#dr-contract") ? $("#dr-contract").value : "");
    // 2026-10-26：文书卡支持「池 + 库」，选项按所选库重取（不选库＝整个池）
    if (!$("#dr-contract") || !$("#dr-contract").dataset.libBound) {
      const el = $("#dr-contract");
      if (el) el.dataset.libBound = "1";
      drLoadContracts();
    }
    renderAcContractOptions();   // 动作留痕：合同下拉按所选池（#ac-pool）
    // ⚠️ 2026-10-16 CDP 自检发现：老「修改项目状态」卡曾在首屏留空（须先手动切一次池才出现选项）；
    //    现已被「台账修改」模块取代，edBoot() 负责首屏载入第一份合同的可改栏。
    edBoot();                    // 台账修改：首屏载入第一个项目的可改栏
  } catch (e) { toast("态势加载失败: " + e.message, "err"); }
}

let POOL_CONTRACTS = [];       // 晨越池合同列表（动作留痕 / 台账修改 / 节点抽屉共用）

/* 「动作留痕」的合同下拉（2026-10-22 第52轮）：按所选池过滤 ——
 * 与「动作留痕」同款（润达池 CONTRACTS / 晨越池 POOL_CONTRACTS）。
 * 「不携带」空选项保留（动作允许不绑定合同，作为整批/模糊留痕）。 */
function acPoolNow() { return ($("#ac-pool") || {}).value || "ledger"; }
async function renderAcContractOptions() {
  const sel = $("#ac-contract");
  if (!sel || sel.tagName !== "SELECT") return;
  const pool = acPoolNow();
  const list = await ensurePoolContracts(pool);   // 任意池：池1/池2 走各自列表，自建池按需拉
  const keep = sel.value;
  sel.innerHTML = '<option value="">不携带</option>' + list.map(c =>
    `<option value="${esc(c.contract_id)}">${esc(contractLabel(c.contract_id))} · ${esc(c.name)}</option>`).join("");
  if (keep && list.some(c => c.contract_id === keep)) sel.value = keep;
  acContractSyncText();          // 2026-12-09：把选中项回显到搜索框
}

/* 2026-12-10：作战台的日期框要绑 .dt-face（否则 input 被 pointer-events:none 挡着，点不动）；
 * 池下拉要补文本。两件都等 DOM 就绪再做。 */
(function initWorkbenchBits() {
  function go() {
    try { bindDatePlaceholder(document.querySelector("#view-workbench")); } catch (e) {}
    try { fillPoolSelects(); } catch (e) {}
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", go);
  else go();
})();

/* ---------- 动作留痕「合同」可搜索（2026-12-09 用户口径）----------
 * 原来是原生 select 塞全量几百条，滚轮要滚很久。现在改成输入框 + 候选菜单：
 *   · 输入档案编号或项目名称都能筛（两边一起匹配，最多列 60 条）；
 *   · #ac-contract 仍是原来的 select（隐藏），所有既有逻辑照旧读它的 value。 */
function acContractSyncText() {
  const sel = $("#ac-contract"), q = $("#ac-contract-q");
  if (!sel || !q) return;
  const opt = sel.options[sel.selectedIndex];
  q.value = (opt && opt.value) ? opt.textContent : "";
}
function acContractRenderMenu(kw) {
  const sel = $("#ac-contract"), box = $("#ac-contract-menu");
  if (!sel || !box) return;
  const k = String(kw || "").trim().toLowerCase();
  const hits = [];
  for (let i = 1; i < sel.options.length && hits.length < 60; i++) {
    const o = sel.options[i];
    if (!k || String(o.textContent || "").toLowerCase().indexOf(k) >= 0) hits.push(o);
  }
  box.innerHTML = hits.length
    ? hits.map(function (o) {
        const parts = String(o.textContent || "").split(" · ");
        const cid = parts.shift() || "";
        return '<div class="menu-item ed-srch-item" data-ac-pick="' + esc(o.value) + '">'
          + '<span class="ed-srch-cid">' + esc(cid) + "</span>"
          + '<span class="ed-srch-name">' + esc(parts.join(" · ")) + "</span></div>";
      }).join("")
    : '<div class="menu-item muted">没有匹配的合同</div>';
  box.hidden = false;
}
function acBindContractSearch() {
  const q = $("#ac-contract-q"), menu = $("#ac-contract-menu"), sel = $("#ac-contract");
  if (!q || !menu || !sel) return;
  q.addEventListener("input", function () { acContractRenderMenu(q.value); });
  q.addEventListener("focus", function () { acContractRenderMenu(q.value); });
  menu.addEventListener("mousedown", function (e) {
    const it = e.target.closest("[data-ac-pick]");
    if (!it) return;
    e.preventDefault();                     // 别让输入框先失焦
    sel.value = it.getAttribute("data-ac-pick");
    sel.dispatchEvent(new Event("change", { bubbles: true }));
    acContractSyncText();
    menu.hidden = true;
  });
  q.addEventListener("keydown", function (e) { if (e.key === "Escape") menu.hidden = true; });
  document.addEventListener("click", function (e) {
    if (!menu.hidden && !e.target.closest("#ac-contract-wrap")) menu.hidden = true;
  });
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", acBindContractSearch);
} else {
  acBindContractSearch();
}

async function runPatrol(tipEl) {
  if (tipEl) tipEl.textContent = "巡检中……（备份→扫描→探测→驾驶舱）";
  try {
    const r = await api("/api/patrol", {});
    toast(r.ok ? "巡检完成" : "巡检异常（详见输出）", r.ok ? "ok" : "err");
    if (tipEl) tipEl.textContent = (r.output || r.error || "").split("\n")[0];
    await loadOverview();
  } catch (e) { toast("巡检失败: " + e.message, "err"); if (tipEl) tipEl.textContent = ""; }
}
$("#quick-patrol").addEventListener("click", () => runPatrol($("#patrol-tip")));
$("#quick-refresh").addEventListener("click", () => { loadOverview(); toast("已刷新"); });

/* ---------------- 对话 ---------------- */
// 示例问题：点击即填入输入框并发送
// 2026-11-25：「当前有哪些逾期合同？怎么推进？」原来排第一 —— 它要求模型把整张台账推一遍，
// 是实测最容易把输出长度吃满、正文变空的那种问法。默认示例改成"短问题"，别让用户第一下就撞墙。
const EXAMPLES = ["逾期金额最大的 5 个项目是哪些？", "诉讼时效中断有哪些法定事由？",
  "业主说「等审计结果」怎么回？", "帮我梳理工信部投诉平台要准备的材料"];
$("#examples").innerHTML = EXAMPLES.map(e => `<button class="btn">${e}</button>`).join("");
$$("#examples .btn").forEach(b => b.addEventListener("click", () => { $("#chat-input").value = b.textContent; sendChat(); }));

async function sendChat() {
  const text = $("#chat-input").value.trim();
  if (!text) return;
  // 「类型」＝知识库查询（2026-10-19 第三十三轮）：主输入框内容当检索词，直接查本地
  // 知识库原文，**不进模型**（结果直接落在下方对话区，以聊天气泡形式展示）。
  if (CHAT_STATE.mode === "kb") {
    $("#chat-input").value = "";
    await kbSearch(text);
    return;
  }
  if (CHAT_STATE.mode === "agent") {
    $("#chat-input").value = "";
    CHAT_HISTORY.push({ role: "user", content: text });
    await sendAgent(text);
    return;
  }
  const kb = CHAT_STATE.kb === "1";             // 是否注入向量检索片段
  const provider = CHAT_STATE.provider;         // 模型通道：deepseek | workbuddy
  addMsg("user", text);
  chatHistPush("user", text);
  $("#chat-input").value = "";
  const thinking = addMsg("assistant", "", true);
  try {
    const r = await api("/api/chat", {messages: CHAT_HISTORY.concat([{role: "user", content: text}]),
                                      kb, provider});
    if (!r.ok) throw new Error(r.error || "调用失败");
    CHAT_HISTORY.push({role: "user", content: text}, {role: "assistant", content: r.content});
    // 2026-12-09：模型回复本来带 markdown，直接 textContent 会显示成满屏星号。
    thinking.querySelector(".body").innerHTML = mdToHtml(r.content);
    attachCopyBtn(thinking, r.content, text);
    chatHistPush("assistant", r.content);
    clampAssistantBubble(thinking);          // 长回复默认折叠，别让一条消息占满整屏
    // 「本次链路」卡与气泡上的「脱敏/分级」徽标均已按用户口径删除（2026-10-16）：
    // 自建云服务器运维，不再做脱敏与数据分级。只有「降级到备用通道」这条不能静默，
    // 仍挂一条副徽标；延迟仍在顶栏胶囊。
    if (r.fallback_note) attachNoteBadge(thinking, "已降级：" + r.fallback_note);
    // 2026-11-25：被长度上限截断的答案，和完整答案长得一模一样 —— 必须挂徽标说出来。
    if (r.truncated) attachNoteBadge(thinking, "回答较长，已在长度上限处截断；说「接着写」可续");
    if (r.retried) attachNoteBadge(thinking, "首次因思考占满长度失败，已自动关思考重答");
    $("#status-latency").textContent = (r.latency_ms || "--") + " ms";
    if (r.provider) $("#status-provider").textContent = r.provider === "workbuddy" ? "WorkBuddy" : "DeepSeek";
  } catch (e) {
    thinking.querySelector(".body").textContent = "调用失败：" + e.message +
      "\n（守护功能不依赖模型：巡检/时效/利息/驾驶舱照常可用）";
    attachRetry(thinking, text);        // 2026-11-25：失败给一键重试，别让用户重打一遍
  }
}

/* 失败后一键重问：把原话放回输入框重发（失败的问题不在 CHAT_HISTORY 里，重发不会重复上下文）。 */
function attachRetry(el, text) {
  const bubble = el && el.querySelector(".bubble");
  if (!bubble || !text) return;
  const b = document.createElement("button");
  b.className = "btn";
  b.textContent = "重试一次";
  b.style.marginTop = "8px";
  b.addEventListener("click", () => {
    if (!bubble.isConnected) return;
    b.disabled = true;
    $("#chat-input").value = text;
    sendChat();
  });
  bubble.appendChild(b);
}
/* ---------------- 智能体（2026-12-09 P0） ----------------
 * 与「智能模式」的区别：不把台账切片塞给模型让它"照着答"，而是让模型**调工具**去查、去改。
 * 一次问答可能 3–8 步，所以走流式（NDJSON）：每调一个工具推一条事件，
 * 界面先显示"正在查台账…"，不用盯着空白等十几秒。
 * 写操作：服务端只回确认卡 + 票据，用户点「确认执行」由前端直接调 /api/agent/confirm
 * （参数存在服务端票据里，不回传、不经模型）—— 这才是真的"人点了才算"。 */
const AGENT_TOOL_CN = {
  pools: "池清单", overview: "首页态势", ledger_list: "台账列表", contract_detail: "合同详情",
  contract_payments: "收款明细", contract_actions: "催收流水", contract_search: "搜合同",
  alerts: "告警清单", dashboard: "驾驶舱", collection_queue: "催收队列",
  import_fields: "导入字段", kb_search: "知识库检索", contract_add: "新增登记",
  contract_edit: "台账修改", nodes_set: "登记节点", payment_add: "登记收款",
  progress_set: "改项目状态", node_delete: "删除节点",
  node_attach_upload: "上传凭证", node_attach_delete: "删除凭证",
  zone_stats: "片区分布", export_contracts: "导出清单",
};
function agToolName(t) { return AGENT_TOOL_CN[t] || t || "工具"; }

/* 确认卡里的字段名要给人看，不能把 counterparty 这种英文键直接甩出来。
 * 只列常用字段；没收录的就显示原键 —— 宁可生硬也不要编一个中文名。 */
const AG_FIELD_CN = {
  name: "项目名称", counterparty: "甲方全称", amount: "实际合同额", amount_type: "金额性质",
  zone: "所属片区", progress: "项目进度", sign_date: "签订日期", delivery_date: "交付日期",
  acceptance_date: "竣工验收日", pay_term_days: "约定付款期限", status: "合同状态",
  cp_type: "业主类型", dispute_clause: "争议解决方式", arbitrator: "仲裁机构",
  interest_clause: "逾期利率条款", paid_amount: "已回款金额",
};
function agField(k) { return AG_FIELD_CN[k] || k; }

/* 把「待确认的参数」翻成人话；翻不出来就原样列 JSON —— 不猜、不美化 */
function agDescribePending(p) {
  const t = (p && p.tool) || "";
  const a = (p && p.args) || {};
  if (!p || !p.tool) return '<div class="ag-sub">（参数未返回，请刷新后重试）</div>';
  if (t === "contract_edit" && a.changes) {
    const rows = Object.keys(a.changes).map(k =>
      `<li><span class="ag-k">${esc(agField(k))}</span> → <b>${esc(a.changes[k])}</b></li>`).join("");
    return `<div class="ag-sub">合同 <b>${esc(a.contract_id || "")}</b>${a.pool ? "（" + esc(poolName(a.pool)) + "）" : ""}</div><ul class="ag-list">${rows}</ul>`;
  }
  if (t === "nodes_set" && Array.isArray(a.nodes)) {
    const rows = a.nodes.map(n =>
      `<li><b>${esc(n.desc || "")}</b> ${esc(n.amount || "")} 元${n.due_date ? "，到期 " + esc(n.due_date) : ""}</li>`).join("");
    return `<div class="ag-sub">合同 <b>${esc(a.contract_id || "")}</b>，共 ${a.nodes.length} 个节点${a.sync ? "（未列出的节点会被删除）" : ""}</div><ul class="ag-list">${rows}</ul>`;
  }
  if (t === "contract_delete") {
    // 删除合同是不可逆的：写清删哪一份、连带删什么
    return `<div class="ag-sub">合同 <b>${esc(a.contract_id || "")}</b>`
      + `${a.pool ? "（" + esc(poolName(a.pool)) + "）" : ""}</div>`
      + `<div class="ag-sub">会连同它的应收节点与收款明细一起删除，<b>不可恢复</b>。</div>`
      + `${a.reason ? '<div class="ag-sub">原因：' + esc(a.reason) + "</div>" : ""}`;
  }
  if (t === "node_delete") {
    return `<div class="ag-sub">合同 <b>${esc(a.contract_id || "")}</b>，删除节点 <b>${esc(a.node_id || "")}</b></div>`;
  }
  if (t === "node_attach_delete") {
    return `<div class="ag-sub">合同 <b>${esc(a.contract_id || "")}</b> 节点 <b>${esc(a.node_id || "")}</b>${a.file_name ? "，凭证 " + esc(a.file_name) : "（全部凭证）"}</div>`;
  }
  return `<pre class="ag-pre">${esc(JSON.stringify(a, null, 2))}</pre>`;
}

/* 给模型的上下文要先洗掉"界面已渲染/点卡片"这类句子：
 * 本地历史里存着早期版本的错话，模型会照着模仿（2026-12-09 实测）。 */
function agStripUiClaims(t) {
  return String(t || "").split(/(?<=[。；！？\n])/).filter(s => !/(界面|页面|表格|卡片)/.test(s)).join("").trim();
}

/* 导出件下载卡：链接 2 小时有效、需登录，卡上直接写清 */
function agFileCard(evt) {
  const name = esc(evt.filename || "导出文件");
  const meta = (evt.rows ? "共 " + evt.rows + " 条 · " : "") + "点这里下载，链接 2 小时内有效";
  return `<a class="ag-file" href="${esc(evt.url)}" download>
    <span class="ag-file-ico">↓</span>
    <span class="ag-file-body"><b>${name}</b><span>${esc(meta)}</span></span></a>`;
}

function agStep(stepsEl, label, cls) {
  const d = document.createElement("div");
  d.className = "ag-step" + (cls ? " " + cls : "");
  d.innerHTML = `<i class="ag-dot"></i><span>${esc(label)}</span>`;
  stepsEl.appendChild(d);
  return d;
}

async function sendAgent(text) {
  addMsg("user", text);
  chatHistPush("user", text);
  const el = addMsg("assistant", "", true);
  const body = el.querySelector(".body");
  body.innerHTML = '<div class="ag-steps"></div><div class="ag-rows"></div><div class="ag-files"></div>'
                 + '<div class="ag-text"></div><div class="ag-card-slot"></div>';
  const stepsEl = body.querySelector(".ag-steps");
  const rowsEl = body.querySelector(".ag-rows");
  const filesEl = body.querySelector(".ag-files");
  const textEl = body.querySelector(".ag-text");
  const cardEl = body.querySelector(".ag-card-slot");
  const t0 = Date.now();
  let wd = null;              // 看门狗定时器（finally 里要清，必须在 try 外声明）
  agStep(stepsEl, "正在理解你的问题…", "live");

  const finishSteps = (label) => {
    const live = stepsEl.querySelector(".ag-step.live");
    if (live) live.classList.remove("live");
    agStep(stepsEl, label || ("完成 · " + ((Date.now() - t0) / 1000).toFixed(1) + " 秒"), "done");
  };

  try {
    // 看门狗（2026-12-10 线上"卡住"）：流被静默掐断时，没有 final 就永远转圈。
    // 45 秒没新事件 → 提示"仍在等待"；180 秒 → 主动中止并报错可重试。
    const AC = new AbortController();
    let lastEvt = Date.now();
    let gotFinal = false;
    wd = setInterval(() => {
      const idle = Date.now() - lastEvt;
      const live = stepsEl.querySelector(".ag-step.live");
      if (idle > 45000 && live) live.textContent = "模型响应较慢，仍在等待…（" + Math.round(idle / 1000) + "s）";
      if (idle > 180000) AC.abort();
    }, 5000);

    const resp = await fetch("/api/agent/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      signal: AC.signal,
      // 2026-12-09：以前没传 history，导致"问池→答润达→它又问哪个区"（模型每轮失忆）。
      // 智能体**固定走 DeepSeek**：它依赖原生工具调用（function calling），
      // 而 WorkBuddy 连接器通道不支持 —— 用连接器时模型一次工具都不调，
      // 却会答「文件已生成，点上面的卡片下载」（2026-12-09 用户实测，纯编造）。
      body: JSON.stringify({ message: text, stream: true, provider: "deepseek",
                             history: CHAT_HISTORY.slice(-12).map(m => (
                               m.role === "assistant"
                                 ? { role: m.role, content: agStripUiClaims(m.content) }
                                 : m)) }),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status + (resp.status === 401 ? "（未登录或会话过期）" : ""));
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
        if (evt.type === "ping") continue;      // 心跳：只续命，不显示
        if (evt.type === "call") {
          const live = stepsEl.querySelector(".ag-step.live");
          if (live) { live.classList.remove("live"); live.classList.add("ok"); }
          agStep(stepsEl, "调用「" + agToolName(evt.tool) + "」…", "live");
        } else if (evt.type === "result") {
          const live = stepsEl.querySelector(".ag-step.live");
          if (live) {
            live.classList.remove("live");
            live.classList.add(evt.ok ? "ok" : "warn");
            if (!evt.ok) live.querySelector("span").textContent += "（这一步没成功）";
          }
        } else if (evt.type === "detail") {
          rowsEl.innerHTML = agDetailCard(evt.data || {});
          agBindDetail(rowsEl);
          el._detail = evt.data || {};
          el._rows = null;
        } else if (evt.type === "rows" && evt.rows && evt.rows.length) {
          rowsEl.innerHTML = agRowsTable(evt.rows, evt.total);
          agBindLinks(rowsEl);
          el._rows = evt.rows; el._total = evt.total;
        } else if (evt.type === "file") {
          if (evt.url) filesEl.insertAdjacentHTML("beforeend", agFileCard(evt));
        } else if (evt.type === "final") {
          gotFinal = true;
          handleAgentFinal(evt.data || {}, el, stepsEl, textEl, cardEl, finishSteps, text);
        }
      }
    }
    if (!gotFinal) {
      throw new Error("连接中断：这次没有等到结果，点重试再发一次");
    }
  } catch (e) {
    const timeout = e && e.name === "AbortError";
    finishSteps(timeout ? "超时" : "中断");
    textEl.innerHTML = `<div class="ag-err">`
      + esc(timeout ? "等了 3 分钟没有响应，已停止。点重试再发一次。" : ("出错了：" + e.message))
      + "</div>";
    attachRetry(el, text);
  } finally {
    if (wd) clearInterval(wd);
  }
}

function handleAgentFinal(d, el, stepsEl, textEl, cardEl, finishSteps, question) {
  const th = el.querySelector(".thinking");
  if (th) th.remove();
  if (d.needs_confirmation) {
    finishSteps("需要你确认");
    textEl.innerHTML = (d.text && d.text.indexOf("属于不可逆操作") < 0)
      ? mdToHtml(d.text) : "";
    renderConfirmCard(cardEl, d);
    return;
  }
  if (d.needs_choice) {
    finishSteps("有多份匹配");
    const items = (d.candidates || []).map(c =>
      `<li><b>${esc(poolName(c.pool))}</b> · ${esc(c.contract_id)} · ${esc(c.name || "")}</li>`).join("");
    textEl.innerHTML = `<div class="ag-say">这个编号在两个池里都有，请说明看哪一份：</div><ul class="ag-list">${items}</ul>`;
    return;
  }
  if (d.ok) {
    finishSteps();
    textEl.innerHTML = mdToHtml(d.text || "（没有内容）");
    attachCopyBtn(el, d.text || "", question);   // 参数名是 question，写 text 会 undefined（同一 bug 第二处）
    chatHistPush("assistant", d.text || "");
    // 同步进模型上下文（原来只写本地存储、没进 CHAT_HISTORY，等于下一轮还是失忆）
    CHAT_HISTORY.push({ role: "assistant", content: d.text || "" });
    clampAssistantBubble(el);
  } else {
    finishSteps("没完成");
    textEl.innerHTML = `<div class="ag-err">${esc(d.error || "没得到结果")}</div>`;
    attachRetry(el, question);
  }
}

/* 确认卡：点「确认执行」由前端直接调接口；参数在服务端票据里，不回传也不经过模型 */
function renderConfirmCard(cardEl, d) {
  const tok = d.confirm_token || "";
  const p = d.pending || {};
  const _isDel = p.tool === "contract_delete";
  cardEl.innerHTML =
    `<div class="ag-card">
       <div class="ag-card-hd">${_isDel ? "需要你确认后才会删除" : "需要你确认后才会执行" + (p.title ? "：" + esc(p.title) : "")}</div>
       <div class="ag-card-bd">${agDescribePending(p)}</div>
       <div class="ag-card-ft">
         <button type="button" class="btn primary" data-act="ok">${_isDel ? "确认删除" : "确认执行"}</button>
         <button type="button" class="btn" data-act="no">取消</button>
         <span class="ag-ttl">5 分钟内有效</span>
       </div>
     </div>`;
  const okBtn = cardEl.querySelector('[data-act="ok"]');
  const noBtn = cardEl.querySelector('[data-act="no"]');
  noBtn.addEventListener("click", () => {
    cardEl.innerHTML = '<div class="ag-sub">已取消，没有改动任何数据。</div>';
  });
  okBtn.addEventListener("click", async () => {
    okBtn.disabled = true; noBtn.disabled = true;
    okBtn.textContent = "执行中…";
    try {
      const r = await api("/api/agent/confirm", { confirm_token: tok });
      if (r && r.ok) {
        const bad = ((r.verify || {}).checks || []).filter(c => !c.same);
        cardEl.innerHTML = `<div class="ag-done">已执行${bad.length
          ? "，但回读对不上：" + esc(bad.map(c => c.field).join("、"))
          : "，并已回读核对"}</div>` + (r.note ? `<div class="ag-sub">${esc(r.note)}</div>` : "");
        if (typeof loadOverview === "function") { try { loadOverview(); } catch (e) {} }
      } else {
        cardEl.innerHTML = `<div class="ag-err">没执行成功：${esc((r && r.error) || "未知原因")}</div>`;
        okBtn.disabled = false; noBtn.disabled = false;
        okBtn.textContent = "确认执行";
      }
    } catch (e) {
      cardEl.innerHTML = `<div class="ag-err">执行失败：${esc(e.message)}</div>`;
      okBtn.disabled = false; okBtn.textContent = "确认执行";
    }
  });
}

/* ---------------- Markdown 渲染（2026-12-09） ----------------
 * 模型回答天生带 markdown（**加粗**、有序列表、表格）。原来直接 esc() 当纯文本显示，
 * 用户看到的是满屏星号和井号（2026-12-09 截图实测）。
 * 不引第三方库（要能离线部署），自己写一个够用的：**先整体转义、再按行解析**，
 * 所以模型输出里的 <script> 不会被执行。
 * 支持：标题 / 粗体 / 斜体 / 行内代码 / 代码块 / 有序无序列表 / 表格 / 引用 / 分隔线 / 链接。 */
function mdInline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https?:[^\s)]+)\)/g,
             '<a href="$2" target="_blank" rel="noopener">$1</a>');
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
    if (/^```/.test(ln.trim())) {                       // 代码块
      closeList(); i++;
      const buf = [];
      while (i < lines.length && !/^```/.test(lines[i].trim())) { buf.push(lines[i]); i++; }
      i++;
      out.push('<pre class="md-pre"><code>' + buf.join("\n") + "</code></pre>");
      continue;
    }
    // 表格：当前行有竖线，且下一行是 |---|---| 这种分隔行
    if (/\|/.test(ln) && i + 1 < lines.length &&
        /^\s*\|?[\s:-]*\|[\s:|-]*$/.test(lines[i + 1]) && /-/.test(lines[i + 1])) {
      closeList();
      const cells = r => r.replace(/^\s*\|/, "").replace(/\|\s*$/, "").split("|").map(c => c.trim());
      const head = cells(ln);
      i += 2;
      const rows = [];
      while (i < lines.length && /\|/.test(lines[i]) && lines[i].trim()) { rows.push(cells(lines[i])); i++; }
      out.push('<div class="md-tbl-wrap"><table class="md-tbl"><thead><tr>' +
        head.map(h => "<th>" + h + "</th>").join("") + "</tr></thead><tbody>" +
        rows.map(r => "<tr>" + r.map(c => "<td>" + c + "</td>").join("") + "</tr>").join("") +
        "</tbody></table></div>");
      continue;
    }
    const h = ln.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      closeList();
      const lv = Math.min(h[1].length + 2, 6);
      out.push("<h" + lv + ' class="md-h">' + mdInline(h[2]) + "</h" + lv + ">");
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
    // 注意：整段已先 esc()，所以行首的 `>` 已变成 `&gt;` —— 两种都要认
    if (/^\s*(?:&gt;|>)\s?/.test(ln)) {
      closeList();
      out.push("<blockquote>" + mdInline(ln.replace(/^\s*(?:&gt;|>)\s?/, "")) + "</blockquote>");
      i++; continue;
    }
    if (/^\s*(-{3,}|\*{3,})\s*$/.test(ln)) { closeList(); out.push('<hr class="md-hr">'); i++; continue; }
    if (!ln.trim()) { closeList(); i++; continue; }
    closeList(); out.push('<p class="md-p">' + mdInline(ln) + "</p>"); i++;
  }
  closeList();
  return '<div class="md">' + out.join("") + "</div>";
}

/* 复制：局域网走 http 时 navigator.clipboard 可能不可用，退回到 execCommand */
async function copyText(t) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(t);
      return true;
    }
  } catch (e) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = t;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch (e) { return false; }
}

/* 每条回答底部挂「复制」——复制的是 markdown 原文，粘到文档里还是带格式的 */
function attachCopyBtn(msgEl, md, question) {
  const bubble = msgEl && msgEl.querySelector(".bubble");
  if (!bubble || !md) return;
  const bar = document.createElement("div");
  bar.className = "msg-acts";
  const b = document.createElement("button");
  b.type = "button";
  b.className = "msg-copy";
  b.textContent = "复制";
  b.title = "复制这段回答的 Markdown 原文";
  b.addEventListener("click", async () => {
    const ok = await copyText(md);
    b.textContent = ok ? "已复制" : "复制失败";
    setTimeout(() => { b.textContent = "复制"; }, 1500);
  });
  bar.appendChild(b);

  // 重发（2026-12-10 用户口径）：断线/答偏了不用手打一遍，点一下把问题再发一次
  const q = String(question || "").trim();
  if (q) {
    const re = document.createElement("button");
    re.type = "button";
    re.className = "msg-copy msg-retry";
    re.textContent = "重发";
    re.title = "把这句话重新发一次";
    re.addEventListener("click", () => {
      const box = $("#chat-input");
      if (!box) return;
      box.value = q;
      // 按当前模式选入口：智能体走 sendAgent，其余走 sendChat（与输入框回车同一条路）
      if (CHAT_STATE.mode === "agent" && typeof sendAgent === "function") sendAgent(q);
      else if (typeof sendChat === "function") sendChat();
    });
    bar.appendChild(re);
  }
  bubble.appendChild(bar);
}

/* ---------------- 工具结果 → 真表格（2026-12-09 P1） ----------------
 * 不渲染模型那段 markdown 里的表：模型可能漏行、改数、或者只用文字描述。
 * 这里画的是**工具真实返回**的行，点编号直接跳台账（`gotoLedgerContract`）。
 * 列名从 `COL` 取（列定义单源），取不到的才写死，避免这里变成第二套列定义。 */
let _agCols = null;
function agCols() {
  if (_agCols) return _agCols;
  const amtKey = Object.keys(COL).find(k => COL[k] && COL[k].key === "amount");
  _agCols = [
    { k: "cid", label: (COL.cid && COL.cid.label) || "合同编号" },
    { k: "name", label: (COL.name && COL.name.label) || "项目名称" },
    { k: "cp", label: (COL.owner && COL.owner.label) || "业主单位" },
    { k: "amt", label: amtKey ? COL[amtKey].label : "实际合同额", num: true },
    { k: "prog", label: "项目进度" },
  ];
  return _agCols;
}

function agMoney(v) {
  const n = Number(String(v == null ? "" : v).replace(/,/g, ""));
  return isFinite(n) && String(v).trim() !== ""
    ? n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : (v || "");
}

/* 单份合同详情卡（2026-12-10）：与独立页同款结构与 class，样式在 styles.css 里另有一份 */
const AG_EXTRA_CN = { contract_id: "合同编号", contract_no: "档案编号", district: "区",
                      zone: "所属片区", status: "合同状态", paid_amount: "已回款金额",
                      amount: "实际合同额", name: "项目名称", counterparty: "业主",
                      progress: "项目进度", sign_date: "签订日期", acceptance_date: "竣工验收日" };
const AG_NODE_ST = { PAID: "已付", UNPAID: "未付", PART: "部分", PARTIAL: "部分",
                     WAIT: "待付", CANCEL: "作废", "": "—" };

function agDetailCard(data) {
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
  const label = (k) => L[k] || agField(k) || AG_EXTRA_CN[k] || k;
  const kv = (k, v) => `<div class="dl-kv ${money.indexOf(k) >= 0 ? "money" : ""}">`
    + `<span class="dl-k">${esc(label(k))}</span><span class="dl-v">${esc(fmt(k, v))}</span></div>`;
  const shown = key.filter(k => k in c).map(k => kv(k, c[k])).join("");
  const rest = Object.keys(c).filter(k => key.indexOf(k) < 0 && k !== "id" && k !== "nodes"
                    && String(c[k] || "").trim() !== "" && String(c[k]) !== "/");
  const nodeRows = nodes.length
    ? `<div class="dl-sec">应收节点 ${nodes.length} 个</div>
       <table class="dl-tbl"><thead><tr><th>节点</th><th>名称</th><th class="num">金额</th>
       <th class="num">已收</th><th>应付日</th><th>状态</th></tr></thead><tbody>`
      + nodes.map(n => `<tr><td>${esc(n.node_no || "")}</td><td>${esc(n.desc || "")}</td>`
          + `<td class="num">${esc(fmt("amount", n.amount))}</td>`
          + `<td class="num">${esc(fmt("paid_amount", n.paid_amount))}</td>`
          + `<td>${esc(n.due_date || "—")}</td>`
          + `<td>${esc(AG_NODE_ST[String(n.status || "").toUpperCase()] || n.status || "—")}</td></tr>`).join("")
      + `</tbody></table>`
    : `<div class="dl-sec">还没有应收节点</div>`;
  return `<div class="dl-card">
      <div class="dl-hd"><b>${esc(c.contract_id || "")}</b><span>${esc(c.name || "")}</span></div>
      <div class="dl-grid">${shown}</div>
      ${nodeRows}
      <div class="dl-more">
        <button type="button" class="dl-toggle">全部字段（${rest.length} 项）</button>
        <div class="dl-grid dl-rest">${rest.map(k => kv(k, c[k])).join("")}</div>
      </div>
      <div class="dl-ft">收款明细 ${data.payment_count || 0} 笔 · 催收动作 ${data.action_count || 0} 条</div>
    </div>`;
}

function agBindDetail(box) {
  box.querySelectorAll(".dl-toggle").forEach(b => {
    b.addEventListener("click", () => {
      const m = b.closest(".dl-more");
      m.classList.toggle("open");
      b.textContent = m.classList.contains("open") ? "收起字段"
        : "全部字段（" + m.querySelectorAll(".dl-kv").length + " 项）";
    });
  });
}

function agRowsTable(rows, total) {
  const cols = agCols();
  const th = cols.map(c => `<th${c.num ? ' class="num"' : ""}>${esc(c.label)}</th>`).join("");
  const body = rows.map(r => {
    const tds = cols.map(c => {
      if (c.k === "cid") {
        return `<td><a href="javascript:void 0" class="ag-link" data-ref="${esc(r.ref)}" ` +
               `data-cid="${esc(r.cid)}" data-name="${esc(r.name)}">${esc(r.cid)}</a></td>`;
      }
      if (c.k === "amt") return `<td class="num">${esc(agMoney(r.amt))}</td>`;
      return `<td>${esc(r[c.k] || "")}</td>`;
    }).join("");
    return `<tr>${tds}</tr>`;
  }).join("");
  const more = (total && Number(total) > rows.length)
    ? `<div class="ag-sub">共 ${esc(String(total))} 条，这里显示前 ${rows.length} 条；要看全部请去台账按条件筛选。</div>`
    : "";
  return `<div class="md-tbl-wrap"><table class="md-tbl ag-tbl"><thead><tr>${th}</tr></thead>` +
         `<tbody>${body}</tbody></table></div>${more}`;
}

/* 点表格里的合同编号 → 跳台账并定位（与首页同一入口，铁律 32） */
function agBindLinks(root) {
  root.querySelectorAll(".ag-link").forEach(a => a.addEventListener("click", () => {
    gotoLedgerContract(a.dataset.cid, a.dataset.ref, a.dataset.name);
  }));
}

/* ---------------- 对话历史（2026-12-09 P1） ----------------
 * 只存本地（localStorage），按账号分开：换个人登录看不到别人的对话。
 * 不建库、不上云 —— 里面可能有合同名和金额，存浏览器已经够用，也够私。
 * 上限 60 条，超出从头部丢；`CHAT_HISTORY`（发给模型的上下文）只取最近 6 轮。 */
const CHAT_HIST_MAX = 60;
function chatHistKey() { return "htcs.chat.v1." + (window.MY_UID || "anon"); }
function chatHistLoad() {
  try { return JSON.parse(localStorage.getItem(chatHistKey()) || "[]") || []; } catch (e) { return []; }
}
function chatHistPush(role, content) {
  if (!content) return;
  const arr = chatHistLoad();
  arr.push({ r: role, c: String(content), t: Date.now() });
  try { localStorage.setItem(chatHistKey(), JSON.stringify(arr.slice(-CHAT_HIST_MAX))); } catch (e) {}
}
function chatHistClear() {
  try { localStorage.removeItem(chatHistKey()); } catch (e) {}
}

/* 把历史画回对话区，并把最近 6 轮塞进 CHAT_HISTORY（模型上下文） */
function renderChatHistory() {
  const arr = chatHistLoad();
  if (!arr.length) return;
  let lastQ = "";
  arr.forEach(m => {
    if (m.r === "user") { lastQ = m.c; addMsg("user", m.c); return; }
    const el = addMsg("assistant", "", false);
    el.querySelector(".body").innerHTML = mdToHtml(m.c);
    attachCopyBtn(el, m.c, lastQ);
    clampAssistantBubble(el);
  });
  CHAT_HISTORY = arr.slice(-12).map(m => ({ role: m.r === "user" ? "user" : "assistant", content: m.c }));
}

let CHAT_HISTORY = [];
// 对话选项状态：合同上下文 / 片段检索 / 模型通道 / 类型（由底部工具按钮的二级菜单维护）
// ⚠️ 原 sanitize（输入框脱敏开关）已随脱敏功能一并删除（2026-10-16）。
// mode（2026-10-19 第三十三轮用户口径）：类型 —— "ai"＝智能模式（默认，调 DeepSeek API 问答，
//   即现在的问答模式）；"kb"＝知识库查询（主输入框发的内容当检索词，走本地知识库、不进模型，
//   结果直接落在对话区）。
// ⚠️ 键名仍用 "ai"/"kb"（内部标识不对外），界面文案＝智能模式 / 知识库查询。
// 2026-11-13：去掉 contract —— AI 不再接受前端指定的"上下文合同"，改由服务端按问题自动识别。
// 2026-12-09 用户口径：默认「智能体」。原因不是赶时髦 —— 用户问「帮我新建一个合同」时，
// 智能模式没有工具，只能把人挡在门外让他去网页填表；默认智能体才符合"助手能干活"的预期。
let CHAT_STATE = { kb: "1", provider: "deepseek", mode: "agent" };

/* 二级菜单数据源与渲染 */
// 2026-11-13：CONTRACT_NONE 随「上下文」一起删除（AI 改由服务端按问题自动识别合同）。
const KB_OPTIONS = [
  { value: "1", name: "知识库检索", sub: "催收 模板/法条/文书模板" },
  { value: "0", name: "关闭片段检索", sub: "不注入向量检索片段" },
];
// 2026-12-09 用户口径：WorkBuddy **不是强依赖**（客户多数直接用 /agent），
// 所以它只是可选外挂，且**不支持工具调用** —— 智能体模式下不提供这个选项。
const PROVIDER_OPTIONS = [
  { value: "deepseek", name: "DeepSeek 云端（默认）", sub: "云端直连 · 支持工具调用" },
  { value: "workbuddy", name: "WorkBuddy 连接器（可选）", sub: "需自配连接器 · 不支持工具调用，只能问答" },
];
// 类型：「智能模式」（默认）/「知识库查询」 —— 与「片段检索」开关是两回事：
// 后者只是给 AI 的提问**附带**检索片段，前者是把输入框内容**整句当作检索词**去查原文（不调用模型）。
const MODE_OPTIONS = [
  { value: "ai", name: "智能模式（默认）", sub: "调 DeepSeek API 问答：结合上方选项与台账切片作答" },
  { value: "kb", name: "知识库查询", sub: "查原文：输入框内容当检索词，结果直接落在对话区" },
  // 2026-12-09 智能体（P0）：不再"让模型凭上下文猜"，而是通过工具真的去查/去改。
  // 写操作一律先出确认卡，点「确认执行」才落库（/api/agent/confirm，不经模型）。
  { value: "agent", name: "智能体", sub: "自己查台账、按需调接口；改数据前要你点头" },
];
/* ---------------- 池列表（必须声明在文件上部） ----------------
 * 2026-11-27：四个 `let` 原来在文件下半部「池」那一节，移到此处。
 * 原因：`F_LG` / `F_RM` 的 emptyText 和统计口径菜单都在**模块顶层**求值时就调
 * `poolName()`，声明晚一步 = TDZ（`Cannot access 'POOLS' before initialization`）
 * = 整个 app.js 从那一行起不再执行，首页只剩空壳（实测踩过）。 */
let POOLS = [];
let POOLS_LOADED = false;
// 池的新建/改名/删除只给超级管理员和企业管理员（2026-11-11 用户口径）。
// 后端 /api/pool_save、/api/pool_del 各自也校验，这里只管界面别把按钮摆给人家看。
let POOL_CAN_MANAGE = false;
// 当前池列表属于哪家企业（/api/pools 返回）。删池时**必须一起带上** ——
// 池 key（p3 这种）只是企业内局部编号，两家企业都可能有 p3。
let POOL_COMPANY_ID = "";

// 统计口径（2026-10-20 双池）：默认「合算」，可切「台账」/「主表」单独看。
// 首页 KPI + 驾驶舱共用这一份状态与菜单。
// ⚠️ 池名**不在这里写死**（2026-11-27 改）：一律走 poolName()，唯一来源 = `/api/pools` → `pool` 表。
//    以后在设置里改池名，界面自动跟着变，不需要改代码、不需要发版。
function scopeOptions() {
  return [
    { value: "all", name: "合算（默认）", sub: `${poolName("ledger")} + ${poolName("main")} 合并统计` },
    { value: "ledger", name: poolShort("ledger"), sub: `只看${poolName("ledger")}` },
    { value: "main", name: poolShort("main"), sub: `只看${poolName("main")}` },
  ];
}
let SCOPE_STATE = "all";
function renderMenu(id, items, current, render) {
  const menu = $(id);
  const title = menu.dataset.title || "";
  menu.innerHTML = `<div class="menu-title">${esc(title)}</div>` +
    items.map(it => {
      const sel = it.value === current ? " selected" : "";
      return `<button type="button" class="menu-item${sel}" data-value="${esc(it.value)}">${render(it)}</button>`;
    }).join("");
  $$(id + " .menu-item").forEach(el => el.addEventListener("click", () => {
    current = el.dataset.value;
    closeAllMenus();
    // 交由上层回调更新状态（通过返回值约定，这里用事件广播）
    document.dispatchEvent(new CustomEvent("menu-select", { detail: { id, value: el.dataset.value } }));
  }));
}

// 2026-11-13：renderContractMenu() 随「上下文」下拉一起删除。

function renderKbMenu() {
  renderMenu("#tool-kb-menu", KB_OPTIONS, CHAT_STATE.kb, it =>
    `<b>${esc(it.name)}</b><span class="mi-sub">${esc(it.sub || "")}</span>`);
  updateToolBtn("#tool-kb-btn", CHAT_STATE.kb, KB_OPTIONS);
}
function renderProviderMenu() {
  renderMenu("#tool-provider-menu", PROVIDER_OPTIONS, CHAT_STATE.provider, it =>
    `<b>${esc(it.name)}</b><span class="mi-sub">${esc(it.sub || "")}</span>`);
  updateToolBtn("#tool-provider-btn", CHAT_STATE.provider, PROVIDER_OPTIONS);
}
// 「回答方式」二级菜单（2026-10-19 第三十二轮）：与三个工具按钮同一套 renderMenu 机制。
function renderModeMenu() {
  renderMenu("#tool-mode-menu", MODE_OPTIONS, CHAT_STATE.mode, it =>
    `<b>${esc(it.name)}</b><span class="mi-sub">${esc(it.sub || "")}</span>`);
  updateToolBtn("#tool-mode-btn", CHAT_STATE.mode, MODE_OPTIONS);
}
// 「统计口径」二级菜单（2026-10-20 双池）：首页 KPI + 驾驶舱共用，两处按钮/菜单独立但同状态。
function renderScopeMenu() {
  const render = it => `<b>${esc(it.name)}</b><span class="mi-sub">${esc(it.sub || "")}</span>`;
  const opts = scopeOptions();          // 每次渲染现取池名：池改名后调一次就同步
  renderMenu("#wb-scope-menu", opts, SCOPE_STATE, render);
  updateToolBtn("#wb-scope-btn", SCOPE_STATE, opts);
  renderMenu("#dash-scope-menu", opts, SCOPE_STATE, render);
  updateToolBtn("#dash-scope-btn", SCOPE_STATE, opts);
}
// 副徽标：挂在回答气泡下面的一行小字。原「本次链路」卡删除后，像「已降级到备用通道」
// 这种不能静默的一次性说明就挂这里（原「脱敏/分级」正徽标已随脱敏功能删除，2026-10-16）。
function attachNoteBadge(el, txt) {
  const bubble = el && el.querySelector(".bubble");
  if (!bubble || !txt) return;
  const b = document.createElement("div");
  b.className = "msg-badge muted";
  b.textContent = txt;
  bubble.appendChild(b);
}

// 更新按钮上的简短标签（选中后显示当前值的简短名；未选择时仅显示类别名）
function updateToolBtn(btnSel, value, items) {
  const btn = $(btnSel);
  const it = items.find(i => i.value === value);
  const label = btn.dataset.label || btn.textContent.replace("▾", "").trim();
  if (!it || value === "") {
    btn.innerHTML = `${esc(label)}<span class="caret">▾</span>`;
    return;
  }
  const short = it.name.split("（")[0].split(" · ")[0];
  btn.innerHTML = `${esc(label)}: ${esc(short)}<span class="caret">▾</span>`;
}

/* 菜单开关：点按钮向上弹出，点外部关闭，互斥 */
function toggleMenu(toolId, menuId) {
  const menu = $(menuId);
  const btn = $(toolId + "-btn");
  const isOpen = menu.classList.contains("open");
  closeAllMenus();
  if (!isOpen) { menu.classList.add("open"); btn.classList.add("active"); }
}
function closeAllMenus() {
  $$(".tool-menu.open").forEach(m => m.classList.remove("open"));
  $$(".tool-btn.active").forEach(b => b.classList.remove("active"));
  closeCombo();      // 「我方公司」下拉一并关掉，保证全页面同一时刻只有一个菜单展开
  // 2026-11-24：文书「合同」下拉也在一这组里（同一个约定：全页只开一个菜单）
  if (typeof drCloseContractMenu === "function") drCloseContractMenu();
}
$("#tool-kb-btn").addEventListener("click", e => { e.stopPropagation(); toggleMenu("#tool-kb", "#tool-kb-menu"); });
$("#tool-provider-btn").addEventListener("click", e => { e.stopPropagation(); toggleMenu("#tool-provider", "#tool-provider-menu"); });
$("#tool-mode-btn").addEventListener("click", e => { e.stopPropagation(); toggleMenu("#tool-mode", "#tool-mode-menu"); });
$("#wb-scope-btn").addEventListener("click", e => { e.stopPropagation(); toggleMenu("#wb-scope", "#wb-scope-menu"); });
$("#dash-scope-btn").addEventListener("click", e => { e.stopPropagation(); toggleMenu("#dash-scope", "#dash-scope-menu"); });

/* AI 助手「使用须知」：二级弹出，点按钮开合、点外部或 ESC 关闭 */
const compHelpBtn = $("#comp-help-btn");
const compHelpPop = $("#comp-help-pop");
function toggleCompHelp(open) {
  const willOpen = (open === undefined) ? !compHelpPop.classList.contains("open") : open;
  compHelpPop.classList.toggle("open", willOpen);
  compHelpBtn.classList.toggle("active", willOpen);
}
compHelpBtn.addEventListener("click", e => { e.stopPropagation(); closeAllMenus(); toggleCompHelp(); });
document.addEventListener("click", e => { if (!(e.target.closest && e.target.closest("#comp-help"))) toggleCompHelp(false); });
document.addEventListener("keydown", e => { if (e.key === "Escape") toggleCompHelp(false); });
document.addEventListener("click", closeAllMenus);

/* 使用须知弹窗：点按钮打开，点遮罩/关闭按钮/ESC 关闭 */
const helpMask = $("#help-mask");
function openHelp() { helpMask.classList.add("open"); }
function closeHelp() { helpMask.classList.remove("open"); }
$("#help-btn").addEventListener("click", openHelp);
$("#help-close").addEventListener("click", closeHelp);
helpMask.addEventListener("click", e => { if (e.target === helpMask) closeHelp(); });
document.addEventListener("keydown", e => { if (e.key === "Escape" && helpMask.classList.contains("open")) closeHelp(); });

// 菜单选择回调：更新 CHAT_STATE 并重绘按钮标签
document.addEventListener("menu-select", e => {
  const { id, value } = e.detail;
  if (id === "#tool-kb-menu") { CHAT_STATE.kb = value; renderKbMenu(); }
  else if (id === "#tool-provider-menu") { CHAT_STATE.provider = value; renderProviderMenu(); }
  else if (id === "#tool-mode-menu") { CHAT_STATE.mode = value; renderModeMenu(); applyChatModeHint(true); }
  else if (id === "#wb-scope-menu" || id === "#dash-scope-menu") {
    SCOPE_STATE = value; renderScopeMenu();
    // 首页 KPI + 合同概况 + 驾驶舱都随口径重算（默认合算）
    loadOverview();
    if ($("#view-dashboard").classList.contains("active")) loadDashboard();
  }
});

function addMsg(who, text, thinking) {
  const el = document.createElement("div");
  el.className = "msg " + who;
  el.innerHTML = `<div class="avatar">${who === "user" ? "我" : "AI"}</div>
    <div class="bubble"><div class="body">${thinking ? '<span class="thinking"><i></i><i></i><i></i> 思考中…</span>' : esc(text)}</div></div>`;
  $("#chat-log").appendChild(el);
  $("#chat-log").scrollTop = 1e9;
  return el;
}

/* 长回复默认折叠（2026-10-22 用户口径）：
 * 模型偶尔会甩出一大段「能力清单 / 兜底话术」（例如用户只回了个「1」，却回一条几百字的
 * 选项表格 + 解释），一条消息就占满整屏，用户压根不想看。
 * 处理：助手纯文本气泡超过阈值时，默认只显示前 4 行 + 渐变遮罩，点「展开全文」再看全部。
 * 只作用于助手消息；用户消息、「思考中…」加载态、知识库卡片列表都不折叠。 */
const MSG_CLAMP_CHARS = 260;      // 低于这个字数不折叠，正常回答完全不受影响

function clampAssistantBubble(msgEl) {
  const bubble = msgEl && msgEl.querySelector(".bubble");
  const body = bubble && bubble.querySelector(".body");
  if (!body || msgEl.classList.contains("user")) return;
  const text = (body.textContent || "").trim();
  if (text.length < MSG_CLAMP_CHARS) return;

  body.classList.add("is-clamped");
  // 折叠后再量一次：宽屏下可能根本没溢出，那就撤销，避免出现「展开全文」却没东西可展
  requestAnimationFrame(() => {
    if (body.scrollHeight - body.clientHeight < 16) {
      body.classList.remove("is-clamped");
      return;
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "expand-btn";
    btn.textContent = "展开全文";
    btn.addEventListener("click", () => {
      const stillClamped = body.classList.toggle("is-clamped");
      btn.textContent = stillClamped ? "展开全文" : "收起";
    });
    bubble.appendChild(btn);
  });
}

$("#chat-send").addEventListener("click", sendChat);
$("#chat-input").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendChat(); }
});

/* 「类型」切换后的即时反馈（2026-10-19 第三十三轮）：改输入框占位符 + 切到「知识库查询」时给一句提示，
 * 让用户一眼知道「现在按发送＝去查知识库原文，不是问模型」。
 * mode="ai" 时不动占位符之外的东西（其他工具按钮照旧生效）。 */
function applyChatModeHint(announce) {
  const ta = $("#chat-input");
  if (!ta) return;
  const kbMode = CHAT_STATE.mode === "kb";
  const agMode = CHAT_STATE.mode === "agent";
  ta.placeholder = kbMode
    ? "输入检索词，Enter＝查知识库原文（结果直接显示在对话区）"
    : agMode
      ? "直接说要做什么，如「龙岗片区有多少份合同」「把 001 的甲方改成…」"
      : "输入催收/合同问题，Enter 发送，Shift+Enter 换行";
  // 只在用户**主动切换**时提示；页面初始化调用不该弹 toast。
  if (!announce) return;
  if (kbMode) toast("类型：知识库查询 —— 输入框内容将作为检索词查本地知识库", "ok");
  if (agMode) toast("类型：智能体 —— 会真的查台账、按需改数据；改动前要你确认", "ok");
}

/* 2026-11-13 用户口径：首页「合同概况」点行不再载入对话上下文（该功能已整体移除）。 */

/* ---------------- 知识库原文查询（结果直接落在对话区） ----------------
 * 手动检索：本地 TF-IDF 通道 + ima 云端通道，结果标记【待分析数据】
 * 展示形态：多个片段小框依次向下排列，框内右上角显示「已查到 xx 个片段」，
 * 点击小框弹出二级窗口看原文全文，点击框外关闭。
 * 2026-10-19 第三十三轮（用户口径）：入口收敛到底部「类型」按钮 → 选「知识库查询」后
 * 用**主输入框**检索；结果不再落到单独一张卡，而是**直接落进对话区**（AI 消息气泡里）。 */
let KB_DETAILS = [];      // 当前检索结果全文缓存（供详情弹窗取用）
async function kbSearch(q) {
  q = String(q == null ? "" : q).trim();
  if (!q) return toast("请输入检索词", "err");
  addMsg("user", q);                                   // 检索词先进对话区，便于回看
  const bubble = addMsg("assistant", "", true);        // 复用「思考中…」气泡
  const body = bubble.querySelector(".body");
  body.innerHTML = '<div class="muted">检索中…</div>';
  try {
    const r = await api("/api/kb_search?q=" + encodeURIComponent(q) + "&top=10");
    const local = (r.local || []);
    const imaHits = (r.ima && r.ima.ok) ? (r.ima.results || []) : [];
    KB_DETAILS = local.map(h => ({ title: h.title, doc_id: h.doc_id,
      score: h.score, full: h.full || h.snippet }))
      .concat(imaHits.map(x => ({ title: x.source, doc_id: "ima 云端",
      score: "", full: x.snippet })));
    const total = local.length + imaHits.length;
    if (!total) {
      body.innerHTML = '<div class="muted">知识库中未检索到相关片段</div>';
      return;
    }
    const cards = KB_DETAILS.map((h, i) => `
      <div class="kb-card" data-idx="${i}">
        <div class="kb-card-head"><b>${esc(h.title || "（无标题）")}</b></div>
        <div class="kb-card-sub">${h.score !== "" ? h.score + " · " : ""}${esc(h.doc_id)}</div>
        <div class="kb-card-snippet">${esc((h.full || "").slice(0, 160))}${(h.full || "").length > 160 ? "…" : ""}</div>
      </div>`).join("");
    const imaNote = (r.ima && !r.ima.ok)
      ? `<div class="muted" style="margin-top:8px">ima 云端通道：${esc(r.ima.error || "未启用")}（已降级本地）</div>` : "";
    body.innerHTML = `<div class="kb-hit-head">已查到 <b>${total}</b> 个片段 · 点任一片段看原文</div>${cards}${imaNote}`;
    // ⚠️ 用闭包捕获本条 h（不再依赖全局 KB_DETAILS）—— 多次检索交替点击也不会串数据
    body.querySelectorAll(".kb-card").forEach(el => {
      const h = KB_DETAILS[Number(el.dataset.idx)];
      el.addEventListener("click", () => openKbDetail(h));
    });
  } catch (e) { body.innerHTML = `<div class="muted">检索失败: ${esc(e.message)}</div>`; }
}

/* 知识库详情弹窗：点片段小框打开，显示原文全文；点框外/×/ESC 关闭 */
function openKbDetail(h) {
  if (!h) return;
  $("#kb-detail-title").textContent = h.title || "（无标题）";
  $("#kb-detail-meta").textContent = (h.score !== "" ? h.score + " · " : "") + h.doc_id;
  $("#kb-detail-body").textContent = h.full || "";
  $("#kb-detail-mask").classList.add("open");
}
function closeKbDetail() { $("#kb-detail-mask").classList.remove("open"); }
$("#kb-detail-close").addEventListener("click", closeKbDetail);
$("#kb-detail-mask").addEventListener("click", e => { if (e.target.id === "kb-detail-mask") closeKbDetail(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") closeKbDetail(); });

// 设置页：向量通道状态胶囊 + 重建索引按钮
/* 2026-11-28 知识库页「检索试跑」：直接调 /api/kb_search（对话里也是它），
 * 让人能当场看出知识库里有没有这段内容，而不是只看「已配置 / 未配置」。 */
async function kbTrySearch() {
  const out = $("#kb-try-out");
  if (!out) return;
  const box = $("#kb-try-q");
  const q = String((box && box.value) || "").trim();
  if (!q) { toast("先输入要检索的一句话"); return; }
  const tip = $("#kb-try-tip");
  if (tip) tip.textContent = "检索中…";
  out.innerHTML = "";
  try {
    const r = await api("/api/kb_search?" + new URLSearchParams({ q: q, top: "4" }).toString());
    const hits = r.local || [];
    if (tip) tip.textContent = hits.length ? "本地命中 " + hits.length + " 段" : "本地没有命中";
    if (!hits.length) {
      out.innerHTML = '<div class="kb-try-empty">知识库里没有匹配的内容。'
        + "换一种说法，或先在「索引维护」里重建索引。</div>";
      return;
    }
    out.innerHTML = hits.map(function (h, i) {
      const snip = String(h.snippet || "").replace(/\s+/g, " ").slice(0, 220);
      return '<div class="kb-hit">'
        + '<div class="kb-hit-h"><b>' + (i + 1) + "</b>"
        + '<span class="kb-hit-t">' + esc(h.title || h.doc_id || "") + "</span>"
        + "<em>" + esc(String(h.doc_id || "").replace(/^.*\//, "")) + "</em></div>"
        + '<div class="kb-hit-b">' + esc(snip) + "</div></div>";
    }).join("");
  } catch (e) {
    if (tip) tip.textContent = "";
    out.innerHTML = '<div class="kb-try-empty">检索失败：' + esc(e.message) + "</div>";
  }
}

/* 2026-11-28 向量通道页「检索自检」：拿几个固定问题跑本地检索，看命中几段、
 * 命中哪份文档。改完语料或重建索引后点一下，比盯块数更早发现「搜不到了」。
 * 问题挑的是催收业务里必须能查到的东西，不是随便凑的。 */
const KB_CHECK_QS = [
  "保修金要扣两年怎么算",
  "逾期天数从哪天起算",
  "催款函怎么写",
  "竣工验收后多久该付款",
];

async function kbSelfCheck() {
  const out = $("#kb-check-out");
  const tip = $("#kb-check-tip");
  const btn = $("#kb-check-btn");
  if (!out || !btn) return;
  btn.disabled = true;
  if (tip) tip.textContent = "自检中…";
  out.innerHTML = "";
  let okCount = 0;
  try {
    for (let i = 0; i < KB_CHECK_QS.length; i++) {
      const q = KB_CHECK_QS[i];
      let hits = [];
      try {
        const r = await api("/api/kb_search?" + new URLSearchParams({ q: q, top: "3" }).toString());
        hits = r.local || [];
      } catch (e) { hits = []; }
      if (hits.length) okCount++;
      const top = hits[0] || null;
      out.insertAdjacentHTML("beforeend",
        '<div class="kb-check-row' + (hits.length ? " ok" : " bad") + '">'
        + '<span class="kb-check-q">' + esc(q) + "</span>"
        + '<span class="kb-check-n">' + (hits.length ? "命中 " + hits.length + " 段" : "没有命中") + "</span>"
        + (top ? '<span class="kb-check-src">' + esc(String(top.title || top.doc_id || "").slice(0, 30)) + "</span>" : "")
        + "</div>");
    }
    if (tip) tip.textContent = KB_CHECK_QS.length + " 个问题，命中 " + okCount + " 个";
  } finally {
    btn.disabled = false;
  }
}

async function kbStatus() {
  try {
    const s = await api("/api/kb_status", null, true);
    // 2026-11-28：向量通道页重排为「概览 / 文件与构建 / 自检」，pill 行已删；
    // 这里统一走 set()（内部判空），不再裸赋值 —— 删元素时不会把整页带崩。
    const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
    const _loc = s.local || {};
    set("#kb-chunks", (_loc.chunks || 0) + " 块");
    set("#kb-vocab", Number(_loc.vocab || 0).toLocaleString() + " 词");
    set("#kb-avg", _loc.avg_chars ? _loc.avg_chars + " 字 / 块" : "—");
    set("#kb-ratio", _loc.chunks ? (Number(_loc.vocab || 0) / _loc.chunks).toFixed(1) + " 词 / 块" : "—");
    set("#kb-schema", _loc.schema != null ? "v" + _loc.schema : "—");
    const _b = Number(s.index_bytes || 0);
    set("#kb-bytes", _b > 0
      ? (_b >= 1048576 ? (_b / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(_b / 1024)) + " KB")
      : "—");
    set("#kb-mtime", s.index_mtime || "—");
    set("#kb-built", _loc.built_at || "—");
    const _rb = s.last_rebuild || {};
    set("#kb-last-rebuild", _rb.at
      ? _rb.at.slice(0, 16) + (_rb.user ? " · " + _rb.user : "")
      : "本次部署后还没有手动重建过");
    set("#kb-kpi-chunks", s.local.chunks);
    set("#kb-kpi-vocab", s.local.vocab);
    set("#kb-kpi-ima", s.ima_configured ? "已配置" : "未配置");
    // 2026-11-28 知识库页：索引概览 / 语料清单 / 状态行（都用这一次返回，不重复请求）
    set("#ima-chunks", s.local.chunks + " 块");
    set("#ima-vocab", Number(s.local.vocab || 0).toLocaleString() + " 词");
    set("#ima-shared", (s.local.shared_chunks != null ? s.local.shared_chunks : 0) + " 块");
    set("#ima-tags", (s.corpus_companies || []).length
      ? s.corpus_companies.join(" / ") : "无（全部共享）");
    set("#ima-built", s.local.built_at || "—");
    const kb = Number(s.index_bytes || 0);
    set("#ima-file", kb > 0
      ? "vector_index.json · " + (kb >= 1048576
          ? (kb / 1048576).toFixed(1) + " MB"
          : Math.max(1, Math.round(kb / 1024)) + " KB")
      : "vector_index.json");
    const list = $("#kb-corpus-list");
    if (list) {
      const rows = s.corpus_detail || [];
      list.innerHTML = rows.length
        ? rows.map(function (r) {
            const n = String(r.doc_id || "");
            return '<div class="corpus-row" title="' + esc(n) + '">'
              + '<span class="corpus-name">' + esc(n.replace(/^.*\//, "")) + "</span>"
              + "<em>" + (r.chunks || 0) + " 块</em></div>";
          }).join("")
          + '<div class="corpus-sum">共 ' + rows.length + " 份文档 · "
          + (s.local.chunks || 0) + " 块</div>"
        : '<div class="muted" style="font-size:12px;padding:6px 0">索引里还没有语料。</div>';
    }
  } catch (e) { toast("向量通道状态加载失败：" + e.message, "err"); }
}
$("#kb-rebuild").addEventListener("click", async () => {
  try {
    const r = await api("/api/kb_rebuild", {});
    toast(`索引已重建：${r.chunks} 块 / ${r.vocab} 词`, "ok");
    kbStatus();
  } catch (e) { toast(e.message, "err"); }
});

/* ---------------- 催收作战台 ----------------
 * 巡检 Alert 队列展示 + 单合同作业：应收节点（利息 Decimal 重算）与动作流水。
 * 「动作留痕 / 回执回填」表单对应后端幂等 append_action：confirmed_by 为空
 * 视为事实未发生，不计入时效中断与层级升级。 */

/* 动作类型 → 中文注释（与 index.html 下拉选项一致，表格展示用） */
const ACTION_TYPE_CN = {
  DEMAND_LETTER: "催款函（书面催告）", INVOICE: "发票（开票催款）", VISIT: "上门拜访/现场谈判", LAWYER_LETTER: "律师函",
  INSTALLMENT_AGREEMENT: "书面分期承诺", COMPLAINT_MIIT: "工信部拖欠投诉平台",
  COMPLAINT_12345: "12345/营商环境专线", SUPERVISOR_LETTER: "函告上级主管部门",
  DC_TOUSU: "国务院互联网+督查", PAYMENT_ORDER: "支付令申请", PRESERVATION: "诉前/诉讼保全",
  LAWSUIT: "民事诉讼", ARBITRATION: "仲裁", FACTORING: "保理/债权转让",
  RECONCILIATION: "对账确权", PARTIAL_PAYMENT: "部分回款", DEBTOR_REFUSAL_STATED: "业主明示拒付",
};
const actionCn = (t) => ACTION_TYPE_CN[t] || (t || "—");
/* ---------------- 催收队列（作战台首屏） ----------------
 * 数据源 /api/collection_queue：财务报告「项目收款分析（主表）.xlsx」的只读快照。
 * 15 列里有 6 列台账算不出来（项目类型/晨越合同金额/回款率（实际）/开票笔数/所属片区…），
 * 见 core/collection_queue.py。这里只渲染，不做任何逾期/时效判定、不写台账。
 *
 * 逐列筛选（2026-10-15 用户需求）：把源表 Excel 的「自动筛选（A4:R245）」搬到页面上 ——
 *   ① 每列表头都有 ▾，点开即该列的筛选面板；
 *   ② 取值列表列（项目类型 / 业主单位 / 竣工验收报告时间 / 开票笔数 / 项目现实进度 / 所属片区）
 *      给「复选列表 + 搜索 + 计数 + （空白）」，与 Excel 下拉里那份列表逐条一致；
 *   ③ 文本列（项目名称）给「包含 / 不包含 / 开头为 / 结尾为 / 等于 / （空白）」；
 *   ④ 金额列与回款率列给「大于 / 大于等于 / 小于 / 小于等于 / 等于 / 介于 / （空白）」；
 *   ⑤ 日期列（合同签订时间）给「介于 / 晚于 / 早于 / 等于 / （空白）」。
 *   多列之间 AND、同列多值之间 OR（与 Excel 完全一致）。
 *   纯前端过滤：不改快照 CSV、不重算金额、不写台账三表；「刷新 / 按源表重建」后条件仍在。 */
/* ==========================================================================
   列字典 COL · 全系统唯一的一份列定义
   --------------------------------------------------------------------------
   2026-11-24 用户要求（原话）：
     「全系统只在一个地方定义，别的地方都去读它。这样改一次到处生效，不靠人记着去改。
       你现在的三个页面的展示栏应该是数据源一样的表格、格式也是一样的，
       只不过是少了一些表头的，怎么现在又得一个一个改了」

   一个条目 = 一列的全部知识：
     label    源表原名（台账 / 主表池的表头就是它，与导入的 Excel 逐字一致）
     short    工作台上的短表头（不写＝沿用 label；只影响工作台那一列显示什么字）
     kind     筛选类型 text / num / rate / date / list —— 全系统只有这一处
     cqKind   催收队列的例外类型（不写＝沿用 kind）
     key      该列在合同对象上的字段名（标准列）；不写就必须给 get
     get(c)   取值（筛选用的裸值）；不写就按 key 取
     fmt(v)   只有值时的渲染；不写就按 kind 走统一格式（srcCellHtml）
     html(c)  有整份合同时的渲染（能上色、能挂徽标）；不写就回落到 fmt(get(c))

   谁读它（改这里，下面几处一起生效，不用逐个改）：
     ① 工作台「合同概况」F_WB —— 只声明「显示哪几个 id」（WB_VIEW），
        表头文字 / 筛选类型 / 单元格格式全来本字典
     ② 台账池表 F_LG、主表池 F_RM、自建池 —— 列集合来自本池源表表头（后端 /api/* 的 columns），
        类型走 lgKindOf、单元格走 colFmt
     ③ 催收队列 F_CQ —— 类型走 cqKind、金额/比率格式按 kind 判

   ⚠️ 禁止在别处再写「列名 → 类型」「列名 → 格式」的第二份表。
      2026-11-24 已把 LG_KIND、CQ_KIND、WB_KIND、_CQ_AMOUNT、_CQ_RATE 全部合并到这里。
      新增一列：在这里加一个条目 ＋ 在要显示的视图里加它的 id，别处一律不动。
   ========================================================================== */
const COL = {
  /* —— 系统列：台账没有对应源列，但工作台要显示 —— */
  seq: {
    label: "序号", kind: "list",
    // 显示源表「序号」（各库可从 1 起、允许重复，只用来在这张表里定位）；
    // 内部编号不占列，只在悬停提示里出现（点击仍用 contract_id 真键）。
    get: (c) => { const s = (c && c.seq != null) ? String(c.seq).trim() : ""; return s || "—"; },
  },
  cid: {
    label: "合同编号", kind: "list",
    get: (c) => contractLabel((c || {}).contract_id),
  },
  /* —— 源表列：label 一律源表原文（与导入的 Excel 逐字一致，2026-10-22 用户口径）—— */
  name:      {label: "项目名称", kind: "text", key: "name"},
  ptype:     {label: "项目类型", kind: "list", key: "proj_type"},
  owner:     {label: "业主单位（甲方单位）", short: "业主", kind: "list", key: "counterparty"},
  sign:      {label: "合同签订时间", kind: "date", key: "sign_date"},
  // 这列混着「未注明 / 暂未交至公司」这类文字 → 催收队列用取值列表，日期区间盖不住
  accept:    {label: "竣工验收报告时间", kind: "date", cqKind: "list", key: "acceptance_date"},
  amt_all:   {label: "全部合同金额", kind: "num", key: "amount_all"},
  amt_cy:    {label: "晨越合同金额", kind: "num", key: "amount_cy"},
  // 「实际合同额」是金额基数（不是「合同额（元）」、更不是「总投资（万元）」）；
  // 源表这一格写成文字（「中标下浮率：25 %」）时原样显示，见 fmtAmtCell
  amt_orig:  {label: "实际合同额（依据实际投资额）", kind: "num", key: "amount",
              html: (c) => fmtAmtCell(c)},
  paid:      {label: "已回款金额", kind: "num", key: "paid_amount"},
  inv_unpaid: {label: "已开票未回款", kind: "num", key: "invoice_unpaid"},
  unpaid_c:  {label: "未收款金额（依据合同额）", kind: "num", key: "unpaid_by_contract"},
  unpaid_i:  {label: "未收款金额（依据实际投资额）", kind: "num", key: "unpaid_by_invest"},
  rate:      {label: "回款率", kind: "rate", key: "collect_rate"},
  rate_a:    {label: "回款率（实际）", kind: "rate", key: "collect_rate_actual"},
  inv_n:     {label: "开票笔数", kind: "list", key: "invoice_count"},
  progress:  {label: "项目现实进度", kind: "list", key: "progress",
              html: (c) => progTag(c)},
  /* 2026-12-08 用户口径：「区」和「所属片区」是一回事，只留「区」。
   * 工作台用 dist（读 district），zone 那条保留给台账列匹配用（已在 LG_HIDDEN_SRC 隐藏）。 */
  dist:      {label: "区", short: "区", kind: "list", key: "district"},
  zone:      {label: "所属片区", short: "片区", kind: "list", key: "zone"},
  /* —— 系统算出来的列 —— */
  ovd: {
    // 五态状态机（逾期 / 逾期预警 / 质保金延期 / 待审核 / 正常履约），台账写「逾期状态」、
    // 工作台写「逾期」，同一个东西两个表头长度而已（short 解决，不再各写一份判定）。
    label: "逾期状态", short: "逾期", kind: "list",
    // 2026-11-28 用户口径：「这个面板的筛选条件也多，就逾期、正常履约什么的」——
    // 原来 get 返回的是「逾期 1064天」，于是**每个天数单独成为一个筛选项**（实测 33 个），
    // 筛起来毫无意义。get 是「筛选用文本」，改成只回状态原文；天数照旧在 html 里显示。
    get: (c) => String((c || {}).overdue_status || "").trim() || "—",
    html: (c) => ovdCell((c || {}).overdue_status, (c || {}).overdue_days_new, (c || {}).overdue_reason, (c || {}).overdue_days_basis)[1],
  },
  unpaid: {
    label: "未付（元）", kind: "num",
    get: (c) => cqStr((c || {}).unpaid),
    html: (c) => fmtUnpaid((c || {}).unpaid) + unpaidBadge((c || {}).unpaid),
  },
  statute: {
    label: "时效剩余", kind: "num",
    get: (c) => cqStr((c || {}).statute_remaining),
    html: (c) => esc(statuteText((c || {}).statute_remaining)),
  },
  // 「节点」单元格由 lgNodeCell 生成（要带池标记，字典里拿不到池），这里只登记列名与类型
  // 2026-11-30 用户口径：表头「节点」改叫「开票节点」。**label 必须与 NODE_COL 逐字相同**
  // （colKindOf 按表头名反查类型，两处不一致 → 这一列丢掉筛选类型、退化成 text）。
  node: {label: "开票节点", kind: "list"},
};
/* 列名 → 条目：源表原名和短名都能查（工作台按短名显示表头，筛选面板按表头反查类型） */
const COL_BY_LABEL = {};
Object.keys(COL).forEach(function (id) {
  const e = COL[id];
  if (e.label) COL_BY_LABEL[e.label] = e;
  if (e.short) COL_BY_LABEL[e.short] = e;
});
/* kind → 统一的取值渲染（只有值、没有整份合同时的兜底；台账主路径走这条） */
const COL_KIND_FMT = {
  num:  function (v) { return srcCellHtml("num", v); },
  rate: function (v) { return srcCellHtml("rate", v); },
  date: function (v) { return srcCellHtml("date", v); },
  text: function (v) { return srcCellHtml("text", v); },
  list: function (v) { return srcCellHtml("text", v); },
};
/* 取值：没有 get 就按 key 取（合同对象字段名） */
function colGet(e, c) { return e.get ? e.get(c) : cqStr((c || {})[e.key]); }
/* 只有值时的渲染（台账主路径：源表 0 / 空 → "/"，与导入的 Excel 一致） */
function colFmt(e, v) { return (e.fmt || COL_KIND_FMT[e.kind] || COL_KIND_FMT.text)(v); }
/* 有整份合同时的渲染（工作台 / 台账退回路径：能上色、能挂徽标） */
function colCellHtml(e, c) { return e.html ? e.html(c) : colFmt(e, colGet(e, c)); }
/* 表头：mode="wb" 取工作台短名，其余取源表原名 */
function colHeader(id, mode) {
  const e = COL[id];
  if (!e) return id;
  return (mode === "wb" && e.short) ? e.short : e.label;
}
/* 列名 → 筛选类型（★全系统唯一）。未知列（动态 x1..xN）由调用方给兜底 */
function colKindOf(col, fallback) {
  const e = COL_BY_LABEL[col];
  return e ? e.kind : (fallback || "list");
}
/* 列名 → 催收队列的筛选类型（只有「竣工验收报告时间」这列与台账不同） */
function colKindCq(col) {
  const e = COL_BY_LABEL[col];
  return e ? (e.cqKind || e.kind) : "list";
}

/* ============ 催收队列筛选引擎（纯函数，不碰 DOM） ============
 * 列名 → 筛选器类型一律走列字典；源表换列名时兜底成「取值列表」，不猜。 */
const cqKind = (col) => colKindCq(col);
/* 队列单元格：金额 / 比率 / 进度一律按列字典的 kind 判，不再另存两份列名清单 */
function cqCell(col, v) {
  if (v === undefined || v === null || v === "") return "—";
  const k = colKindOf(col);
  if (k === "rate") {                    // 源表存小数（0.4537）→ 渲染成百分比
    const n = Number(v);
    // 与台账同一个格式化函数（cqShowNum），否则同一回款率队列显示「90.00%」、
    // 台账显示「90%」，看着像两个值。
    return isFinite(n) ? cqShowNum(n, true) : esc(String(v));
  }
  if (k === "num") {                     // 金额千分位（保持 2 位小数）
    const n = Number(v);
    return isFinite(n) ? n.toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}) : esc(String(v));
  }
  if (col === "项目现实进度") return progDot(v);
  return esc(String(v));
}
const cqStr = (v) => String(v == null ? "" : v).trim();

/* 取值排序：能当数字比就按数字（开票笔数 2 < 10），否则按中文拼音 */
/* 逾期状态在筛选面板里的排序：逾期 → 预警 → 延期 → 待审核 → 正常履约（越该管越靠前）。
 * 不加这个的话按拼音排会变成「待审核、逾期、逾期预警、质保金延期、正常履约」，很不直观。 */
const OVD_FILTER_ORDER = ["逾期", "逾期预警", "质保金延期", "待审核", "正常履约"];
function cqSortVals(a, b) {
  const ia = OVD_FILTER_ORDER.indexOf(String(a));
  const ib = OVD_FILTER_ORDER.indexOf(String(b));
  if (ia >= 0 && ib >= 0) return ia - ib;
  const na = Number(a), nb = Number(b);
  if (a !== "" && b !== "" && isFinite(na) && isFinite(nb)) return na - nb;
  return String(a).localeCompare(String(b), "zh-CN");
}
/* 一列的取值清单 {values:[{v,n}], blank, total} —— 就是 Excel 下拉里那份列表 */
function cqDistinct(rows, idx) {
  const m = new Map(); let blank = 0;
  (rows || []).forEach(r => {
    const v = cqStr(r[idx]);
    if (!v) blank++; else m.set(v, (m.get(v) || 0) + 1);
  });
  return {values: [...m.entries()].map(([v, n]) => ({v: v, n: n})).sort((x, y) => cqSortVals(x.v, y.v)),
          blank: blank, total: (rows || []).length};
}

/* 文本筛选（项目名称）：关键词空 = 不约束，等于 Excel 的「全部显示」 */
function cqTextOk(v, f) {
  const s = cqStr(v);
  if (f.op === "blank") return s === "";
  if (!f.kw) return true;
  const t = s.toLowerCase(), k = String(f.kw).toLowerCase();
  if (f.op === "notContains") return !t.includes(k);
  if (f.op === "startsWith") return t.startsWith(k);
  if (f.op === "endsWith") return t.endsWith(k);
  if (f.op === "eq") return t === k;
  return t.includes(k);                              // 默认「包含」
}
/* 数字比较（金额 / 开票笔数 / 回款率）：与 Excel 一致，数字筛选天然排除空值 */
function cqNumOk(v, f) {
  const s = cqStr(v);
  if (f.op === "blank") return s === "";
  // 2026-11-21：这一列允许填文字（「待定」「按实际结算」）→ 单独一档把它们筛出来。
  // 否则文字格既比不了大小、又不算空白，在筛选里等于人间蒸发。
  if (f.op === "rawval") return s !== "" && !isFinite(Number(s));
  if (!s) return false;
  const n = Number(s);
  if (!isFinite(n)) return false;
  if (f.op === "between") {
    if (f.a == null && f.b == null) return true;
    if (f.a != null && n < f.a) return false;
    if (f.b != null && n > f.b) return false;
    return true;
  }
  if (f.a == null) return true;
  if (f.op === "ge") return n >= f.a;
  if (f.op === "lt") return n < f.a;
  if (f.op === "le") return n <= f.a;
  if (f.op === "eq") return n === f.a;
  return n > f.a;                                    // 默认「大于」
}
/* 日期比较：源表日期就是 YYYY-MM-DD 字符串 → 直接字典序比较；「未注明」这类文本不参与日期筛选 */
function cqDateOk(v, f) {
  const s = cqStr(v);
  if (f.op === "blank") return s === "";
  // 2026-11-21：日期列也能填「待定」→ 单独一档筛出来。
  // ⚠️ 日期按最高可得精度存储（_date_norm 允许 YYYY / YYYY-MM / YYYY-MM-DD 三种），
  // 所以「文字格」只能是非日期文本；到月/到年仍是合法日期，不能当文字。
  if (f.op === "rawval") return s !== "" && !/^\d{4}(-\d{2}(-\d{2})?)?$/.test(s);
  if (!/^\d{4}-\d{2}-\d{2}/.test(s)) return false;
  const d = s.slice(0, 10);
  if (f.op === "between") {
    if (!f.a && !f.b) return true;
    if (f.a && d < f.a) return false;
    if (f.b && d > f.b) return false;
    return true;
  }
  if (!f.a) return true;
  if (f.op === "lt") return d < f.a;
  if (f.op === "eq") return d === f.a;
  return d > f.a;                                    // 默认「晚于」
}
/* 取值列表：同列多值 OR；空值单独一个「（空白）」开关 */
function cqListOk(v, f) {
  const s = cqStr(v);
  if (!s) return !!f.blank;
  return (f.values || []).includes(s);
}
/* 规则归一：等于「没筛」就返回 null（全选 / 空关键词 / 没填数），与 Excel「全部显示」一致 */
function cqNormalize(kind, raw, st) {
  if (!raw) return null;
  if (kind === "list") {
    const picked = Array.isArray(raw.values) ? raw.values.slice() : [];
    const allPicked = st ? picked.length >= st.values.length : false;
    const blankOk = st && st.blank > 0 ? !!raw.blank : true;   // 本来就没有空值行 → 空白勾不勾都不影响
    return (allPicked && blankOk) ? null : {type: "list", values: picked, blank: !!raw.blank};
  }
  if (kind === "text") {
    if (raw.op === "blank") return {type: "text", op: "blank"};
    const kw = cqStr(raw.kw);
    return kw ? {type: "text", op: raw.op || "contains", kw: kw} : null;
  }
  const isDate = kind === "date";
  if (raw.op === "blank") return {type: kind, op: "blank"};
  if (raw.op === "rawval") return {type: kind, op: "rawval"};   // 文字格，不涉及 a/b
  const val = (x) => {
    const s = cqStr(x);
    if (isDate) return s || null;
    if (!s || !isFinite(Number(s))) return null;
    return Number(s);
  };
  const a = val(raw.a), b = val(raw.b);
  if (raw.op === "between") return (a == null && b == null) ? null : {type: kind, op: "between", a: a, b: b};
  return a == null ? null : {type: kind, op: raw.op || "gt", a: a, b: null};
}
/* 一行是否命中全部列条件（列间 AND） */
function cqRowOk(row, rules, idxOf) {
  for (const col in rules) {
    const f = rules[col];
    if (!f) continue;
    const i = idxOf[col];
    if (i === undefined) continue;      // 源表换表头后残留的未知列：不参与，避免整表被空值条件清空
    const v = row[i];
    const ok = f.type === "list" ? cqListOk(v, f)
      : f.type === "text" ? cqTextOk(v, f)
      : f.type === "date" ? cqDateOk(v, f)
      : cqNumOk(v, f);
    if (!ok) return false;
  }
  return true;
}
/* 条件的中文说明（chip 文案与表头 tooltip 共用） */
const CQ_OP_CN = {contains: "包含", notContains: "不包含", startsWith: "开头为", endsWith: "结尾为",
                  eq: "等于", gt: "大于", ge: "大于等于", lt: "小于", le: "小于等于", between: "介于"};
const cqShowNum = (n, isRate) => isRate
  ? `${(Number(n) * 100).toFixed(2).replace(/\.?0+$/, "")}%`
  : Number(n).toLocaleString("zh-CN", {maximumFractionDigits: 2});
function cqRuleText(col, f) {
  if (!f) return "";
  if (f.type === "list") {
    const vals = (f.values || []).slice();
    if (f.blank) vals.push("（空白）");
    if (!vals.length) return "（未选任何值）";
    const head = vals.slice(0, 3).join(" / ");
    return vals.length > 3 ? `${head} 等 ${vals.length} 项` : head;
  }
  if (f.op === "blank") return "（空白）";
  if (f.op === "rawval") return "（文字格）";
  if (f.type === "text") return `${CQ_OP_CN[f.op] || "包含"}「${f.kw}」`;
  const show = (x) => f.type === "date" ? String(x || "—") : cqShowNum(x, f.type === "rate");
  if (f.op === "between") return `介于 ${show(f.a)} ~ ${show(f.b)}`;
  return `${CQ_OP_CN[f.op] || "大于"} ${show(f.a)}`;
}

/* ============ 逐列筛选引擎（催收队列 / 合同主档 / 动作日志 三张表共用一套） ============
 * 与源表 Excel「自动筛选」同口径，纯前端：不改数据、不写台账。
 *   ① 每列表头都有 ▾，点开即该列的筛选面板；
 *   ② 取值列表列：复选列表 + 搜索 + 计数 +（空白），与 Excel 下拉那份列表一致；
 *   ③ 文本列：包含 / 不包含 / 开头为 / 结尾为 / 等于 /（空白）；
 *   ④ 数字列：大于 / 大于等于 / 小于 / 小于等于 / 等于 / 介于 /（空白）；
 *   ⑤ 日期列：介于 / 晚于 / 早于 / 等于 /（空白）。
 * 列间 AND、同列多值 OR；条件 chip 可逐条取消；「清除全部筛选」一键清空。
 * 三张表各一份状态（TF 注册表）互不影响；筛选条件跨「刷新 / 重建」保留，列名没了才丢弃。
 *
 * ⚠️ 纯函数（cqDistinct / cqTextOk / cqNumOk / cqDateOk / cqListOk / cqNormalize / cqRowOk /
 *    cqRuleText）与筛选面板（HTML/读数/绑定）三张表完全共用；各表只提供：
 *     cols      列名
 *     rows      二维「筛选用文本」（数字列必须是裸数字，不能带千分位，否则比不了大小）
 *     html      二维「单元格 HTML」（缺省则按 cqCell() 从 rows 渲染，催收队列就是这种）
 *     kindOf    列名 → 筛选类型（list / text / num / rate / date）
 */
const TF = {};
function tfRegister(name, cfg) {
  const F = {name: name, table: cfg.table, chips: cfg.chips, clear: cfg.clear, tip: cfg.tip,
             noun: cfg.noun || "行", kindOf: cfg.kindOf || (() => "list"),
             // 2026-11-24：这张表属于哪个池。**每张表自己记**，别再靠全局 LG_CUR_POOL ——
             // 台账渲染完紧接着渲染晨越池会把全局值改成 "main"，之后台账翻页/补页
             // 再取列就整体串到另一个池（实测 42 列变 10 列、节点按钮指向错池）。
             pool: cfg.pool || "",
             tipText: cfg.tipText || null, nounUnit: cfg.nounUnit || "行",
             lockW: cfg.lockW === true,      // 列宽锁定（2026-11-23），见 tfLockWidths
             // 窗口化门槛（2026-11-27）：默认 120 行起只画可视区、列宽随可见行重算（会左右漂）。
             // 列少又想保持 auto 布局紧凑观感的表，把它抬到几千，行数以内全量渲染 → 列宽由全量决定。
             winMin: cfg.winMin || 0,
             // 0 行时的提示文案（2026-10-22：空表不画表头，只显示这句）
             // 2026-11-27：允许传**函数**，渲染空表时才求值 —— 池改名后文案自动跟上，
             // 而写死字符串会在模块加载那一刻就冻住旧池名。
             emptyText: cfg.emptyText || null,
             // 2026-11-30：**客户端分页**（只有台账两张表声明）。0 = 不分页，维持原来的窗口化+无限滚动。
             // 筛选仍作用于**全部已加载行**，只是把结果按页切片渲染（见 tfBody）。
             pageSize: cfg.pageSize || 0,
             pager: cfg.pager || "",      // 分页条容器选择器（#lg-pager / #rm-pager）
             page: 1,
             // 2026-11-30：个别列的自然宽度太宽（如「所属片区」150px 只装两三个字）→ 这里给上限，
             // 在 tfLockWidths 写 colgroup 时夹一下。{ 列名: 像素 }
             colMax: cfg.colMax || null,
             // 2026-12-01：个别表的自然宽度太**窄**（如「区」两三个字被压成「龙…」）→ 给下限。
             // 与 colMax 同一处生效（tfLockWidths），用户手动拖过的宽度优先于这两者。
             colMin: cfg.colMin || null,
             // 2026-12-01：表头可拖动调列宽（2026-12-01 用户口径：「让用户自己调整」）。
             // 只有显式声明的表开（台账两张），拖动结果按表名+列名存 localStorage，双击把手恢复自动宽度。
             resizable: cfg.resizable === true,
             // 2026-11-24：虚拟总行数（服务端 total）。0 = 未知，按已加载行数算。
             // 作用：分页表一打开就把滚动条撑到**全量长度**，不再"加载一页长一截"。
             vTotal: 0,
             rowNeed: null,        // 视口滚到未加载区时的回调（由分页方注入，如 lgLoadMore）
             _allLoaded: true,     // 是否已无更多页可拉（分页方每次渲染前同步）
             cols: [], rows: [], html: null, idxOf: {}, stats: {}, filters: {}, openCol: null};
  TF[name] = F;
  const t = $(cfg.table);
  if (t) {
    t.dataset.tf = name;
    if (F.resizable) { t.classList.add("tf-resizable"); tfBindColResize(F, t); }
    const sc = t.closest(".scroll");
    if (sc) sc.addEventListener("scroll", placeTfPop, {passive: true});
    t.addEventListener("click", (e) => {
      // 2026-12-01：拖完列宽松手会补一个 click，落在把手/表头上会误开筛选面板 —— 忽略。
      // 必须先消费 _dragDone：拖完那一下 click 的 target 可能正是把手，先判把手就清不掉了。
      if (F._dragDone) { F._dragDone = false; return; }
      if (e.target.closest && e.target.closest(".tf-grip")) return;
      const th = e.target.closest("[data-cq-th]");
      if (th && th.dataset.cqTh !== undefined) {
        openTfPop(F, F.cols[Number(th.dataset.cqTh)]);
        return;
      }
      const btn = e.target.closest("[data-cq-head]");
      if (btn) openTfPop(F, F.cols[Number(btn.dataset.cqHead)]);
    });
  }
  // 2026-12-01：`chips` / `clear` / `tip` 都可能是空串（有的表没有这些控件）——
  // `$("")` 会直接抛 `The provided selector is empty`，所以一律先判空再查。
  const box = cfg.chips ? $(cfg.chips) : null;
  if (box) box.addEventListener("click", (e) => {
    const x = e.target.closest("[data-cq-drop]");
    if (!x) return;
    delete F.filters[x.dataset.cqDrop];
    if (OPEN_F === F && OPEN_COL === x.dataset.cqDrop) closeTfPop();
    tfBody(F);
  });
  const clr = cfg.clear ? $(cfg.clear) : null;
  // 2026-12-01 QA 修复：清除筛选后回第 1 页（原来停在原页码，501 条却显示第 2 页，
  // 用户看到的是第 11~20 条、以为数据丢了）
  if (clr) clr.addEventListener("click", () => { F.filters = {}; F.page = 1; closeTfPop(); tfBody(F); });
  return F;
}
/* 灌数据：列名 / 筛选文本矩阵 / 单元格 HTML（可选）。列名消失的条件自动丢弃。 */
function tfSetData(F, cols, rows, html) {
  F.cols = cols || [];
  F.rows = rows || [];
  F.html = html || null;
  // 2026-11-24：_idx 是 rows 的派生缓存，换数据必须清掉。
  // 否则切到空池后 ResizeObserver 还拿旧索引去 rowHtml → F.rows[i] 是 undefined，直接抛异常。
  F._idx = []; F._win = null;
  F.idxOf = {}; F.stats = {};
  F.cols.forEach((c, i) => { F.idxOf[c] = i; F.stats[c] = cqDistinct(F.rows, i); });
  Object.keys(F.filters).forEach(c => { if (!(c in F.idxOf)) delete F.filters[c]; });
  if (OPEN_F === F) {
    // 2026-11-23 修「第一次点列筛选，面板 1 秒后自己关掉」：
    // 打开面板时 tfPopHtml 会调 lgEnsureAll() 把剩余页补齐，补一页就调一次本函数；
    // 原来一律 closeTfPop()，等于自己把刚打开的面板关掉（用户要点第二次）。
    // 区分两种刷新：F._ensuring = 本次是补全触发的 → 面板留着，只重绘内容；否则照旧关。
    if (F._ensuring && OPEN_COL) {
      const col = OPEN_COL, pop = cqPopEl();
      if (pop) { pop.innerHTML = tfPopHtml(F, col); bindTfPop(F, col); placeTfPop(); }
    } else closeTfPop();
  }
}
function tfFilteredIdx(F) {
  if (!Object.keys(F.filters).length) return F.rows.map((_, i) => i);
  const out = [];
  F.rows.forEach((r, i) => { if (cqRowOk(r, F.filters, F.idxOf)) out.push(i); });
  return out;
}
function tfHeadHtml(F, col, i) {
  const on = !!F.filters[col];
  // 2026-10-27 用户口径：「每一个区块都能点击，点开二级菜单」→ 整个 th 都可点，
  // 不再只有右边那个小 ▾。th 带 data-cq-th（列序号），点击委托统一处理。
  // 2026-12-01：th 右边缘加拖动把手（只有 resizable 的表可见，见 styles.css .tf-grip）。
  // **最后一列不给把手** —— 它是右侧冻结的状态列（sticky right），把手在表格最右缘，
  // 拖它等于在视口边缘拉表格，很容易误触且看不出效果（用户 12-01 明确要求）。
  const grip = (F.resizable && i < F.cols.length - 1)
    ? `<span class="tf-grip" data-tf-grip="${i}" aria-hidden="true"></span>` : "";
  // 把手刻意不带 title/data-tip —— 它会盖在拖拽热区上，弹气泡既挡手又抢 pointer 事件。
  return `<th class="cq-th${on ? " on" : ""}" data-cq-th="${i}" title="点击筛选：${esc(col)}"><span class="cq-hwrap">`
    + `<span class="cq-hlabel">${esc(col)}</span>`
    + `<button type="button" class="cq-fbtn${on ? " on" : ""}" data-cq-head="${i}"`
    + ` aria-label="筛选：${esc(col)}" aria-expanded="false">▾</button></span>`
    + grip
    + `</th>`;
}
function tfSyncHeadBtn(F, btn) {
  const col = F.cols[Number(btn.dataset.cqHead)];
  const f = F.filters[col], on = !!f;
  btn.classList.toggle("on", on);
  const th = btn.closest("th");
  if (th) th.classList.toggle("on", on);
  btn.setAttribute("aria-expanded", String(OPEN_F === F && OPEN_COL === col));
  btn.title = `${col}：点击筛选` + (on ? ` —— 当前：${cqRuleText(col, f)}` : "");
}
function tfHeadState(F) { $$(`${F.table} [data-cq-head]`).forEach(b => tfSyncHeadBtn(F, b)); }
/* 空表文案（2026-12-01）：表配置的 emptyText（可以是函数）+ 临时覆盖。
 * 覆盖用于「列设置里一列都没勾」—— 那时池里其实有数据，不能写「暂无数据」，
 * 否则用户会以为数据丢了（见 LG_NO_COLS_TIP / loadLedger）。 */
function tfEmptyText(F) {
  if (F._emptyTextOverride) return F._emptyTextOverride;
  return typeof F.emptyText === "function" ? F.emptyText() : (F.emptyText || "暂无数据");
}

function tfRender(F, keepTop) {
  const el = $(F.table);
  if (!el) return;
  if (typeof closeLgNotePop === "function") closeLgNotePop();   // 表重建了，旧浮层先收掉
  // 2026-10-22 用户口径：「润达池目前没有数据怎么还有列头？」——**没有任何行时不画表头**，
  // 只留一行空态提示。列定义（列字典 COL / 后端 columns）是固定的，跟"有没有数据"无关，
  // 所以原来 0 行也会整排画出 18 个列头，看起来像"空池还摆着一堆列"。
  if (!F.cols.length || !F.rows.length) {
    // 2026-11-06：空态行补 colspan —— 原来只有一个窄格，测试方截图里像"1 行 0 列的空壳"。
    // 2026-12-01 用户口径：这一行**只是背景提示文字，不要长得像按钮** ——
    // tr/td 都带了 tf-empty-row / tf-empty 类，styles.css 里把 hover 高亮与手型都掐掉
    // （否则鼠标一过整条变灰蓝、又像可点，用户实测截图就是这么报的）。
    el.innerHTML = '<tbody><tr class="tf-empty-row">'
      + '<td class="muted tf-empty" colspan="99" style="padding:14px 12px">'
      + tfEmptyText(F)
      + '</td></tr></tbody>';
    tfChips(F, 0, 0);
    // 2026-12-01：分页条别留着上一批的「第 1/13 页」。
    // ⚠️ 这里必须先判空串再查：`$("")` 会直接抛
    //    `Failed to execute 'querySelector' on 'Document': The provided selector is empty`。
    //    像动作流水表这类没有分页条的表 F.pager 就是 ""（实测一点开台账就弹红字就是这个）。
    if (F.pager) {
      const pgEl = $(F.pager);
      if (pgEl) pgEl.innerHTML = "";
    }
    // 2026-12-01 用户口径：工具栏那格里**不再重复念一遍**同样的提示
    // （表格体内已经写着「请点上方列设置勾选…」，同一句话出现两次像故障）。
    // 保留「共 0 份合同」这种中性计数，空列时干脆留空。
    if (F._emptyTextOverride && F.tip) {
      const tipEl = $(F.tip);
      if (tipEl) { tipEl.textContent = ""; tipEl.classList.remove("tip-on"); }
    }
    return;
  }
  const box0 = el.parentElement;
  // 2026-11-24：innerHTML 重建会让内容高度瞬间塌回表头高度，浏览器顺手把 scrollTop 归零
  // —— 光"不主动归零"没用，必须自己存一份、重建完再放回去，然后按新位置重画窗口。
  const _top = (keepTop && box0) ? box0.scrollTop : 0;
  // 2026-11-30：横向同理。重建瞬间表宽会塌成几十像素，浏览器把 scrollLeft 夹回 0 ——
  // 台账 42 栏、整表近 6000px，用户滚到最右边点「开票节点」保存/删除一个节点，回来就被甩到最左边，
  // 想再点一次又得重新拖到底。存一份，等列宽锁定把表宽撑回来之后再放回去。
  const _left = (keepTop && box0) ? box0.scrollLeft : 0;
  el.innerHTML = '<thead><tr>' + F.cols.map((c, i) => tfHeadHtml(F, c, i)).join("")
    + `</tr></thead><tbody id="${F.name}-tf-body"></tbody>`;
  if (box0) {
    box0.onscroll = function () {
      // 2026-11-24：判据改成"虚拟总行数"，否则分页表在只加载了 1 页（<120 行）时
      // 这里直接 return，滚到底不会重画，看起来像"滑不动/空白"。
      const _n = Math.max((F._idx || []).length, F.vTotal || 0);
      if (!F._idx || _n <= (F.winMin || TF_WIN_MIN)) return;
      if (box0.scrollTop === F._lastTop) return;     // 横向滚动不重画
      F._lastTop = box0.scrollTop;
      tfRenderRows(F);
    };
  }
  tfBody(F, keepTop);
  if (keepTop && box0) {
    box0.scrollTop = _top;          // 放回原来的滚动位置（内容高度已恢复成全量）
    tfRenderRows(F);                // 再按这个位置重画窗口，否则画面还停在第 0 行
    F._lastTop = box0.scrollTop;
  }
  // 2026-11-24：可视高度变了（切视图/拉窗口/表格刚从隐藏变可见）要重算窗口，
  // 否则"渲染时高 41px、显示时高 410px"就只画了 9 行，底下空一条。
  if (box0 && typeof ResizeObserver !== "undefined") {
    if (!F._ro) F._ro = new ResizeObserver(function () { if (F._idx && F._idx.length) tfRenderRows(F); });
    F._ro.disconnect();
    F._ro.observe(box0);
  }
  // 2026-11-23：列宽锁定必须在行渲染完之后做（要量得到真实宽度），见 tfLockWidths。
  if (F.lockW) tfLockWidths(F);
  // 2026-11-30：横向位置放到**最后**恢复 —— tfLockWidths 写 colgroup 才把表宽撑回来，
  // 早恢复会被"表还很窄"再夹一次 0，看起来就是"保存节点后进度条跳回最左边"。
  if (keepTop && box0) box0.scrollLeft = _left;
  rowHlRestore(el);            // 重绘后把用户选中的那一行补回高亮（2026-12-02）
}
/* 表格窗口化（2026-11-19）
 * 只画可视区那几十行，其余用两条占位行撑住滚动条高度。
 * 前提：所有行等高（实测 41px，源表列都单行显示）。若以后有换行，这里要改成动态测量。 */
const TF_ROW_H = 41;
const TF_OVER = 8;          // 上下各多画几行，滚动时不至于露白
const TF_WIN_MIN = 120;     // 行数超过 120 才启用（小表保持原样，减少风险）

function tfScrollBox(F) { const el = $(F.table); return el ? el.parentElement : null; }
/* 页面级的滚动容器（2026-12-01）：整站是「侧栏 + .content 自己滚」，**window 不滚**。
 * 所以「翻页后整页跳回顶部」要恢复的是 .content.scrollTop，恢复 window.scrollY 没用（实测仍是 0）。 */
function pageScrollBox() {
  return document.querySelector(".content") || document.scrollingElement || null;
}

/* ============ 列表「点一行」保持高亮（2026-12-02 用户口径） ============
 * 「点一行，这行一直高亮，直到点别的行 / 翻页 / 点编号跳去台账」。
 * 覆盖：智能工作台两表、台账两池、催收队列、文书工作台的草稿列表。
 * 翻页和窗口化重绘都会把 <tr> 重建，所以要按「行文本前 80 字」当 key 恢复 ——
 * 换页后原行不在这一页，自然就找不到，高亮随之消失（正是用户要的行为）。
 * ⚠️ 用 key 而不是行号：台账每页 20 行、窗口化只画可视区，行号会飘。 */
const ROW_HL_TABLES = ["wb-contracts", "dash-alerts", "lg-contracts", "rm-contracts", "cq-table", "dr-list"];
function rowHlKey(tr) { return (tr.textContent || "").replace(/\s+/g, " ").trim().slice(0, 80); }
function rowHlMark(tbl, tr) {
  if (!tbl) return;
  tbl.querySelectorAll("tbody tr.row-active").forEach(function (x) { x.classList.remove("row-active"); });
  if (!tr) { tbl.removeAttribute("data-row-active"); return; }
  tr.classList.add("row-active");
  tbl.setAttribute("data-row-active", rowHlKey(tr));
}
function rowHlRestore(tbl) {
  if (!tbl) return;
  const k = tbl.getAttribute("data-row-active");
  if (!k) return;
  const hit = Array.prototype.slice.call(tbl.querySelectorAll("tbody tr"))
    .find(function (x) { return rowHlKey(x) === k; });
  if (hit) hit.classList.add("row-active");
  else tbl.removeAttribute("data-row-active");
}
function rowHlClearAll() {
  ROW_HL_TABLES.forEach(function (id) {
    const t = document.getElementById(id);
    if (!t) return;
    t.querySelectorAll("tbody tr.row-active").forEach(function (x) { x.classList.remove("row-active"); });
    t.removeAttribute("data-row-active");
  });
}
document.addEventListener("click", function (e) {
  const tbl = e.target.closest ? e.target.closest("table") : null;
  if (!tbl || ROW_HL_TABLES.indexOf(tbl.id) < 0) return;
  const tr = e.target.closest("tbody tr");
  if (!tr || tr.classList.contains("tf-empty-row") || tr.classList.contains("tf-spacer")) return;
  rowHlMark(tbl, tr);
});
/* 2026-11-24 修「翻页后空白 + 滚动条按页变长」两个症状，根因都在这里：
 *   ① 空白：tfBody 会把 scrollTop 归零，分页追加时再把 scrollTop 恢复成原值，
 *      但窗口还停在"第 0 行起"，视口正好落在尾部占位行上 → 满屏空白，直到下一次滚动才重画。
 *   ② 滚动条：占位行只按**已加载**行数算高度，所以每加载一页滚动条就长一截。
 * 现在：高度按 `F.vTotal`（服务端 total）算，行只画到已加载的位置；
 *      视口滚进没加载的区间就回调 `F.rowNeed` 让分页方补页，补完原地重画（keepTop）。 */
/* 一行的 HTML（2026-11-27 从 tfRenderRows 的闭包里提出来）：
 * 窗口化画可视区要用它，tfLockWidths 量列宽时「临时全量铺一次」也要用它 —— 同一份，别再抄一份。 */
function tfRowHtml(F, i) {
  const cells = (F.html && F.html[i]) ? F.html[i]
    : (F.rows[i] || []).map((v, j) => cqCell(F.cols[j], v));
  return "<tr>" + cells.map(h => "<td>" + h + "</td>").join("") + "</tr>";
}

function tfRenderRows(F) {
  const el = $(F.table);
  const body = el && el.querySelector("tbody");
  if (!body) return;
  // 空表由 tfRender 画「暂无数据」那一行，窗口化不能再去动它（否则 innerHTML 被清空）。
  if (!F.rows || !F.rows.length) return;
  const idx = F._idx || [];
  const ncell = F.cols.length;
  const loaded = idx.length;
  const filtering = Object.keys(F.filters || {}).length > 0;
  // 有筛选条件时不能拿 total 撑高（筛出来的是子集），只能按已加载行数算
  // 2026-11-30：分页模式下一页就是全部（=loaded），不能再用服务端 total 撑高/开窗口化，
  // 否则会以为"还有 250 行没画"，渲染出占位行、条数对不上。
  const vN = (F.pageSize > 0) ? loaded
    : ((!filtering && F.vTotal && F.vTotal > loaded) ? F.vTotal : loaded);
  const useWin = (F.pageSize > 0) ? false : (vN > (F.winMin || TF_WIN_MIN));
  let s = 0, e = loaded;
  if (useWin) {
    const box = tfScrollBox(F);
    const top = box ? box.scrollTop : 0;
    // 视图还没切过来时 clientHeight=0，按 0 算只会画 8 行，切过去后就露一条空白带；
    // 这里给个下限，多画的行走廊在视口外，不影响布局（总高仍由尾部占位行撑满）。
    const h = (box && box.clientHeight > 0) ? box.clientHeight : 700;
    s = Math.max(0, Math.floor(top / TF_ROW_H) - TF_OVER);
    // ⚠️ 这里**不要**夹到 loaded：夹了以后"想画到的位置"永远等于已加载行数，
    //    下面 e > loaded 的补页判据就永远不成立（23 号那次实测：滚到第 2 页区间不补页）。
    e = Math.ceil((top + h) / TF_ROW_H) + TF_OVER;
  }
  const eDraw = Math.max(s, Math.min(e, loaded));
  let out = "";
  if (useWin && s > 0) {
    out += '<tr class="tf-spacer" aria-hidden="true"><td colspan="' + ncell
      + '" style="height:' + (s * TF_ROW_H) + 'px;padding:0;border:0"></td></tr>';
  }
  for (let k = s; k < eDraw; k++) out += tfRowHtml(F, idx[k]);
  if (useWin && eDraw < vN) {
    out += '<tr class="tf-spacer" aria-hidden="true"><td colspan="' + ncell
      + '" style="height:' + ((vN - eDraw) * TF_ROW_H) + 'px;padding:0;border:0"></td></tr>';
  }
  body.innerHTML = out;
  rowHlRestore(el);            // 窗口化重绘同样会清掉高亮，按 key 补回来（2026-12-02）
  F._win = { s: s, e: eDraw };
  // 视口已越过已加载区 → 请分页方补页（lgLoadMore 自带 loading/allLoaded 去重）。
  if (e > loaded && !F._allLoaded && typeof F.rowNeed === "function") {
    try { F.rowNeed(Math.min(e, vN)); } catch (err) {}
  }
}

function tfBody(F, keepTop) {
  const el = $(F.table);
  if (!el) return;
  const body = el.querySelector("tbody");
  if (!body) return;
  const idx = tfFilteredIdx(F);
  // 「本来就没有数据」和「被条件筛没了」必须说清楚（动作日志一开始就是 0 行）
  // ⚠️ 2026-10-15 真实浏览器复核修复（用户截图后发现）：F.html 里存的是**单元格内容**，
  //    不是带 <td> 的整格 —— 原来 html 分支直接 join 拼进 <tr>，浏览器把这一串
  //    <span>文本</span> 全当**行内内容**塞在 <tr> 外面：合同主档 237 行 → 237 个
  //    空 <tr> + 一大坨没有格子的文字（td 数 = 0）。现在与 rows 分支一样逐格补 <td>。
  // 2026-11-30：分页（只有声明了 pageSize 的表启用）。**筛选照旧在全量上做**，
  // 这里只把筛选后的结果按页切片 —— 这样列筛选/搜索仍然覆盖全部数据，而不是只筛当前页。
  const _totalIdx = idx.length;
  if (F.pageSize > 0) {
    const pages = Math.max(1, Math.ceil(_totalIdx / F.pageSize));
    if (!(F.page >= 1)) F.page = 1;
    if (F.page > pages) F.page = pages;
    const s0 = (F.page - 1) * F.pageSize;
    F._idx = idx.slice(s0, s0 + F.pageSize);
  } else {
    F._idx = idx;
  }
  F._pageTotal = _totalIdx;
  if (!F.rows.length) {
    body.innerHTML = '<tr><td colspan="99" class="muted">暂无数据</td></tr>';
  } else if (!idx.length) {
    body.innerHTML = '<tr><td colspan="99" class="muted">没有符合条件的数据 —— 换一组筛选条件，或点「清除全部筛选」</td></tr>';
  } else {
    const box = tfScrollBox(F);
    // 2026-11-24：分页追加（keepTop）时**不许归零** —— 归零后窗口停在第 0 行、
    // 视口却还停在原位置，正好落在尾部占位行上，整屏空白（用户截图那个现象）。
    if (box && !keepTop) box.scrollTop = 0;      // 换筛选/搜索后回到顶部，避免停在半空
    tfRenderRows(F);
    if (box && keepTop) F._lastTop = box.scrollTop;
  }
  tfHeadState(F);
  const filtering = Object.keys(F.filters || {}).length > 0;
  const _total = (!filtering && F.vTotal && F.vTotal > F.rows.length) ? F.vTotal : F.rows.length;
  tfChips(F, idx.length, _total);
  if (F.pageSize > 0) tfRenderPager(F, _totalIdx);   // 2026-11-30 分页条
}
/* 分页条（2026-11-30 用户口径：台账加分页，不再靠无限滚动）
 * 只给声明了 `pageSize` 的表用（目前是台账两张表）。筛选后的**总条数**决定页数，
 * 所以「筛选后 3 条」也会只有 1 页。 */
function tfRenderPager(F, total) {
  const host = $(F.pager);
  if (!host || !F.pageSize) return;
  const pages = Math.max(1, Math.ceil(total / F.pageSize));
  F._pages = pages;
  if (F.page > pages) F.page = pages;
  const p = F.page;
  let btns = "";
  const btn = function (v, label, on, dis) {
    btns += '<button type="button" class="tf-pg-btn' + (on ? " on" : "") + '"'
      + ' data-tf-pg="' + v + '"' + (dis ? " disabled" : "") + ">" + label + "</button>";
  };
  btn("prev", "‹", false, p <= 1);
  // 页数 ≤9 全列出；超过就只列「首页、末页、当前页前后各 1 页」，中间用省略号
  let last = 0;
  for (let i = 1; i <= pages; i++) {
    if (pages > 9 && !(i === 1 || i === pages || Math.abs(i - p) <= 1)) continue;
    if (last && i - last > 1) btns += '<span class="tf-pg-gap">…</span>';
    btn(i, String(i), i === p, false);
    last = i;
  }
  btn("next", "›", false, p >= pages);
  host.innerHTML = '<span class="tf-pg-info">共 ' + total + " 条 · 第 " + p + "/" + pages + " 页"
    + "（每页 " + F.pageSize + "）</span>"
    + '<span class="tf-pg-btns">' + btns + "</span>";
}
/* 分页点击（委托）：容器带 data-tf-pager="表名"，按名字找回 F */
document.addEventListener("click", function (e) {
  const b = e.target.closest && e.target.closest("[data-tf-pg]");
  if (!b) return;
  const host = b.closest("[data-tf-pager]");
  if (!host) return;
  const F = TF[host.dataset.tfPager];
  if (!F || !F.pageSize) return;
  const v = b.dataset.tfPg;
  const pages = F._pages || 1;
  let p = F.page;
  if (v === "prev") p = Math.max(1, p - 1);
  else if (v === "next") p = Math.min(pages, p + 1);
  else p = Number(v) || 1;
  if (p === F.page) return;
  F.page = p;
  /* 2026-12-01 用户口径（附截图）：在页面底部点「第 2 页」，整页会跳到最顶上，
   * 还得再滚下来才能点下一页。根因：tfRender 里 `el.innerHTML = ...` 会让表格瞬间塌成
   * 一个表头高，文档变矮 → 浏览器把 scrollY 夹回一个很小的值，内容重建后也不会弹回来。
   * 所以这里先把页面滚动位置存下来，渲染完立刻放回去（再补一帧，防浏览器重排慢一拍）。 */
  const ps = pageScrollBox();
  const keepY = ps ? ps.scrollTop : 0;
  tfRender(F);                                  // 重画（表格内部回顶部）
  const inner = tfScrollBox(F);
  if (inner) inner.scrollTop = 0;
  if (ps && keepY) {
    ps.scrollTop = keepY;
    requestAnimationFrame(function () { ps.scrollTop = keepY; });
  }
});

/* ============ 列宽锁定（2026-11-23，修「每加载一页表头就漂移」） ============
 * 现象（用户截图 + 实测）：台账表每加载一页 / 每滚动一次，表头与各列左右位置就变一点。
 * 实测「逾期状态」列在加载第 2 页时 left 跳 +33px、宽 -33px；滚动后又 -15/+15。
 *
 * 根因：表格是 table-layout:auto，列宽由**当前渲染出来的行**决定；而窗口化只渲染可视区
 * 那几十行（其余用占位行撑高），加一页 / 滚一下，参与计算的行就换了 → 列宽重算。
 *
 * 做法：同一套列**只在第一次**量一次自然宽度，写进 <colgroup> 并切 table-layout:fixed，
 * 之后列宽不再随内容重算。列集合变了（列设置、换库）才重新量。
 * 只对显式声明 lockW 的表启用 —— 小表不开窗口化，本来就不会漂，没必要承担固定布局的风险。 */
function tfColsKey(F) { return (F.cols || []).join("\u0001"); }

/* ===== 列宽三层（2026-12-01 用户口径：省/市压窄、区拓宽、逾期列收窄，且用户能自己拖）
 * 优先级由低到高：① 量出来的自然宽 → ② colMax / colMin（表配置的默认值）→ ③ 用户拖过的宽度。
 * 用户宽度存 localStorage，按「表名 + 列名」存 —— 列设置改了列序/列集合也不会套错列。
 * 拖动实现见 tfBindColResize；宽度只有 tfApplyWidths 一个出口写 <colgroup>。
 */
const COLW_KEY = "htcc_colw_v1";
function tfWidthsAll() {
  try { return JSON.parse(localStorage.getItem(COLW_KEY) || "{}") || {}; } catch (e) { return {}; }
}
function tfWidthsOf(F) {
  const all = tfWidthsAll();
  return (all && all[F.name]) || {};
}
function tfWidthsSave(F) {
  const all = tfWidthsAll();
  const one = Object.assign({}, (all && all[F.name]) || {});
  // 只存**用户亲手拖过**的列 —— 其它列继续跟着默认值走（以后调 colMax 还能生效）
  Object.keys(F._wUser || {}).forEach(function (col) {
    const i = (F.cols || []).indexOf(col);
    if (i >= 0 && F._w[i] > 0) one[col] = Math.round(F._w[i]);
  });
  all[F.name] = one;
  try { localStorage.setItem(COLW_KEY, JSON.stringify(all)); } catch (e) {}
}
function tfWidthsForget(F, col) {
  const all = tfWidthsAll();
  if (all[F.name]) {
    delete all[F.name][col];
    try { localStorage.setItem(COLW_KEY, JSON.stringify(all)); } catch (e) {}
  }
  if (F._wUser) delete F._wUser[col];
}
/* 唯一写列宽的出口：F._w → <colgroup>，并同步冻结前两列的偏移变量。
 * ⚠️ 第 2 列 sticky 的 left 必须等于第 1 列实际宽度（styles.css 用 --tf-w1 承接）——
 *    以前那里是写死的 118px，第 1 列一拖动就会压住/留缝。 */
function tfApplyWidths(F) {
  const el = $(F.table);
  const n = (F.cols || []).length;
  if (!el || !n || !F._w || F._w.length !== n) return;
  let cg = el.querySelector("colgroup");
  if (!cg) {
    cg = document.createElement("colgroup");
    el.insertBefore(cg, el.firstChild);
  }
  const want = F._w.map(w => `<col style="width:${Math.round(w)}px">`).join("");
  if (cg.innerHTML !== want) cg.innerHTML = want;
  el.classList.add("tf-fixedw");
  if (n >= 2) {
    el.style.setProperty("--tf-w1", Math.round(F._w[0]) + "px");
    el.style.setProperty("--tf-w2", Math.round(F._w[1]) + "px");
  }
  /* 2026-12-01 QA 修复：用户拖过列宽后把表格**固定成列宽之和**。
   * 不改的话 `table{width:100%}` 会让浏览器按比例重分配：实测把「项目名称」拉宽 65px，
   * 其余 7 列合计被压掉 56px（每列 -4~-14），用户会觉得「我只拉一列，别的都变窄了」。
   * 没拖过的表保持 100%（照常铺满容器），只有亲手调过宽度的表才按像素走。 */
  const _nUser = Object.keys(F._wUser || {}).length;
  const _sum = F._w.reduce(function (a, b) { return a + Number(b || 0); }, 0);
  if (_nUser && _sum > 0) el.style.width = _sum + "px";
  else el.style.removeProperty("width");
}

/* 表头拖动调列宽（2026-12-01 用户口径：「让用户也能自己调整」）
 * 把手 = th 右侧一条透明竖条（tfHeadHtml 生成）。只按位移算，不依赖把手自身位置；
 * 不拖的时候不挂 document 监听，零常驻开销。双击把手 = 这一列恢复自动宽度。 */
const TF_MIN_COL_W = 48;
function tfBindColResize(F, t) {
  /* ⚠️ 不能用 dblclick 监听做「恢复默认」：pointerdown 里 preventDefault 会抑制后续
   *    mousedown/mouseup/click/dblclick 的合成（规范行为），真实鼠标双击也收不到。
   *    所以双击靠 pointerdown 的 e.detail（连续点击计数）判：detail ≥ 2 就是第二下。 */
  t.addEventListener("pointerdown", function (e) {
    const g = e.target.closest && e.target.closest(".tf-grip");
    if (!g) return;
    const i = Number(g.dataset.tfGrip);
    if (!(i >= 0) || !F._w || !(F._w[i] > 0)) return;
    const col = (F.cols || [])[i];
    if (!col) return;
    e.preventDefault();
    e.stopPropagation();
    /* 双击把手 = 恢复自动宽度。
     * 判据不用 e.detail：pointerdown 里 preventDefault 会阻止浏览器把连续点击累加进 detail
     * （实测 CDP 合成双击 e.detail 恒为 1，真实鼠标也一样），所以自己记上一次点击的时间与列。 */
    const now = Date.now();
    const isDbl = (e.detail >= 2)
      || !!(F._lastGrip && F._lastGrip.i === i && (now - F._lastGrip.t) < 450);
    if (isDbl) {
      F._lastGrip = null;
      tfWidthsForget(F, col);
      F._wKey = "";                      // 让下一轮重新量自然宽
      tfLockWidths(F);
      toast("已恢复「" + col + "」的自动宽度");
      return;
    }
    F._lastGrip = {i: i, t: now};
    const x0 = e.clientX, w0 = F._w[i];
    document.body.classList.add("tf-col-resizing");
    g.classList.add("on");
    /* 2026-12-01 QA 修复（拖一列、别列跟着挤）：
     * 表格平时是 `width:100%`，列宽和 < 容器时浏览器会把差额按比例摊给每一列（"虚宽"）。
     * 直接在此时固定宽度会看到别的列瞬间缩一下 —— 所以在按下的这一刻，先把这份虚宽
     * **固化进列宽本身**（按比例放大、总和正好等于当前视觉宽度），视觉零变化；
     * 之后拖动只改目标列、表格整体变宽（出现横向滚动），其它列一个像素都不动。 */
    const _el = $(F.table);
    if (_el) {
      const _rectW = Math.round(_el.getBoundingClientRect().width);
      const _sum = F._w.reduce(function (a, b) { return a + Number(b || 0); }, 0);
      if (_rectW > _sum + 1 && _sum > 0) {
        const _k = _rectW / _sum;
        F._w = F._w.map(function (v) { return Math.round(v * _k); });
        let _d = _rectW - F._w.reduce(function (a, b) { return a + b; }, 0);
        if (_d) F._w[F._w.length - 1] += _d;   // 舍入误差补给最后一列，保证总和逐像素相等
      }
    }
    if (!F._wUser) F._wUser = {};
    F._wUser[col] = true;
    tfApplyWidths(F);
    const move = function (ev) {
      const w = Math.max(TF_MIN_COL_W, Math.round(w0 + (ev.clientX - x0)));
      if (F._w[i] === w) return;
      F._w[i] = w;
      tfApplyWidths(F);
    };
    const up = function () {
      document.removeEventListener("pointermove", move);
      document.removeEventListener("pointerup", up);
      document.removeEventListener("pointercancel", up);
      document.body.classList.remove("tf-col-resizing");
      g.classList.remove("on");
      // 真的拖动过（宽度变了）就不算「第一击」—— 否则拖完马上再点一下会被当成双击
      if (F._w[i] !== w0) F._lastGrip = null;
      if (!F._wUser) F._wUser = {};
      F._wUser[col] = true;              // 记住「这一列是用户调过的」
      tfWidthsSave(F);
      F._dragDone = true;            // 松手后紧跟的那次 click 不要当表头点击
    };
    document.addEventListener("pointermove", move);
    document.addEventListener("pointerup", up);
    document.addEventListener("pointercancel", up);
  });
}

function tfLockWidths(F) {
  const el = $(F.table);
  const n = (F.cols || []).length;
  if (!el || !n) return;
  const key = tfColsKey(F);
  const cached = !!(F._w && F._wKey === key && F._w.length === n);
  if (!cached) {
    // ⚠️ 表不可见时（页面还停在别的视图）量出来全是 0 —— 不能当基准缓存，
    //    否则会把整表锁成一堆 40px（2026-11-23 主表池就这么中过招）。
    //    记 _wStale，等视图切到可见时 tfRelockStale() 再补量。
    if (!el.offsetWidth) { F._wStale = (F.rows || []).length > 0; return; }
    // 量之前必须先退回 auto：固定布局下 getBoundingClientRect 拿到的是被压过的宽度。
    // 同时把冻结列的宽度变量摘掉 —— 第 1/2 列的 min/max-width 读的就是它，
    // 不清的话「双击恢复」量回来的仍是上一次拖出来的宽度（实测：168 恢复不回 118）。
    el.classList.remove("tf-fixedw");
    el.style.removeProperty("--tf-w1");
    el.style.removeProperty("--tf-w2");
    el.style.removeProperty("width");   // 同一条：量之前必须退回自适应宽度
    const ths = Array.from(el.querySelectorAll("thead th"));
    if (ths.length !== n) { F._wStale = true; return; }   // 表头还没画好，下次再量
    const tr = el.querySelector("tbody tr:not(.tf-spacer)");
    const tds = tr ? Array.from(tr.children) : [];
    const w = ths.map((th, i) => {
      const a = th.getBoundingClientRect().width;
      const b = tds[i] ? tds[i].getBoundingClientRect().width : 0;
      return Math.round(Math.max(a, b));
    });
    if (w.every(x => x <= 41)) { F._wStale = true; return; }  // 仍然是量不到的假宽度
    const saved = tfWidthsOf(F);
    F._wUser = {};                      // 哪些列是用户拖过的（保存时只写这些列）
    F._w = w.map((x, i) => {
      const col = F.cols[i];
      // ① 用户拖过的宽度最优先（允许超出上下限 —— 那是他自己的选择）
      const sv = Number(saved[col]);
      if (sv && sv >= TF_MIN_COL_W) { F._wUser[col] = true; return Math.round(sv); }
      // ② 默认值：先夹上限（「所属片区」「省」「市」自然宽虚高），再抬下限（「区」被压太窄）
      let v = Math.max(TF_MIN_COL_W, x);
      const cap = (F.colMax && F.colMax[col]) || 0;
      if (cap && v > cap) v = cap;
      const floor = (F.colMin && F.colMin[col]) || 0;
      if (floor && v < floor) v = floor;
      return v;
    });
    F._wKey = key;
    F._wStale = false;
  }
  // tfRender 每次 el.innerHTML 重画表头，会把 colgroup 冲掉 —— 每次都要补回去。
  tfApplyWidths(F);
}

/* 视图切到可见后，把之前没量到真宽度（_wStale）的表补量一次。 */
function tfRelockStale() {
  Object.keys(TF).forEach(function (k) {
    const F = TF[k];
    if (!F || !F.lockW || !F._wStale || !F.rows || !F.rows.length) return;
    const el = $(F.table);
    if (!el || !el.offsetWidth) return;
    const box = tfScrollBox(F), top = box ? box.scrollTop : 0;
    tfRender(F);
    if (box) box.scrollTop = top;      // 补量不该把用户滚到的位置弹回顶部
  });
}

function tfChips(F, shown, total) {
  const active = Object.keys(F.filters);
  // 2026-12-01：tip/chips/clear 都可能是空串（如今日待办表只有分页、没有筛选壳），
  // 必须先判空 —— `$("")` 抛的错会被上层 catch 成「XX 加载失败」。
  const tip = F.tip ? $(F.tip) : null;
  if (tip) {
    tip.textContent = F.tipText ? F.tipText(F, shown, total)
      : (active.length ? `筛选后 ${shown} / ${total} ${F.nounUnit}`
                       : `共 ${total} ${F.nounUnit}`);
    // 2026-11-30 用户口径：筛选生效时「筛选后 x / y 份合同」要醒目 —— 加深成主色胶囊（样式见 styles.css .tip-on）
    tip.classList.toggle("tip-on", active.length > 0);
  }
  const box = F.chips ? $(F.chips) : null;
  if (box) {
    box.hidden = !active.length;
    box.innerHTML = active.map(c => {
      const txt = `${c}：${cqRuleText(c, F.filters[c])}`;
      return `<span class="cq-chip" title="${esc(txt)}">${esc(txt)}`
        + `<button type="button" class="cq-chip-x" data-cq-drop="${esc(c)}" aria-label="取消该条件">×</button></span>`;
    }).join("");
  }
  const clr = F.clear ? $(F.clear) : null;
  if (clr) clr.disabled = !active.length;
  const cnt = $("#cq-pop-count");
  if (cnt) cnt.textContent = `当前命中 ${shown} / ${total}`;
}

/* ---------------- 催收队列（财务报告快照） ---------------- */
const F_CQ = tfRegister("cq", {
  table: "#cq-table", chips: "#cq-chips", clear: "#cq-clear", tip: "#cq-tip",
  kindOf: cqKind, nounUnit: "个项目", lockW: true,
  // 2026-11-24：244 个项目也走窗口化，实测滚到中间时「逾期状态」（sticky 右侧）left -8、宽 +8、
  // 整表宽 1931→1939 —— 与台账同一个病，一并锁列宽。
  tipText: (F, shown, total) => {
    const main = F.pool === "main";
    // 晨越池：队列由该池合同数据实时投影，快照时间＝contracts.csv 的改动时间。
    const src = main ? `${poolName("main")}合同数据（实时投影）` : "财务报告快照";
    const t = (F.updatedAt || "").replace("T", " ");
    const body = Object.keys(F.filters).length
      ? `筛选后 ${shown} / ${total} 个项目 · ${src}${t ? " · " + t : ""}`
      : `共 ${total} 个项目 · ${src}${t ? " · " + t : ""}`;
    if (F.exists) return body;
    return main
      ? `${poolName("main")}暂无合同数据 —— 先到「一键导入本地数据」把表导入${poolName("main")}`
      : "尚无快照数据 —— 把「项目收款分析（主表）.xlsx」放回项目外层目录后点「按源表重建」";
  },
});
F_CQ.exists = false; F_CQ.updatedAt = "";
/* 催收队列选择池（2026-10-22 第52轮）：台账池＝源表快照；主表池＝合同数据实时投影。 */
function cqPoolNow() { return ($("#cq-pool") || {}).value === "main" ? "main" : "ledger"; }

async function loadCollectionQueue() {
  if (!$("#cq-table")) return;
  const pool = cqPoolNow();
  try {
    const d = await api("/api/collection_queue?pool=" + encodeURIComponent(pool));
    const cols = d.columns || [];
    const rows = (d.rows || []).map(r => cols.map((c, i) => cqStr(r[i])));
    // 未收款状态徽标（2026-10-26）：服务端在 `meta` 里与 rows 平行返回 {unpaid, overdue}，
    // 判据来自 `ledger.node_is_overdue`，前端不重算、也不猜。
    // ⚠️ tfRender 对 html 不做转义（见 F.html 渲染处），所以除徽标外每格都必须 esc()。
    let htmls = null;
    const meta = d.meta || [];
    if (rows.length) {
      let ui = -1;
      for (const n of UNPAID_COL_PREFER) {
        const k = cols.indexOf(n);
        if (k >= 0) { ui = k; break; }
      }
      htmls = rows.map((r, i) => r.map((v, j) => {
        const m = meta[i] || {};
        if (j === ui) {
          // 未收金额：数字取 meta.unpaid（与工作台/台账/催收函同一算法），
          // 徽标只回答「有没有欠款」；逾期状态写进 title —— 队列不加列，
          // 但鼠标停一下就能看到和台账「逾期状态」列一模一样的那句原因。
          return fmtY(m.unpaid) + unpaidBadge(m.unpaid);
        }
        // 逾期状态列：与代账「逾期状态」列同一个渲染函数（同一配色、同一句话）。
        if (cols[j] === "逾期状态") return ovdCell(v, m.days, m.reason)[1];
        // 其余列统一走 cqCell：金额千分位、回款率转百分比。
        // （原来这里是 esc(v)，所以源表 0.9 会原样显示成「0.900000」、金额没有千分位。）
        return cqCell(cols[j], v);
      }));
      if (ui >= 0) rows.forEach((r, i) => { r[ui] = cqStr((meta[i] || {}).unpaid); });
    }
    tfSetData(F_CQ, cols, rows, htmls);
    F_CQ.exists = !!d.exists;
    F_CQ.updatedAt = d.updated_at || "";
    F_CQ.pool = pool;
    tfRender(F_CQ);
  } catch (e) { toast("催收队列加载失败: " + e.message, "err"); }
}

/* ============ 筛选面板（三张表共用同一个浮层 #cq-pop） ============ */
const CQ_NUM_OPS = [["gt", "大于"], ["ge", "大于等于"], ["lt", "小于"], ["le", "小于等于"],
                    ["eq", "等于"], ["between", "介于"], ["blank", "（空白）"]];
const CQ_DATE_OPS = [["between", "介于"], ["gt", "晚于"], ["lt", "早于"], ["eq", "等于"], ["blank", "（空白）"]];
const CQ_TEXT_OPS = [["contains", "包含"], ["notContains", "不包含"], ["startsWith", "开头为"],
                     ["endsWith", "结尾为"], ["eq", "等于"], ["blank", "（空白）"]];
const CQ_LIST_HINT = "搜索取值（搜完点「全选」一次勾中这批）";

let OPEN_F = null, OPEN_COL = null;      // 当前打开面板的表实例与列（同时只可能开一个）
const cqPopEl = () => $("#cq-pop");
function closeTfPop() {
  const pop = cqPopEl();
  const f = OPEN_F;
  OPEN_F = null; OPEN_COL = null;
  if (pop) { pop.hidden = true; pop.innerHTML = ""; }
  if (f) tfHeadState(f);
}
function openTfPop(F, col) {
  const pop = cqPopEl();
  const i = F.idxOf[col];
  if (!pop || i === undefined) return;
  if (OPEN_F === F && OPEN_COL === col) { closeTfPop(); return; }   // 再点一次同一个 ▾ = 收起
  OPEN_F = F; OPEN_COL = col;
  if (F.openCol !== undefined) F.openCol = col;
  pop.hidden = false;
  pop.innerHTML = tfPopHtml(F, col);
  placeTfPop();
  bindTfPop(F, col);
  tfHeadState(F);
}
/* 面板贴着表头 ▾（表格内滚动时表头是 sticky，位置基本不动；仍按当前矩形校正一次） */
function placeTfPop() {
  const pop = cqPopEl();
  if (!pop || pop.hidden || !OPEN_F || !OPEN_COL) return;
  const btn = document.querySelector(`${OPEN_F.table} [data-cq-head="${OPEN_F.idxOf[OPEN_COL]}"]`);
  if (!btn) return;
  const r = btn.getBoundingClientRect();
  const w = pop.offsetWidth || 300;
  const h = pop.offsetHeight || 320;
  const left = Math.min(Math.max(8, Math.round(r.left) - 10), Math.max(8, window.innerWidth - w - 8));
  // 2026-10-27：用户要求「二级菜单完整显示」——下方空间不够就翻到表头上方，两侧留 8px 余量
  let top = Math.round(r.bottom + 6);
  if (top + h > window.innerHeight - 8) {
    const above = Math.round(r.top - h - 6);
    top = above >= 8 ? above : Math.max(8, window.innerHeight - h - 8);
  }
  pop.style.top = top + "px";
  pop.style.left = left + "px";
}
/* 面板 HTML：按列类型给不同控件（取值列表 / 文本 / 数字 / 日期） */
const CQ_LIST_CAP = 60;   // 列筛选面板一次最多画多少个取值（超出靠搜索）

function tfPopHtml(F, col) {
  // 台账分页时：先把剩余页补齐，否则筛选只作用于已加载的行（结果会少）
  try {
    if (typeof F_LG !== "undefined" && F === F_LG && typeof LG_PG !== "undefined"
        && !LG_PG.allLoaded && typeof lgEnsureAll === "function") {
      // 2026-11-23：打上 _ensuring 标记，让 tfSetData 知道"这次数据变化是补全引起的"，
      // 从而重绘面板而不是关掉它（否则第一次点列筛选必被自己关掉）。
      // 已经有一轮补全在跑就不能再起第二轮，否则两轮互相抢 LG_PG.page。
      if (!F._ensuring) {
        F._ensuring = true;
        const done = () => { F._ensuring = false; };
        try { lgEnsureAll().then(done, done); } catch (e) { done(); }
      }
    }
  } catch (e) {}
  const kind = F.kindOf(col), cur = F.filters[col] || null;
  const head = `<div class="cq-pop-head"><span class="cq-pop-title">${esc(col)}</span>`
    + '<button type="button" class="cq-pop-x" data-cq-close aria-label="关闭">×</button></div>';
  const foot = '<div class="cq-pop-foot">'
    + `<button type="button" class="btn small" data-cq-reset${cur ? "" : " disabled"}>清除本列</button>`
    + '<span class="muted" id="cq-pop-count"></span>'
    + '<button type="button" class="btn small primary" data-cq-close>完成</button></div>';
  let body;
  if (kind === "list") {
    const st = F.stats[col] || {values: [], blank: 0, total: 0};
    const picked = (cur && cur.type === "list") ? new Set(cur.values) : new Set(st.values.map(x => x.v));
    const blankOn = (cur && cur.type === "list") ? !!cur.blank : st.blank > 0;
    body = `<div class="cq-dim">共 ${st.values.length} 个取值${st.blank ? ` · 另有 ${st.blank} 行为空` : ""}</div>`
      // 2026-12-01 QA：默认全选时点一项 = **排除**它（结果 461 条），和多数表格工具相反，
      // 用户会以为筛选坏了。语义不改（改黑/白名单影响所有表），只把规则写在面板上。
      + '<div class="cq-hint">勾选＝显示这些项；取消勾选＝排除它。只想看某一项：先点「全选」取消全部，再勾那一项。</div>'
      + `<input type="search" class="cq-search" data-cq-search placeholder="${CQ_LIST_HINT}" autocomplete="off">`
      + '<div class="cq-list" data-cq-list>'
      + `<label class="cq-item cq-item-top"><input type="checkbox" data-cq-all><b>全选</b><span class="cq-n">${st.values.length}</span></label>`
      // 2026-11-28：取值特别多的列（项目名称、业主这类几乎一行一个值）先只画前 60 个，
      // 否则面板要滚好几屏；输入搜索后照常全量匹配。
      + st.values.slice(0, CQ_LIST_CAP).map(x => `<label class="cq-item" data-v="${esc(x.v)}"><input type="checkbox" data-cq-val="${esc(x.v)}"`
          + `${picked.has(x.v) ? " checked" : ""}><span class="cq-t">${esc(x.v)}</span><span class="cq-n">${x.n}</span></label>`).join("")
      + (st.values.length > CQ_LIST_CAP
          ? `<div class="cq-dim cq-more">只列前 ${CQ_LIST_CAP} 个，其余用上面的搜索框找</div>` : "")
      + (st.blank ? `<label class="cq-item" data-v=""><input type="checkbox" data-cq-blank${blankOn ? " checked" : ""}>`
          + `<span class="cq-t">（空白）</span><span class="cq-n">${st.blank}</span></label>` : "")
      + "</div>";
  } else if (kind === "text") {
    const op = (cur && cur.type === "text") ? cur.op : "contains";
    const kw = (cur && cur.type === "text") ? (cur.kw || "") : "";
    body = `<div class="cq-dim">按「${esc(col)}」的文字筛选</div>`
      + `<select class="cq-op" data-cq-op>${CQ_TEXT_OPS.map(([v, t]) =>
          `<option value="${v}"${v === op ? " selected" : ""}>${t}</option>`).join("")}</select>`
      + `<input type="text" class="cq-kw" data-cq-kw value="${esc(kw)}" autocomplete="off"`
      + ` placeholder="关键词（留空 = 不筛选）"${op === "blank" ? " disabled" : ""}>`;
  } else {
    const isDate = kind === "date", isRate = kind === "rate";
    const i0 = F.idxOf[col];
    // 2026-11-21：这一列有多少格是文字（「待定」这类）？有就多给一档，没有就不添乱。
    // 判定口径与 cqNumOk / cqDateOk 完全一致，否则会出现"面板说有 2 格、筛出来 0 格"。
    let rawN = 0;
    if (i0 !== undefined) {
      F.rows.forEach((r) => {
        const s = cqStr(r[i0]);
        if (!s) return;
        if (isDate ? !/^\d{4}(-\d{2}(-\d{2})?)?$/.test(s) : !isFinite(Number(s))) rawN++;
      });
    }
    const ops = (isDate ? CQ_DATE_OPS : CQ_NUM_OPS).slice();
    if (rawN || (cur && cur.op === "rawval")) ops.push(["rawval", `（文字 ${rawN} 格）`]);
    const op = (cur && cur.type === kind) ? cur.op : (isDate ? "between" : "gt");
    const show = (x) => x == null ? "" : (isRate ? String(+(Number(x) * 100).toFixed(4)) : String(x));
    const a = (cur && cur.type === kind) ? show(cur.a) : "";
    const b = (cur && cur.type === kind) ? show(cur.b) : "";
    const type = isDate ? "date" : "number";
    const step = isRate ? ' step="0.01"' : (isDate ? "" : ' step="any"');
    const between = op === "between";
    const noVal = op === "blank" || op === "rawval";     // 这两档不需要填数值
    body = `<div class="cq-dim">${isDate ? "按日期比较" : isRate ? "按回款率比较（输入百分数，如 50 = 50%）" : "按数值比较"}</div>`
      + `<select class="cq-op" data-cq-op>${ops.map(([v, t]) =>
          `<option value="${v}"${v === op ? " selected" : ""}>${t}</option>`).join("")}</select>`
      + '<div class="cq-range">'
      + `<input type="${type}" data-cq-a value="${esc(a)}"${step}${noVal ? " disabled" : ""}>`
      + `<span class="cq-to muted"${between ? "" : " hidden"}>到</span>`
      + `<input type="${type}" data-cq-b value="${esc(b)}"${step}${between && !noVal ? "" : " disabled hidden"}>`
      + "</div>";
  }
  return head + '<div class="cq-pop-body">' + body + "</div>" + foot;
}
/* 面板 → 规则（rate 列输入的是百分数，落规则时换算成源表的小数口径） */
function tfReadPop(F, col) {
  const pop = cqPopEl(), kind = F.kindOf(col);
  if (!pop) return null;
  if (kind === "list") {
    const values = [...pop.querySelectorAll("[data-cq-val]")].filter(cb => cb.checked).map(cb => cb.dataset.cqVal);
    const bl = pop.querySelector("[data-cq-blank]");
    return {values: values, blank: !!(bl && bl.checked)};
  }
  const op = (pop.querySelector("[data-cq-op]") || {}).value || "contains";
  if (kind === "text") return {op: op, kw: (pop.querySelector("[data-cq-kw]") || {}).value || ""};
  if (op === "rawval") return {op: "rawval"};      // 文字档：不读数值框
  const raw = (sel) => { const el = pop.querySelector(sel); return el ? cqStr(el.value) : ""; };
  const conv = (s) => (kind === "rate" && s !== "") ? String(Number(s) / 100) : s;
  const a = conv(raw("[data-cq-a]"));
  return {op: op, a: a, b: op === "between" ? conv(raw("[data-cq-b]")) : ""};
}
function tfApplyPop(F, col) {
  const kind = F.kindOf(col);
  const rule = cqNormalize(kind, tfReadPop(F, col), F.stats[col]);
  if (rule) F.filters[col] = rule; else delete F.filters[col];
  // 面板是「即时生效」的：应用后「清除本列」的可用态必须跟着变，
  // 否则开面板时没条件→按钮 disabled，用户筛完再点它会被浏览器直接吃掉（点不动）。
  const pop = cqPopEl();
  const reset = pop ? pop.querySelector("[data-cq-reset]") : null;
  if (reset) reset.disabled = !F.filters[col];
  tfBody(F);
}
function bindTfPop(F, col) {
  const pop = cqPopEl();
  if (!pop) return;
  const kind = F.kindOf(col);
  const redraw = () => { pop.innerHTML = tfPopHtml(F, col); bindTfPop(F, col); placeTfPop(); tfBody(F); };
  pop.querySelectorAll("[data-cq-close]").forEach(b => b.addEventListener("click", closeTfPop));
  const reset = pop.querySelector("[data-cq-reset]");
  if (reset) reset.addEventListener("click", () => { delete F.filters[col]; redraw(); });
  if (kind === "list") {
    const syncAll = () => {
      const boxes = [...pop.querySelectorAll(".cq-item:not(.cq-item-top)")].filter(it => !it.hidden);
      const all = pop.querySelector("[data-cq-all]");
      if (!all) return;
      const on = boxes.filter(it => it.querySelector("input").checked).length;
      all.checked = boxes.length > 0 && on === boxes.length;
      all.indeterminate = on > 0 && on < boxes.length;
    };
    const search = pop.querySelector("[data-cq-search]");
    search.addEventListener("input", () => {
      const kw = cqStr(search.value).toLowerCase();
      pop.querySelectorAll(".cq-item:not(.cq-item-top)").forEach(it => {
        it.hidden = !!kw && !cqStr(it.dataset.v).toLowerCase().includes(kw);
      });
      syncAll();
    });
    const all = pop.querySelector("[data-cq-all]");
    all.addEventListener("change", () => {
      pop.querySelectorAll(".cq-item:not(.cq-item-top)").forEach(it => {
        if (!it.hidden) it.querySelector("input").checked = all.checked;
      });
      tfApplyPop(F, col);
    });
    pop.querySelectorAll(".cq-item:not(.cq-item-top) input").forEach(cb =>
      cb.addEventListener("change", () => { syncAll(); tfApplyPop(F, col); }));
    syncAll();
  } else {
    const opSel = pop.querySelector("[data-cq-op]");
    opSel.addEventListener("change", () => {
      const between = opSel.value === "between", blank = opSel.value === "blank";
      const to = pop.querySelector(".cq-to"), bIn = pop.querySelector("[data-cq-b]");
      const aIn = pop.querySelector("[data-cq-a]");
      if (to) to.hidden = !between;
      if (bIn) { bIn.hidden = !between; bIn.disabled = !between || blank; }
      if (aIn) aIn.disabled = blank;
      const kwIn = pop.querySelector("[data-cq-kw]");
      if (kwIn) kwIn.disabled = blank;
      tfApplyPop(F, col);
    });
    pop.querySelectorAll(".cq-range input, [data-cq-kw]").forEach(el =>
      el.addEventListener("input", () => tfApplyPop(F, col)));
  }
}
/* 点面板以外的地方 / Esc 收起；表内滚动与窗口变化时贴回表头 */
document.addEventListener("mousedown", (e) => {
  const pop = cqPopEl();
  if (!pop || pop.hidden) return;
  if (pop.contains(e.target)) return;
  if (e.target.closest && e.target.closest("[data-cq-head], [data-df-btn]")) return;   // 点 ▾ / 驾驶舱筛选框 交给 click 切换
  closeTfPop();
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeTfPop(); closeAlNotePop(); } });
window.addEventListener("resize", placeTfPop);

/* 动作日志「备注」按钮：事件委托（行会随刷新重建，绑定在 table 上更稳） */
(function () {
  const t = $("#lg-actions");
  if (!t) return;
  t.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest(".al-note-btn");
    if (!b) return;
    if (AL_DEL_MODE) return;      // 删除模式下不弹备注浮层（避免与「点表格外退出」打架）
    e.stopPropagation();
    const i = Number(b.dataset.alNote);
    const pop = alNotePop();
    if (pop && !pop.hidden && b.classList.contains("on")) { closeAlNotePop(); return; }  // 再点一次收起
    openAlNotePop(i);
  });
})();
/* 点备注菜单以外的地方收起（上传按钮的 input 弹窗不触发，这块只在 pop 内部/外部判断） */
document.addEventListener("mousedown", (e) => {
  const pop = alNotePop();
  if (!pop || pop.hidden) return;
  if (pop.contains(e.target)) return;
  if (e.target.closest && e.target.closest(".al-note-btn")) return;   // 点按钮交给上面的 click 切换
  closeAlNotePop();
});

$("#cq-reload").addEventListener("click", loadCollectionQueue);
$("#cq-rebuild").addEventListener("click", async () => {
  const tip = $("#cq-tip");
  const pool = cqPoolNow();
  // 晨越池队列＝实时投影，没有独立快照文件 → 后端回 noop，这里只刷新即可。
  tip.textContent = pool === "main" ? `${poolName("main")}队列取自${poolName("main")}合同数据，正在刷新……`
                                    : "正在按源表重建快照……";
  try {
    const r = await api("/api/collection_rebuild", {pool: pool});
    if (!r.ok) throw new Error(r.error);
    if (r.noop) {
      tip.textContent = `${poolName("main")}队列实时投影，共 ${r.rows} 行（无需按源表重建）`;
      toast(`${poolName("main")}队列已刷新`, "ok");
    } else {
      tip.textContent = `已重建 ${r.rows} 行` + (r.warning ? `（${r.warning}）` : "");
      toast("催收队列已重建", "ok");
    }
    loadCollectionQueue();
  } catch (e) { tip.textContent = e.message; toast(e.message, "err"); }
});

/* 本机选 PDF（**可一次多选**）→ [{name, b64}, …]（取消返回 []）。
 * 2026-10-19 第三十五轮用户口径「允许上传多个pdf，已上传的也能再上传」：
 * 表单的「上传PDF文件」与备注浮层的「上传PDF」共用这一处读取逻辑（只读文件、不落盘）。
 * 非 PDF 文件会被跳过并提示，不影响其余已选文件。 */
function readPdfPicks() {
  return new Promise((resolve) => {
    // 2026-10-30 修「附件上传点不动」：原实现 createElement 后直接 click()，
    // input 从未插入 DOM —— Chrome 勉强能弹，其他环境（内嵌浏览器/企业策略）弹不出来，
    // 且用户点「取消」时没有 cancel 事件兜底，Promise 永远挂着。
    const inp = document.createElement("input");
    inp.type = "file";
    inp.multiple = true;
    inp.accept = ".pdf,application/pdf";
    // 插进页面但不可见：既要能被浏览器正常打开，也不能影响布局
    inp.style.cssText = "position:fixed;left:-9999px;top:0;width:1px;height:1px;opacity:0";
    // 2026-11-03 修「点上传浮层就没了」：input 挂在 body 上，程序化 click() 会冒泡到
    // document，被「点外面关闭浮层」的监听收走 → 浮层关闭、文件框被打断，用户以为按钮坏了。
    inp.addEventListener("mousedown", (e) => e.stopPropagation());
    inp.addEventListener("click", (e) => e.stopPropagation());
    // 只让这个 Promise 结算一次（change / cancel / 失焦兜底 三条路都可能触发）
    let settled = false;
    const finish = (v) => {
      if (settled) return;
      settled = true;
      try { inp.remove(); } catch (e) { /* 已移除 */ }
      resolve(v);
    };
    inp.addEventListener("cancel", () => finish([]));          // 用户点取消
    inp.addEventListener("change", async () => {
      const fs = Array.from(inp.files || []);
      if (!fs.length) { finish([]); return; }
      // 2026-10-27：上传前按规格校验（扩展名 + 大小 + %PDF- 文件头），不合格就明确拒绝，
      // 不再"什么都不看直接传"。
      const PDF_MAX_MB = 20;                       // 单份凭证上限（MB）
      const badName = [], tooBig = [], notPdf = [], ok = [];
      for (const f of fs) {
        if (!/\.pdf$/i.test(f.name)) { badName.push(f.name); continue; }
        if (f.size > PDF_MAX_MB * 1024 * 1024) { tooBig.push(`${f.name}（${(f.size / 1048576).toFixed(1)}MB）`); continue; }
        ok.push(f);
      }
      if (badName.length) toast("已跳过非 PDF：" + badName.join("、"), "err");
      if (tooBig.length) toast(`已跳过超过 ${PDF_MAX_MB}MB 的文件：` + tooBig.join("、"), "err");
      if (!ok.length) { finish([]); return; }
      try {
        const out = [];
        for (const f of ok) {
          const buf = new Uint8Array(await f.arrayBuffer());
          // 魔数校验：真 PDF 前 5 字节是 %PDF-
          const head = String.fromCharCode.apply(null, buf.slice(0, 5));
          if (head !== "%PDF-") { notPdf.push(f.name); continue; }
          out.push({ name: f.name, b64: bytesToB64(buf) });
        }
        if (notPdf.length) toast("已跳过不是真 PDF 的文件：" + notPdf.join("、"), "err");
        finish(out);
      } catch (e) { toast("读取失败：" + e.message, "err"); finish([]); }
    });
    document.body.appendChild(inp);
    inp.click();
    // 兜底：某些浏览器「取消」不触发 cancel 事件，回到页面时若仍无文件就收尾，
    // 避免 Promise 永久挂起（用户会感觉按钮"点了没反应，第二次点也不动"）。
    setTimeout(() => {
      if (settled) return;
      window.addEventListener("focus", () => {
        setTimeout(() => { if (!settled && !(inp.files || []).length) finish([]); }, 500);
      }, { once: true });
    }, 300);
  });
}

/* 「追加动作」右侧的「上传PDF文件」（2026-10-19 第三十轮：按钮从备注框里移到这里）。
 * 附件必须依附于一条动作，所以点按钮只是**在本机选好 PDF 暂存内存**（AC_PDFS），
 * 真正落盘发生在点「追加动作」拿到 action_id 之后（见下面的提交处理）。
 * 2026-10-19 第三十五轮：改存**数组**，可连续点多次累加（同名后选覆盖前选）。 */
let AC_PDFS = [];             // [{name, b64}, …] —— 待随动作一起上传的 PDF
async function pickAcPdf() {
  const nm = $("#ac-pdf-name");
  const picks = await readPdfPicks();
  if (!picks.length) { if (!AC_PDFS.length && nm) nm.textContent = ""; return; }
  picks.forEach(p => {
    const at = AC_PDFS.findIndex(v => v.name === p.name);
    if (at >= 0) AC_PDFS[at] = p; else AC_PDFS.push(p);
  });
  if (nm) nm.textContent = `已选 ${AC_PDFS.length} 个：` + AC_PDFS.map(p => p.name).join("、")
    + "（点「追加动作」时一并上传）";
}
if ($("#ac-pdf-btn")) $("#ac-pdf-btn").addEventListener("click", pickAcPdf);

$("#ac-submit").addEventListener("click", async () => {
  // 单一日期框 = 动作执行日（用户 2026-10-15 口径）：计划日=完成日=该日期，留空按今日。
  // 二者必须同值 —— 只填计划日不填完成日会在台账里表现成「已计划未执行」，与表单语义不符。
  // 2026-10-22 第52轮：登记动作写入#ac-pool所选池（台账池/主表池）。
  const pool = acPoolNow();
  const dt = $("#ac-date").value.trim() || todayStr();
  const body = {
    contract_id: $("#ac-contract").value, node_id: "",
    action_type: $("#ac-type").value, plan_date: dt,
    done_date: dt, executor: "HUMAN",
    interrupt: $("#ac-interrupt").value === "1",
    confirmed_by: $("#ac-confirm").value.trim(), note: $("#ac-note").value.trim(),
    pool: pool,
  };
  try {
    const r = await api("/api/actions", body);
    if (!r.ok) throw new Error(r.error);
    // 备注框里若选了 PDF → 拿到流水号后随这条动作一起上传（**可多个**；单个失败不影响其余）
    let extra = "";
    if (AC_PDFS.length) {
      const okN = [], failN = [];
      for (const p of AC_PDFS) {
        try {
          const up = await api("/api/attachment_upload", {
            action_id: r.action_id, file_name: p.name, file_b64: p.b64, pool: pool,
          });
          if (up.ok) okN.push(up.file_name); else failN.push(p.name + "（" + up.error + "）");
        } catch (e2) { failN.push(p.name + "（" + e2.message + "）"); }
      }
      if (okN.length) extra += "，PDF 已上传 " + okN.length + " 个（" + okN.join("、") + "）";
      if (failN.length) extra += "，失败 " + failN.length + " 个：" + failN.join("；");
    }
    $("#ac-tip").textContent = "✓ 已追加动作" + extra;
    toast("已追加动作" + extra, extra.indexOf("失败") >= 0 ? "err" : "ok");
    $("#ac-confirm").value = ""; $("#ac-note").value = "";
    AC_PDFS = [];
    const nm = $("#ac-pdf-name"); if (nm) nm.textContent = "";
    // 登记完立刻在下方「动作日志」看到这一条 —— 日志的选池跟着切到同一池再刷新（否则跨池看不见新条）
    const lp = $("#alc-pool"); if (lp && lp.value !== pool) lp.value = pool;
    loadActionsTable();
  } catch (e) { $("#ac-tip").textContent = e.message; toast(e.message, "err"); }
});
function todayStr() { return new Date().toISOString().slice(0, 10); }

/* 账龄里「算不出天数」那一桶的桶名 —— 与 core/compute.py 的 AGING_UNKNOWN 必须一致
 * （那边是唯一真源；这里只为读 d.aging 时取这一桶用，改一处要同时改两处）。 */
const AGING_UNKNOWN_KEY = "逾期·天数不详";
/* 账龄桶顺序（2026-10-19 第三十三轮）：与 core/compute.py 的 AGING_ORDER 逐字一致（真源在那边）。
 * ⚠️ 为什么前端要自己存一份：后端只回**有数据的桶**（`{k: v for k in AGING_ORDER if k in ...}`），
 *    于是没有数据的档在**没有数据时整根柱子消失**，用户会以为平台没有这一栏。
 *    这里固定画满 4 档、缺的补 0 —— 是真"0"不是占位，一眼可核查，且金额合计不变。
 * 2026-10-19 第三十三轮（用户口径）：档位由 7 档合并为 **4 档**（1-180天 / 181-365天 /
 *    365天以上 / 不详）——「1-180天 181-365天 365天以上 不详，四个列就行」。 */
const AGING_ORDER = ["1-180天", "181-365天", "365天以上", AGING_UNKNOWN_KEY];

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
const F_TODO = tfRegister("todo", {
  table: "#dash-alerts", pager: "#todo-pager",
  pageSize: 10, nounUnit: "个合同", lockW: true, resizable: true,
  kindOf: () => "list",
  // 锁宽兜底：这 5 列合计别超过卡片宽度，否则会出现一条没必要的横向滚动条
  // （合同名 / 下一步 都是长文本，自然宽能撑到视口外）
  colMax: { "级别": 90, "合同": 430, "未付（元）": 150, "最长逾期": 215, "下一步": 300 },
  emptyText: "当前没有预警待办 —— 点上方「立即巡检」重扫一遍。",
});
let TODO_SEV = "";      // 级别筛选："" 全部 / "红" / "黄"

/* 今日待办卡片渲染（2026-11-28）：智能工作台页下半屏的唯一出口。
 * 数据只有 /api/dashboard 一个来源，除求和/筛选外不做任何口径计算。 */
function renderTodoCard(groups, total, fOn) {
  const list = groups || [];
  window.AI_TODO = { groups: list, total: Number(total || list.length), fOn: !!fOn };

  const tb = $("#dash-alerts");
  const tip = $("#dash-alert-tip");
  if (!tb) return;
  const redAll = list.filter(g => g.severity === "红").length;
  // 三个按钮上的数量（全部 / 红 / 黄）—— 与表格同源，不另算一套
  const setN = (id, n) => { const el = $(id); if (el) el.textContent = String(n); };
  setN("#todo-n-all", list.length);
  setN("#todo-n-red", redAll);
  setN("#todo-n-yellow", list.length - redAll);

  const shown = TODO_SEV ? list.filter(g => g.severity === TODO_SEV) : list;
  // 这里不能用 loadDashboard 里的本地常量 wan（那是函数内 const，取不到 → 曾报
  // "wan is not defined" 导致表格整块空白）。金额格式化在本函数内独立实现。
  // 2026-12-01 用户口径：未付一律显示**具体金额（元）**，不再折成「xx.xx 万」
  const money = (v) => "¥" + Number(v || 0).toLocaleString("zh-CN",
    {minimumFractionDigits: 2, maximumFractionDigits: 2});
  // 级别标签统一成同一种胶囊（原来红是裸字、黄是黄底胶囊，两种样式并排很怪）
  const sevTag = (s) => s === "红"
    ? '<span class="tag L3 sev-tag">红</span>'
    : '<span class="tag L2 sev-tag">黄</span>';

  const rows = [], html = [];
  shown.forEach(function (g) {
    /* 2026-11-26：天数与台账同一口径（状态机）。满两年的写清「保修期 2 年，已扣除」，
     * 否则这一列在台账写「逾期 32 天」、在看板写「762 天」，读的人以为其中一个错了。 */
    const st = String(g.overdue_status || "");
    const hasDays = !(g.overdue_days === null || g.overdue_days === undefined);
    const note = !hasDays ? ""
      : ((st === "逾期" || st === "质保金延期")
        ? '<span class="ovd-note">（保修期 2 年，已扣除）</span>'
        : (st === "逾期预警" ? '<span class="ovd-note">（按竣工日计）</span>' : ""));
    const daysHtml = hasDays ? (g.overdue_days + " 天" + note) : '<span class="muted">天数不详</span>';
    const nextTxt = g.next_action || g.next_kind || "—";
    // 筛选用文本与显示用 HTML 分开：rows 是纯文本（分页/筛选引擎要用），html 才是表格里看到的
    rows.push([
      String(g.severity || ""),
      String(g.contract || "") + " " + String(g.name || ""),
      String(Number(g.unpaid || 0)),
      hasDays ? String(g.overdue_days) : "",
      String(nextTxt),
    ]);
    html.push([
      sevTag(g.severity),
      `<b data-goto-cid="${esc(g.contract || "")}" data-goto-name="${esc(g.name || "")}"`
        + ` title="点击跳到台账查看这份合同的完整信息">${esc(g.contract)}</b>`
        + (g.copies > 1 ? `<span class="muted" title="同编号有 ${g.copies} 份合同">×${g.copies}</span>` : "")
        + (g.name ? `<span class="muted alert-name" title="${esc(g.name)}">${esc(g.name)}</span>` : ""),
      money(g.unpaid),
      daysHtml,
      esc(nextTxt),
    ]);
  });
  tfSetData(F_TODO, ["级别", "合同", "未付（元）", "最长逾期", "下一步"], rows, html);
  F_TODO.page = 1;                     // 换筛选 / 刷新数据都回第 1 页
  tfRender(F_TODO);

  if (tip) {
    const sum = shown.reduce((s, g) => s + Number(g.unpaid || 0), 0);
    tip.innerHTML = list.length
      ? (TODO_SEV
          ? `<b>${TODO_SEV} ${shown.length} 个</b> · 涉及未付 <b>${money(sum)}</b>`
            + `<span class="todo-sub-dim">｜ 全部 ${list.length} 个：红 ${redAll} · 黄 ${list.length - redAll}</span>`
          : `<b>${list.length} 个合同待处理</b> · 红 ${redAll} · 黄 ${list.length - redAll}`
            + ` · 涉及未付 <b>${money(sum)}</b>`)
      : (fOn ? "筛选范围内没有预警待办。" : "当前没有预警 —— 上面点「立即巡检」重扫一遍。");
  }
}

/* 级别筛选按钮（2026-12-01）：只重画表格，不发请求（数据已在 window.AI_TODO 里） */
(function todoSevBind() {
  const box = $("#todo-sev");
  if (!box) return;
  box.addEventListener("click", function (e) {
    const b = e.target.closest("[data-sev]");
    if (!b) return;
    TODO_SEV = b.dataset.sev || "";
    box.querySelectorAll("[data-sev]").forEach(function (x) {
      x.classList.toggle("on", (x.dataset.sev || "") === TODO_SEV);
    });
    renderTodoCard(window.AI_TODO.groups, window.AI_TODO.total, window.AI_TODO.fOn);
  });
})();

/* 工作台直接进来时也要有待办：没数据就取一次（api() 有内存缓存，重复调用不重复请求）。 */
async function ensureTodoLoaded() {
  if (window.AI_LOADING) return;
  if ((window.AI_TODO && (window.AI_TODO.groups || []).length)) return;
  window.AI_LOADING = true;
  try {
    const d = await api("/api/dashboard");
    renderTodoCard(d.alert_groups || [], Number(d.alert_group_total || 0), false);
  } catch (e) {
    const tip = $("#dash-alert-tip");
    if (tip && !tip.textContent) tip.textContent = "待办加载失败：" + e.message;
  } finally {
    window.AI_LOADING = false;
  }
}

function aiOpen(open) {
  const win = $("#ai-win"), fab = $("#ai-fab");
  if (!win || !fab) return;
  const willOpen = (open === undefined) ? win.hidden : !!open;
  win.hidden = !willOpen;
  fab.classList.toggle("on", willOpen);
  if (willOpen) {
    aiPlace();   // 恢复上次位置 / 首次居中偏右下
    // 窗口里只有对话：打开即把焦点给输入框，省一次点击
    setTimeout(function () { const i = $("#chat-input"); if (i) i.focus(); }, 40);
  }
}

/* 拖动：按住标题栏移动，限制在视口内；松手把位置记到 localStorage */
function aiClampPos(left, top) {
  const win = $("#ai-win");
  const w = win.offsetWidth, h = win.offsetHeight;
  const maxL = Math.max(8, window.innerWidth - w - 8);
  const maxT = Math.max(8, window.innerHeight - h - 8);
  return [Math.min(Math.max(8, left), maxL), Math.min(Math.max(8, top), maxT)];
}

function aiPlace() {
  const win = $("#ai-win");
  if (!win || win.hidden) return;
  let pos = null;
  try { pos = JSON.parse(localStorage.getItem("htcs_ai_pos") || "null"); } catch (e) { pos = null; }
  if (pos && isFinite(pos.left) && isFinite(pos.top)) {
    const c = aiClampPos(pos.left, pos.top);
    win.style.left = c[0] + "px"; win.style.top = c[1] + "px";
    win.style.right = "auto"; win.style.bottom = "auto";
    return;
  }
  // 首次：贴右下（距边 24 / 96，避开悬浮球）
  const w = win.offsetWidth, h = win.offsetHeight;
  const c = aiClampPos(window.innerWidth - w - 24, window.innerHeight - h - 96);
  win.style.left = c[0] + "px"; win.style.top = c[1] + "px";
  win.style.right = "auto"; win.style.bottom = "auto";
}

/* ⚠️ app.js 由 <script src> 在中段加载，此时 body 末尾的悬浮窗 DOM 还没解析出来
 * （踩过：点球没反应，因为 `$("#ai-fab")` 拿到 null 直接 return 了）。
 * 所以绑定必须等 DOM 就绪，不能直接 IIFE。 */
function aiBind() {
  const fab = $("#ai-fab"), win = $("#ai-win"), drag = $("#ai-drag");
  if (!fab || !win) return;
  fab.addEventListener("click", function () { aiOpen(); });
  fab.addEventListener("keydown", function (e) {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); aiOpen(); }
  });
  const min = $("#ai-min");
  if (min) min.addEventListener("click", function (e) { e.stopPropagation(); aiOpen(false); });
  // 全屏＝打开独立智能体页（2026-12-09）：客户多数直接用那个页面，这里给个入口
  const full = $("#ai-full");
  if (full) full.addEventListener("click", function (e) { e.stopPropagation(); window.open("/agent", "_blank"); });
  // Alt+A 开合（不抢输入框里的按键）
  document.addEventListener("keydown", function (e) {
    if (e.altKey && (e.key === "a" || e.key === "A")) {
      e.preventDefault();
      aiOpen();
    }
  });
  if (drag) {
    let sx = 0, sy = 0, ox = 0, oy = 0, moving = false;
    drag.addEventListener("pointerdown", function (e) {
      if (e.target.closest("button")) return;      // 点关闭/页签不触发拖动
      const r = win.getBoundingClientRect();
      sx = e.clientX; sy = e.clientY; ox = r.left; oy = r.top;
      moving = true;
      win.classList.add("dragging");
      try { drag.setPointerCapture(e.pointerId); } catch (err) {}
      e.preventDefault();
    });
    drag.addEventListener("pointermove", function (e) {
      if (!moving) return;
      const c = aiClampPos(ox + (e.clientX - sx), oy + (e.clientY - sy));
      win.style.left = c[0] + "px"; win.style.top = c[1] + "px";
      win.style.right = "auto"; win.style.bottom = "auto";
    });
    const stop = function () {
      if (!moving) return;
      moving = false;
      win.classList.remove("dragging");
      try {
        localStorage.setItem("htcs_ai_pos", JSON.stringify({
          left: parseInt(win.style.left, 10) || 0,
          top: parseInt(win.style.top, 10) || 0,
        }));
      } catch (err) {}
    };
    drag.addEventListener("pointerup", stop);
    drag.addEventListener("pointercancel", stop);
  }
  /* 2026-12-02 用户口径：AI 窗要能拉大（原来固定 420×640，看东西太窄）。
   * 尺寸手柄交给 CSS `resize: both`，这里只管两件事：
   *   ① 把用户拉过的尺寸记下来（localStorage，下次打开还是这个大小）；
   *   ② 双击标题栏 = 一键放大 / 还原（省得去抠右下角那个小手柄）。 */
  try {
    const _sz = JSON.parse(localStorage.getItem("htcs_ai_size") || "null");
    if (_sz && _sz.w >= 340 && _sz.h >= 380) {
      win.style.width = Math.min(_sz.w, window.innerWidth - 32) + "px";
      win.style.height = Math.min(_sz.h, window.innerHeight - 100) + "px";
    }
  } catch (err) {}
  if (typeof ResizeObserver !== "undefined") {
    let _zt = null;
    new ResizeObserver(function () {
      if (win.hidden) return;                 // 收起时尺寸是 0，别把 0 存进去
      clearTimeout(_zt);
      _zt = setTimeout(function () {
        try {
          localStorage.setItem("htcs_ai_size",
            JSON.stringify({w: win.offsetWidth, h: win.offsetHeight}));
        } catch (e) {}
      }, 350);
    }).observe(win);
  }
  if (drag) {
    drag.addEventListener("dblclick", function (e) {
      if (e.target.closest("button")) return;      // 双击关闭按钮不算
      const maxed = win.dataset.maxed === "1";
      if (maxed) {
        win.dataset.maxed = "";
        win.style.width = win.dataset.prevW || "";
        win.style.height = win.dataset.prevH || "";
      } else {
        win.dataset.prevW = win.style.width;
        win.dataset.prevH = win.style.height;
        win.dataset.maxed = "1";
        win.style.width = Math.min(window.innerWidth - 48, 980) + "px";
        win.style.height = Math.min(window.innerHeight - 120, 760) + "px";
      }
      win.style.left = ""; win.style.top = "";     // 回到默认贴右下
      aiPlace();
    });
  }
  window.addEventListener("resize", function () { aiPlace(); });
  // 默认落地页就是智能工作台（#view-chat 带 active），它的下半屏有待办卡 ——
  // 不点侧栏也必须自己把数据取回来，否则首屏那张表是空的。
  const cv = $("#view-chat");
  if (cv && cv.classList.contains("active")) ensureTodoLoaded();
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", aiBind);
} else {
  aiBind();
}

/* ---------------- 首页「合同概况」逐列筛选 ----------------
 * 数据源 /api/overview（台账 + 节点实时算出来的），与「合同主档」同一套筛选引擎。
 * **列定义不在这里写** —— 只声明「显示哪几列」（WB_VIEW，元素是列字典 COL 的 id），
 * 表头文字 / 筛选类型 / 单元格格式全部去列字典取（2026-11-24 用户要求）。
 *   · 「序号」显示源表序号（可重复，只用来在这张表里定位），编号才是对外业务标识；
 *   · 「时效剩余」按数字筛（还剩多少天），值形如 438；没有起算点的合同是「—」，用面板的「（空白）」筛；
 *   · 「逾期」＝列字典里的「逾期状态」（同一个五态判定，工作台表头用短名）；
 *   · 「片区」＝列字典「所属片区」，取合同自身 zone。
 * 想加/减一列：改 WB_VIEW 一行；想改这列的类型或金额格式：改列字典一处，三页同时生效。 */
/* 2026-12-01 用户口径：**首页不显示「序号」列**（源表行号，对客户没必要）。
 * 「手」标原本挂在这一列，改挂到「合同编号」后面，否则手动登记的合同就没有标记了。 */
// 2026-12-08：最后一列由「片区」(zone) 改为「区」(district) —— 片区已并入区，一对一。
const WB_VIEW = ["cid", "name", "owner", "progress", "ovd", "unpaid", "statute", "dist"];
const WB_COLS = WB_VIEW.map((id) => colHeader(id, "wb"));
/* 只有「包一层可点的 span」这件事是工作台独有的，其余一律同字典 */
const WB_DECOR = {
  // 「手」标（手动登记）跟着编号列走 —— 序号列已在 2026-12-01 隐藏。
  // data-goto-*：2026-12-01 用户口径「点编号直接跳到台账那一行」，cell-pop 委托里读它。
  cid: (inner, c) => `<span class="cid-plain" data-goto-cid="${esc(c.contract_id)}"`
    + ` data-goto-ref="${esc(String(c.id || ""))}" title="点击跳到台账查看这份合同的完整信息">${inner}</span>`
    + (String(c.source || "") === "manual" ? srcBadgeHTML() : ""),
};
/* 首页「合同概况」和队列 / 台账两池**同一套引擎**，差别只有展示哪几列；但这份表不能用 lockW。
 * 2026-11-27 用户口径：「这个展示页应该是从已有的表格复制过来的，为什么别的一改这个没同步成功？」
 * 排查结论：它就是漏了 lockW（队列/两池台账都开了），于是上下滚动时列宽按可见行重算、整排左右漂。
 * 但直接补 lockW 也不行：这份表 9 列、列少，量宽时表格被压到刚好铺满容器 → 量到的是压扁值，
 * 锁死后 nowrap 把「CY-JL-2019-001」截成「CY-JL-201…」（实测 24 处截断），比漂移更难用。
 * 所以这里改用 winMin：把窗口化门槛抬到 3000 行，行数以内**全量渲染** —— 列宽由全量数据决定，
 * 滚动不再重算（漂移消失），auto 布局的紧凑观感一点没变（不锁宽就不 nowrap、不截断）。
 * 两条路都别再走回去：lockW 会截断；窗口化会漂。 */
const F_WB = tfRegister("wb", {
  table: "#wb-contracts", chips: "#wbc-chips", clear: "#wbc-clear", tip: "#wbc-tip",
  kindOf: (c) => colKindOf(c), nounUnit: "份合同", winMin: 3000,
  // 2026-12-01 用户口径：一屏看不够（原来 260px 只露 4~5 行）→ 容器加高 + 每页 10 条 + 分页条。
  // ⚠️ 分页后必须 lockW：每页 10 行内容不同，auto 布局下翻页整排列宽都会重算
  //    （实测项目名称 488→254、合同编号 99→173，上下翻页像在抖）。锁一次就不动。
  //    colMax/colMin 是给锁宽兜底的：项目名称自然宽能到 488（挤掉别的列），
  //    「逾期」「未付」锁窄了会把「逾期 1290 天（保修期 2 年，已扣除）」「¥449,290.50」截成省略号。
  pageSize: 10, pager: "#wbc-pager",
  lockW: true, resizable: true,
  colMax: { "项目名称": 244, "业主": 150 },
  // 2026-12-08：「区」列原按自然宽分配只剩 66px，「龙岗区」被截成「龙岗…」→ 给个下限。
  colMin: { "合同编号": 118, "项目名称": 200, "业主": 130, "逾期": 232, "未付（元）": 168,
            "时效剩余": 100, "区": 82 },
});

/* 2026-11-30：首页「片区」列对齐那一整套（`ZONE_MAP` / `wbNname` / `loadZoneMap` /
 * `wbZoneOf`）删除 —— 首页合同概况已改走 COL 列字典，片区值直接随合同下发，
 * 这套「按项目名去催收队列快照里对齐」的旁路从改版后就没有调用点了。 */

/* ---------------- 台账与数据 ----------------
 * 台账是唯一事实源：合同主档 / 应收节点登记 / 动作流水全量展示。
 * 新增合同只写台账主档（不建实体档案目录，见使用说明第 15 条）。
 * 合同主档 / 动作日志都支持**逐列筛选**（与催收队列同一套引擎，2026-10-15 用户要求）。 */
/* 2026-10-17 用户拍板：合同主档 / 重名池扩为 **22 栏** ——
 *   合同编号（1）＋ 源表原始列 ＋ 汇总列「逾期 / 未付 / 利息 / 状态」（4）。
 * 2026-10-17 用户要求：删「业主类型」机关小标、删「序号」列（有合同编号即可）。
 * 2026-10-22 用户要求（第三轮）：**删掉系统自算的 4 列「逾期 / 未付 / 利息 / 状态」** ——
 *   「表头很多是我表格里没有的」。逾期/未付/利息仍在后端参与 KPI、预警、催收判定，只是不在这张表展示。
 * 2026-10-22 用户要求（第五轮，第四轮：「催收作战台和台账页面的池头都是不完整的要么多要么少」）：
 *   **两页表头统一用「源表原名」** —— 原先台账页用简称（项目/业主/签订日/已回款/未收款(实际)…），
 *   催收作战台用源表原名（项目名称/业主单位（甲方单位）/合同签订时间/已回款金额/未收款金额（依据实际投资额）…），
 *   同一份数据两套名字，用户对不上。现在**一律用源表原文**，与导入的 Excel 逐字一致。
 *   列集合也统一为「源表 18 列（含序号之后的全部列）」：补上催收队列缺的
 *   「未收款金额（依据合同额）」「已开票未回款」，加上系统列「合同编号」「节点」。
 * rows = 筛选裸值（数字列裸数字、日期列 ISO）；html = 单元格显示。主档 / 重名池共用。 */
/* 台账 / 主表池 / 自建池的**固定兜底列序** —— 表头文字一律从列字典取（`COL[id].label`），
 * 这里只写「哪几列、什么顺序」，不再重复写一遍表头和类型。
 * 只在「后端没给 columns」（老接口 / 该池还没导入）时用来撑表头；
 * 正常情况下列集合完全按本池源表表头走（2026-10-23 用户口径「一切以我导入的为主」）。 */
const LG_FALLBACK_IDS = [
  "cid", "name", "ptype", "owner", "sign", "accept",
  "amt_all", "amt_cy", "amt_orig", "paid", "inv_unpaid",
  "unpaid_c", "unpaid_i", "rate", "rate_a", "inv_n", "progress", "zone",
];
const LG_COLS = LG_FALLBACK_IDS.map((id) => COL[id].label);
/* 「节点」列（2026-10-21 用户口径）：所有池表格的**最后一栏**，存「节点」按钮。
 * 2026-11-30 用户口径：表头文字改「开票节点」（按钮上仍写「节点 N/M」）。
 * ⚠️ 改这里必须同时改 COL.node.label —— 两处逐字相同，见 COL_BY_LABEL 的用法。
 * ⚠️ 不能塞进 LG_FALLBACK_IDS —— 那样它会排在动态列之前；用户要的是「在所有池后面新增」，
 *    所以固定拼在 `lgAllCols()` 的末尾、单元格也最后 push（见 lgCells 末段）。 */
const NODE_COL = "开票节点";
/* 「逾期状态」列（2026-11-05）：按新口径判出的状态，排在「节点」之后。
 * 取值为 正常履约 / 逾期 / 逾期预警 / 质保金延期 / 待审核，由后端 /api/contracts 给出。 */
const OVD_COL = "逾期状态";
/* 动态列（2026-10-20）：导入自动扩容出的真实列。展示列名 = 源表头原文（重复 label 追加 key 消歧）。 */
let LG_EXTRAS = [];    // [{key, label, name}]；name = 去重后的展示列名（唯一，作 filter 键）
function lgExtraName(label, key, used) {
  let n = label || key;
  if (used.has(n)) n = `${n}（${key}）`;
  used.add(n);
  return n;
}
function lgSyncExtras(extraCols) {
  const used = new Set(LG_COLS);
  LG_EXTRAS = (Array.isArray(extraCols) ? extraCols : []).map(it => ({
    key: it.key, label: it.label || it.key,
    name: lgExtraName(it.label || it.key, it.key, used),
  }));
}
function lgAllCols() { return LG_COLS.concat(LG_EXTRAS.map(e => e.name), [NODE_COL, OVD_COL]); }
/* 标准字段 → 筛选类型。**源表列名（label）不等于字段名（key）** ——
 * 台账的列名一律用源表原文（"合同额（元）"），而字段叫 amount_orig，
 * 只按列名查列字典会落到兜底的 "list"（下拉枚举），于是金额列筛不了大小、日期列筛不了区间。
 * 2026-11-20 新建 5 个字段时就是因为这一点，新列全变成了枚举下拉。 */
const LG_KEY_KIND = {
  amount: "num", amount_orig: "num", amount_all: "num", amount_cy: "num",
  paid_amount: "num", invoice_unpaid: "num", unpaid_by_contract: "num",
  unpaid_by_invest: "num", collect_rate: "rate", collect_rate_actual: "rate",
  sign_date: "date", acceptance_date: "date", delivery_date: "date",
  last_invoice_date: "date",
};
/* 列名 → 标准字段 key。
 * ⚠️ 不能只查 LG_CUR_POOL：那个变量是全局单值，`loadLedger` 渲染完润达池后
 * 紧接着 `loadMainPool` 会把它改成 "main"，此时若再按它查，问的就是另一个池的列。
 * 两个池的表头可能不同，所以按"所有已加载的池"逐个找。 */
function lgKeyOfLabel(col) {
  const pools = Object.keys(LG_SRC_COLS_MAP);
  for (let i = 0; i < pools.length; i++) {
    const c = (LG_SRC_COLS_MAP[pools[i]] || []).find(x => (x.label || "") === col);
    if (c && c.std) return c.key;
  }
  return "";
}
function lgKindOf(col) {
  // 2026-11-30 用户口径：台账的「逾期状态」也要**按状态勾选**（正常履约 / 逾期 / 逾期预警 / 质保金延期），
  // 与催收作战台那一列完全一致；原来这里硬编码返回 "text"（只有包含/不包含/开头为），已被用户否掉。
  // ⚠️ 不要再给某一列在这里写例外 —— 类型统一查列字典 COL（逾期状态 = list）。
  if (col === NODE_COL) return "list";
  const _e = COL_BY_LABEL[col];
  if (_e) return _e.kind;
  const k = lgKeyOfLabel(col);
  if (k && LG_KEY_KIND[k]) return LG_KEY_KIND[k];
  return (LG_EXTRAS.some((x) => x.name === col) ? "text" : "list");
}
/* 金额 / 比率单元格：空值显示「—」（源表多列为空，不能用 ¥0.00 冒充真实数据） */
/* 金额 / 比率单元格：空值显示「—」（源表多列为空，不能用 ¥0.00 冒充真实数据）。
 * 2026-11-21：文字格（「待定」）走 rawCell 标黄，不再伪装成「—」（那是"没有值"的意思）。 */
const fmtYOpt = (v) => (v === "" || v == null) ? "—" : (isFinite(Number(v)) ? fmtY(v) : rawCell(v));
const fmtRateOpt = (v) => (v === "" || v == null) ? "—"
  : (!isFinite(Number(v)) ? rawCell(v) : cqShowNum(Number(v), true));
/* 一行合同 → 18 栏 + 动态列 + 节点列的 [筛选值数组, 显示 HTML 数组]；主档与重名池共用，保证两处逐格口径一致。 */
/* 长文本单元格 →「备注」按钮（2026-10-21 用户口径）：正文收进按钮，点开二级菜单看全文。
 * · 空白 → 灰色（disabled，点不动）；有内容 → 实心蓝（复用 .al-note-btn.has）。
 * · `noteCols` 是「长文本列」的索引集合（由调用方按整表数据判定），为 null 时不启用
 *   （晨越池等其余表保持原样，只显示原文）。
 * · 按钮只影响 HTML 显示；筛选用的 rows 仍是原文，逐列筛选不受任何影响。
 * ⚠️ 判长列的阈值用**整表视角**（该列任意一行的值够长即整列收起），
 *    否则同一列会出现「这行是按钮、那行是原文」的参差。 */
const LG_NOTE_MIN = 24;                  // 触发「收进备注按钮」的字符数下限
// 润达池基础栏数：18 栏（合同编号 + 源表 17 列；动态列从 18 起算；「节点」列固定在最末，不参与长文本判定）
// 2026-10-22 用户要求删掉系统自算的「逾期/未付/利息/状态」4 列，故 22 → 18。
const LG_BASE_COLS = 18;
/* 当前正在渲染的池（lgCells 生成「节点」按钮时写进 data-node-pool）。
 * 两池共用同一份单元格生成逻辑，靠这个变量区分按钮点开后该去哪读写节点。 */
let LG_CUR_POOL = "ledger";
/* 2026-11-19 用户口径：长文本列不再收进「备注」按钮，直接显示原文（超长省略、悬停看全文）。
 * 原来每格一个蓝色「备注」按钮，一屏几十个蓝点，比正文还抢眼。 */
function lgNoteBtnHtml(rowIdx, colIdx, raw) {
  const txt = String(raw == null ? "" : raw);
  if (!txt.trim()) return "";
  return `<span class="lg-long" title="${esc(txt)}">${esc(txt)}</span>`;
}
/* 「合同款」汇总节点隐藏（2026-10-22 用户口径）：
 * 导入时每份合同会自动生成一条汇总节点「合同款」（金额＝源表合同金额）。若该合同又被
 * 台账页曾有一张批量拆节点卡（预付款 / 进度款 / 结算 / 质保金 …，2026-11-25 已下线），这条汇总
 * 「合同款」就是重复的老口径，不该再出现 —— 只要该合同存在任意**非**「合同款」节点，
 * 就把「合同款」从表格「节点」按钮计数、二级菜单弹窗里一律剔除。
 * ⚠️ 纯展示过滤：只作用于前端节点列表，不动 receivables.csv、不参与金额/逾期/KPI 计算，
 *    也不影响 confirmNodePay 的写入（按 node_id 精确匹配）。 */
const SUMMARY_NODE_DESC = "合同款";
function visibleNodes(ns) {
  // 2026-11-25 用户口径（覆盖 2026-11-18）：导入时自动生成的「合同款」汇总节点**界面上不需要** ——
  // 抽屉顶部已经有「合同额 / 已收 / 差额」，节点列表只放人为拆出来的明细，后面的节点都在这三栏基础上加减。
  // ⚠️ 数据层**不删**：那条节点是期初已收（如 378 万）的唯一载体，删了已收会清零；
  //    这里只做展示过滤，表格「节点」按钮计数、抽屉列表、「节点合计」全部跟着它走。
  // ⚠️ 手工建的「合同款」（source=manual）照常显示，只过滤导入生成的。
  return (Array.isArray(ns) ? ns : []).filter(function (n) {
    return !(String(n.desc || "").trim() === SUMMARY_NODE_DESC
             && String(n.source || "") !== "manual");
  });
}
/* 2026-10-23 用户口径：「表格池里面的列全都删了不要有保留！一切以我导入的为主！」
 * 表格列**完全按本池源表表头**（后端 /api/contracts 的 `columns`）。
 * 有 columns → 逐列按源表原序原名渲染；没有（老接口 / 该池还没导入）→ 退回下面写死的 18 列。
 * 2026-11-24：删掉全局 LG_SRC_COLS —— 那是"最后一个加载的池"的列，
 * 和 LG_CUR_POOL 一样会在两池先后渲染时串味。现在只有一张表：池 key → 列。 */
const LG_SRC_COLS_MAP = {};      // 池 key → 该池的源表列（各池列可能不同）
function lgSyncSrcColumns(pool, cols) {
  // 2026-11-19：空数组不覆盖；同时**按池分开存**，
  // 否则池2 加载后会把池1 的列顶掉，列设置面板跟着变空（实测踩到）。
  // 2026-11-24：池 key 改成**必传**（原来读全局，翻页时可能已被另一个池顶掉）。
  const p = String(pool || LG_CUR_POOL || "ledger");
  if (Array.isArray(cols) && cols.length) LG_SRC_COLS_MAP[p] = cols;
}
function lgSrcColsOf(pool) {
  const m = LG_SRC_COLS_MAP[String(pool || LG_CUR_POOL || "ledger")];
  return (m && m.length) ? m : [];
}
/* 列设置（2026-11-19）：源表列默认只显示前 8 列，其余勾选后显示。
 * **按池各存一份** —— 润达池和晨越池的列不一样，一个设置不能串到另一个池去。
 * 「节点」「逾期」两列固定保留，不受这里控制。 */
/* 列偏好存储键：v2 → v3（2026-11-30）
 * 新默认列与「序号」隐藏都要立刻生效，而旧键里存的是老默认（含序号、规范状态）。
 * 换键 = 所有人回到新默认一次；之后再自定义照旧存 per-pool。 */
const COL_PREF_KEY = "htcc_col_pref_v3";
/* 台账永不显示的源表列（2026-11-30 用户口径）：
 * 「序号」只是源表里用来定位的行号，表里看不到、列设置里也没有；
 * 需要恢复时把这个数组清空即可（数据没删，只是不展示）。 */
/* 2026-12-08 用户口径：「区」和「所属片区」是同一件事（一对一），只保留「区」。
 * 数据层已把 zone 对齐成 district（本部 13 条除外），所以这里把「所属片区」列
 * **默认不显示**：老用户 localStorage 里存过这一列也会被 colPrefLabels 过滤掉。
 * 后端 zone 字段仍保留（权限按它过滤），只是界面上不再出现第二列。 */
const LG_HIDDEN_SRC = ["序号", "所属片区"];
/* 列设置里一列都没勾时的空表提示（2026-12-01 用户口径：真的清空后要提示去勾选）。
 * 注意与「池里没数据」区分开 —— 那句是 emptyText，这句是 _emptyTextOverride。 */
const LG_NO_COLS_TIP = "请点上方「列设置」勾选要显示的列 —— 当前一列都没选，所以什么都没显示";
let COL_PREF = null;                    // { poolKey: [label,...] }
function colPrefAll() {
  if (COL_PREF) return COL_PREF;
  try {
    const raw = localStorage.getItem(COL_PREF_KEY);
    const obj = raw ? JSON.parse(raw) : null;
    COL_PREF = (obj && typeof obj === "object" && !Array.isArray(obj)) ? obj : {};
  } catch (e) { COL_PREF = {}; }
  return COL_PREF;
}
let COL_PANEL_POOL = "";                 // 面板当前在给哪个池设置
function colPrefPool() { return COL_PANEL_POOL || LG_CUR_POOL || "ledger"; }
/* 默认显示哪几列（2026-11-30 用户口径，覆盖 2026-11-19 的「8 列」版本）：
 *   档案编号 / 项目名称 / 业主 / 区 / 合同额 / 实际合同额 / 回款金额
 *   （2026-12-08：「所属片区」已并入「区」，见 LG_HIDDEN_SRC 注释）
 *   ——「开票节点」「逾期状态」是系统列，永远拼在最后，不在这里。
 * 用关键词匹配，表头改名也不容易失配。
 * ⚠️ 「实际合同额」必须排在「合同额」前面 —— 否则关键词「合同额」会先命中长表头。
 * ⚠️ 「序号」已进 LG_HIDDEN_SRC，默认里不再出现。 */
function colPrefDefaultLabels(pool) {
  const cols = lgSrcColsOf(pool || colPrefPool());
  const want = [
    ["档案编号"], ["项目名称"], ["业主"], ["区"],
    ["实际合同额"], ["合同额"], ["回款金额", "已回款"],
  ];
  const picked = [];
  want.forEach(function (kws) {
    for (let i = 0; i < cols.length; i++) {
      const label = cols[i].label || "";
      if (picked.indexOf(label) >= 0) continue;
      if (LG_HIDDEN_SRC.indexOf(label) >= 0) continue;
      if (kws.some(function (k) { return label.indexOf(k) >= 0; })) { picked.push(label); return; }
    }
  });
  // 兜底：这个池的源表头一个都没命中（新池/表头全改了）→ 取前 7 个可见列，别给一张空表
  if (!picked.length) {
    for (let i = 0; i < cols.length && picked.length < 7; i++) {
      const label = cols[i].label || "";
      if (LG_HIDDEN_SRC.indexOf(label) < 0 && picked.indexOf(label) < 0) picked.push(label);
    }
  }
  return picked;
}
function colPrefLabels(pool) {
  const poolKey = pool || colPrefPool();
  const all = lgSrcColsOf(poolKey).map(function (c) { return c.label; });
  const savedRaw = colPrefAll()[poolKey];
  // 2026-12-01 用户口径：**全部清空就该是空的**。
  // 以前 kept 为空会回落默认列，于是列设置里点「清除全部」看着没反应（表格又变回默认那几列）。
  // 现在只有「从没设置过」（不是数组）才用默认；设置过就按存的来，存的是 [] 就一列都没有。
  if (!Array.isArray(savedRaw)) return colPrefDefaultLabels(poolKey);
  return savedRaw.map(String).filter(function (l) {
    return all.indexOf(l) >= 0 && LG_HIDDEN_SRC.indexOf(l) < 0;
  });
}
function colPrefSet(labels) {
  const m = colPrefAll();
  m[colPrefPool()] = labels.slice();
  COL_PREF = m;
  try { localStorage.setItem(COL_PREF_KEY, JSON.stringify(m)); } catch (e) {}
}

function lgTableCols(pool) {
  // 渲染时按**这张表自己的池**取列与偏好（2026-11-24：参数必传或走 F.pool，
  // 不再隐式读全局 LG_CUR_POOL —— 两个池先后渲染时全局值只会剩最后一个，见 F.pool 注释）
  const p = String(pool || LG_CUR_POOL || "ledger");
  const src = lgSrcColsOf(p);
  if (!src.length) return lgAllCols();
  const show = colPrefLabels(p);
  const cols = src.map(function (c) { return c.label; })
    .filter(function (l) { return show.indexOf(l) >= 0; });
  return cols.concat([NODE_COL, OVD_COL]);
}
const LG_MONEY_KEYS = new Set(["amount", "amount_all", "amount_cy", "paid_amount", "amount_orig",
                               "invoice_unpaid", "unpaid_by_contract", "unpaid_by_invest"]);
const LG_RATE_KEYS = new Set(["collect_rate", "collect_rate_actual"]);
const LG_DATE_KEYS = new Set(["sign_date", "acceptance_date", "delivery_date", "last_invoice_date"]);
function lgSrcVal(c, col) {
  // 「档案编号」这一栏后端映射到 `contract_id`，直接吐原始键会把内部编号 `CY-0001`
  // 露给用户，而同一条合同在首页/下拉里显示的是 `001` —— 一份合同两个编号。
  // 用户 2026-11-27：「档案编号不填直接输入应该是 001 而不是 cy001」。
  // 所以这一格跟别处一样走 contractLabel()（单一显示口径），筛选值同步用它。
  if (col && col.std && col.key === "contract_id") return contractLabel((c || {}).contract_id);
  return col.std ? c[col.key] : (c.extra || {})[col.key];
}
/* 动态列里哪些是「金额」：按源表表头判定（动态列 key 是 x1..xN，认不出语义，
 * 只能看 label）。命中就按金额格式化，否则同一个数字在标准列显示 ¥52,852.15、
 * 在动态列显示 52852.15，两种写法看着像两份数据。 */
const LG_EXT_MONEY_RE = /金额|未收|已回款|已收|价款|投资额|合同额|合计（按/;
const LG_EXT_RATE_RE = /回款率|比率|比例/;
/* 文字格标记（2026-11-21）
 * 这一格填的不是数字/日期（「待定」「按实际结算」…）→ 原文照显 + 淡黄底 + 悬停说明。
 * 为什么必须标：这类格子不进合计、不参与联动，如果跟正常值长得一样，
 * 用户会以为统计把它算进去了，最后对不上账还找不到原因。
 * 函数声明会提升，下面 fmtYOpt / lgSrcCellHtml 可以直接用。 */
function rawCell(s) {
  const t = String(s == null ? "" : s);
  return `<span class="cell-raw" title="这格是文字「${esc(t)}」，不参与合计与联动">${esc(t)}</span>`;
}
const LG_DATE_TEXT_RE = /^\d{4}-\d{2}-\d{2}/;
/* ★ 源表值的唯一格式化入口 —— 列字典的 COL_KIND_FMT 全部走它
 * kind = num / rate / date / text（list 与 text 同渲染）
 * 2026-11-03 用户口径「表格啥样导入啥样」：金额列没有值时显示 `/`（他 Excel 里就写 `/`）。
 * 数据库是数值列存不了 "/"，导入时会落成 0 或 NULL，所以只能在这一层还原成 `/`。
 * 2026-11-21：文字格不能显示成 `/` —— 那是「没有值」，而「待定」是「有值但还没定」，
 * 两者混在一起用户就分不清哪些格子是空的、哪些是自己写的字。 */
function srcCellHtml(kind, v) {
  const s = (v == null) ? "" : String(v);
  if (kind === "num") {
    const n = Number(s);
    if (!s) return "/";
    if (!isFinite(n)) return rawCell(s);
    if (n === 0) return "/";
    return fmtY(s);
  }
  if (!s) return "—";
  if (kind === "rate") return isFinite(Number(s)) ? fmtRateOpt(s) : rawCell(s);
  if (kind === "date") return LG_DATE_TEXT_RE.test(s) ? esc(s) : rawCell(s);
  return esc(s);
}
/* 台账主路径：按「后端给的源表列描述符 + 这一格的值」渲染。
 * 已知列（列字典里有）→ 直接查字典那条目的统一格式，改一次三页同时生效；
 * 动态列（x1..xN，认不出语义）→ 按表头关键词判金额 / 比率，仍是这一处说了算。 */
function lgSrcCellHtml(col, v) {
  const _label = String(col.raw_label || col.label || "");
  const _e = COL_BY_LABEL[_label];
  if (_e) return colFmt(_e, v);
  const _isMoney = LG_MONEY_KEYS.has(col.key) || (!col.std && LG_EXT_MONEY_RE.test(_label));
  const _isRate = LG_RATE_KEYS.has(col.key) || (!col.std && LG_EXT_RATE_RE.test(_label));
  return srcCellHtml(_isMoney ? "num"
    : (_isRate ? "rate" : (LG_DATE_KEYS.has(col.key) ? "date" : "text")), v);
}
/* 「节点」列单元格（2026-10-21）：所有池表格最后一栏，两种渲染路径共用
 * 2026-11-24：`pool` 必传 —— 写进 data-node-pool，点开抽屉时按它取节点。
 * 原来写的是全局 LG_CUR_POOL，台账的行在晨越池渲染完后再生成（翻页/补页）就会
 * 标成 "main"，点开显示「晨越池 + 该合同还没有应收节点」（实测复现）。 */
/* 「节点」列（唯一的生成入口，lgCells 两条路径都走它）
 * 2026-11-25：导入自动生成的「合同款」汇总节点被 visibleNodes 过滤掉后，绝大多数合同
 * 的可见节点数是 0 —— 若仍按「0 个就 disabled」渲染，抽屉再也打不开，用户没法加明细节点。
 * 所以判据改成：**有可见节点 或 当前身份可写** 就渲染可点按钮（只读身份仍保留灰按钮）。 */
function lgNodeCell(c, pool) {
  const p = String(pool || LG_CUR_POOL || "ledger");
  const ns = visibleNodes(c.nodes);
  const paidN = ns.filter(n => n.status === "PAID").length;
  const rowVal = ns.length ? `节点${ns.length} 已收${paidN}` : "无节点";
  const writable = window.CAN_WRITE !== false;
  const clickable = ns.length > 0 || writable;
  const tip = ns.length ? "查看应收节点 / 新增收款"
            : (writable ? "该合同还没有明细节点，点这里新增" : "该合同还没有应收节点");
  /* 2026-12-04 线上 bug：只读身份（如项目负责人）看到 0 节点的合同时，这个按钮是 disabled 的，
   * 当时**没带 data-node-cid / data-node-ref** —— 而首页点编号跳台账的定位（gotoLedgerContract）
   * 正是靠这两个属性找行的，于是「明明列表里有这份合同」却报"没找到"（fuzeren 点 CY-JL-2020-011）。
   * 现在两分支都带属性：属性只用于定位，disabled 照样点不动抽屉。 */
  const html = clickable
    ? `<button type="button" class="al-note-btn node-btn${ns.length ? " has" : ""}"`
      + ` data-node-cid="${esc(c.contract_id)}" data-node-ref="${esc(String(c.id || ''))}"`
      + ` data-node-pool="${esc(p)}" title="${tip}">节点 ${paidN}/${ns.length}</button>`
    : `<button type="button" class="al-note-btn node-btn" disabled`
      + ` data-node-cid="${esc(c.contract_id)}" data-node-ref="${esc(String(c.id || ''))}"`
      + ` title="${tip}">节点 0/0</button>`;
  return [rowVal, html];
}

/* 「逾期状态」单元格（2026-11-05）
 * 状态→配色：逾期红、逾期预警黄、质保金延期蓝、待审核灰、正常履约绿。
 * 鼠标悬停看判定原因（后端 overdue_reason 给的原话）。 */
function lgOvdCell(c) {
  // 2026-12-01：台账用紧凑版（只显示状态胶囊，天数/口径放悬停提示）——
  // 详见 ovdCellCompact 的注释。列宽因此从 ~200px 收到表头文字宽度。
  const pair = ovdCellCompact(c.overdue_status, c.overdue_days_new, c.overdue_reason, c.overdue_days_basis);
  // 2026-11-30：**筛选值只留状态本身**。台账「逾期状态」筛选面板必须是 4 个状态，
  // 不能带着天数（每个天数各成一个筛选项，历史实测 33 项）。
  pair[0] = String((c || {}).overdue_status || "").trim() || "—";
  return pair;
}

function lgCells(c, noteCols, rowIdx, pool) {
  // 2026-11-24：`pool` 必传（各表用 F.pool）。列名、列偏好、节点按钮的池标记
  // 全部从这一个参数推出来，不再读全局 LG_CUR_POOL。
  const _p = String(pool || LG_CUR_POOL || "ledger");
  const _src = lgSrcColsOf(_p);
  // —— 按源表表头渲染 ——
  if (_src.length) {
    // 2026-11-19：只生成**当前显示的那些列**的单元格。
    // 之前表头按列设置只画 8 列、数据行仍按 40 个源列生成，出现「表头 11 格、
    // 数据 42 格」的错位（实测：表头后半截空白、数字串到别的列下面）。
    const _show = colPrefLabels(_p);
    const _cols = _src.filter(col => _show.indexOf(col.label) >= 0);
    const rows = [], html = [];
    _cols.forEach(col => {
      const v = lgSrcVal(c, col);
      rows.push(cqStr(v));
      // 「手」标不在这里加：下方已有统一处理（挂在序号列），避免出现两个「手」。
      html.push(lgSrcCellHtml(col, v));
    });
    // 未收款状态徽标（2026-10-26）：挂在**主口径未收款列**上，同一行只挂一个。
    // 必须放在 noteCols 处理之后 —— 长文本列会被换成「备注」按钮，先挂就被覆盖了。
    // 源表该列本来就空时（显示「—」）不保留破折号，只留徽标。
    let _bi = -1;
    for (const _n of UNPAID_COL_PREFER) {
      const _k = _cols.findIndex(col => col.label === _n);
      if (_k >= 0) { _bi = _k; break; }
    }
    if (_bi >= 0) {
      // 2026-10-26 用户口径「那就一致吧」：这一列显示**系统算的未收金额**（与徽标同源），
      // 不再用源表那一格 —— 否则会出现「金额空白、徽标却写着有欠款」的自相矛盾。
      // 筛选值 rows 同步换成同一口径，按金额筛选才不会与显示打架。
      const _uv = (c.unpaid == null || c.unpaid === "") ? "" : String(c.unpaid);
      rows[_bi] = _uv;
      html[_bi] = fmtYOpt(_uv) + unpaidBadge(c.unpaid);
    }
    // 手动登记的合同：「手」标挂在**序号**列。台账页没有合同编号列（表头 = 源表原样），
    // 原来手标靠 cidCell 挂在编号后面，编号列没了手标就没地方落（2026-10-29 用户反馈）。
    if (String(c.source || "") === "manual") {
      let _mi = _cols.findIndex(col => col.label === "序号");
      if (_mi < 0) _mi = _cols.findIndex(col => col.label === "项目名称");
      if (_mi >= 0 && html[_mi] !== undefined) {
        html[_mi] += srcBadgeHTML();
      }
    }
    const [nr, nh] = lgNodeCell(c, _p);
    rows.push(nr); html.push(nh);
    const [or_, oh] = lgOvdCell(c);
    rows.push(or_); html.push(oh);
    return [rows, html];
  }
  /* 退回路径（后端没给 columns：老接口 / 该池还没导入）——
   * 2026-11-24：原来这里是**第三份**「列名 + 取值 + 格式」手抄清单（18 列），
   * 台账换一列要改三处。现在按列字典的固定兜底列序 LG_FALLBACK_IDS 渲染，
   * 金额 / 日期 / 比率格式与主路径共用 srcCellHtml（0 和空同样显示 「/」）。 */
  const rows = [], html = [];
  LG_FALLBACK_IDS.forEach(function (id) {
    const e = COL[id];
    rows.push(colGet(e, c));
    // 本路径没有「序号」列，「手」标挂在编号后（cidCell 自带）
    html.push(id === "cid" ? cidCell(c) : colCellHtml(e, c));
  });
  // 未收款状态徽标（2026-10-26）：按主口径未收款列定位（索引不硬编码，列序调整时自动跟随）。
  const _ui = ["unpaid_i", "unpaid_c"].map((id) => LG_FALLBACK_IDS.indexOf(id)).filter((i) => i >= 0)[0];
  if (_ui !== undefined && html[_ui] !== undefined) {
    // 该列一律显示系统算的未收金额，与徽标同源。
    const _uv = (c.unpaid == null || c.unpaid === "") ? "" : String(c.unpaid);
    rows[_ui] = _uv;
    html[_ui] = fmtYOpt(_uv) + unpaidBadge(c.unpaid);
  }
  // 动态列（2026-10-20）：原样透出；空值显示「—」
  const extra = c.extra || {};
  LG_EXTRAS.forEach(e => {
    const v = extra[e.key];
    rows.push(cqStr(v));
    html.push((v === "" || v == null) ? "—" : esc(String(v)));
  });
  // 长文本列统一换成「备注」按钮（空值 → 灰，有值 → 蓝）
  if (noteCols && noteCols.size) {
    for (let i = 0; i < html.length; i++) {
      if (noteCols.has(i)) html[i] = lgNoteBtnHtml(rowIdx, i, rows[i]);
    }
  }
  // 「节点」列（2026-10-21）：**最后一栏**。有节点 → 蓝色按钮（点开出二级菜单、逐节点新增收款）；
  // 没有节点 → 灰色按钮（disabled，点不动）。筛选值用「节点N 已收M」文本。
  // ⚠️ 必须放在「备注」按钮替换之后：这一格永远不是长文本列，别被收进备注按钮。
  // 有手动明细节点 → 汇总「合同款」不再出现（visibleNodes 统一口径，与弹窗一致）
  // 2026-11-25：生成逻辑收敛到 lgNodeCell 一处（原来这里手抄了第四份）。
  const [nr_, nh_] = lgNodeCell(c, _p);
  rows.push(nr_); html.push(nh_);
  const [or_, oh] = lgOvdCell(c);
  rows.push(or_); html.push(oh);
  return [rows, html];
}
const F_LG = tfRegister("lg", {
  table: "#lg-contracts", chips: "#lgc-chips", clear: "#lgc-clear", tip: "#lgc-tip",
  kindOf: lgKindOf, nounUnit: "份合同", lockW: true, pool: "ledger",
  // 2026-11-30 用户口径：台账加分页（每页 20 条），不再靠无限滚动；片区列压窄
  // 2026-12-01 用户口径：省 / 市 两列自然宽虚高（各约 88px，内容只有「广东」「深圳」）压到 64；
  //   「区」被压成「龙…」抬到 96（5 个字以内够用）；逾期状态改紧凑胶囊后不再需要上限。
  pageSize: 20, pager: "#lg-pager", resizable: true,
  colMax: { "所属片区": 104, "省": 64, "市": 64 },
  colMin: { "区": 96 },
  // 0 行时不画表头，只显示这句（用户 2026-10-22：空池不该还摆着一排列头）
  emptyText: () => `${poolName("ledger")}暂无数据 —— 到下方「一键导入本地数据」把表格导入${poolName("ledger")}，或点「新增合同登记」手工加一份`,
});
/* 2026-11-19：原来的「备注」按钮浮层整套删除（用户口径：直接显示原文就够）。
 * 连带删掉 openLgNotePop / closeLgNotePop / 事件委托 / #lg-note-pop DOM。 */

/* ---- 「节点」列的二级菜单（2026-10-21 用户口径）----
 * 表格末尾「节点」按钮 → 浮层列出该合同所有应收节点：左开票、右收款。
 * 收款走 POST /api/node_payment_add（记一笔明细），不再有「一键确认整节点」的旧接口
 * （2026-11-13 下掉 /api/node_confirm：它只写节点已收、不写明细，下次按明细重算会把已收抹掉）。
 * 节点数据随 /api/contracts 一起下发，这里按 `池|合同` 缓存，点按钮时直接取。 */
const NODE_CTX = {};                       // "ledger|CY-0001" → [{node_id,desc,amount,...}]
function nodeCtxKey(pool, cid) { return `${pool}|${cid}`; }
function nodeCachePut(pool, list) {
  (list || []).forEach(c => {
    // 2026-11-12：按**内部 id** 分组。编号允许重复（源表就有），用编号做 key 会互相覆盖
    const key = (c.id !== undefined && c.id !== null && Number(c.id) > 0) ? c.id : c.contract_id;
    NODE_CTX[nodeCtxKey(pool, key)] = Array.isArray(c.nodes) ? c.nodes : [];
  });
}
function nodePop() { return $("#node-pop"); }
/* 节点抽屉的开/关（2026-11-18 P2）
 * 三件事必须成对：遮罩显隐、body 锁滚动（补滚动条宽度防抖）、滑入 class。
 * 关闭不做滑出动画 —— 关的时候直接收，少一个"动画中还能点到"的中间态。 */
let _nodeLock = null;
function nodeDrawerOpen() {
  const pop = nodePop();
  const scrim = document.getElementById("node-scrim");
  // 已经在开着的状态（例如收款后原地重开同一个合同）就别再锁一次 ——
  // 重复锁会把"已锁"的状态记成原值，关闭时页面永远回不到可滚。
  if (pop && !pop.hidden) {
    if (scrim) { scrim.hidden = false; scrim.classList.add("on"); }
    return;
  }
  const sbw = window.innerWidth - document.documentElement.clientWidth;
  _nodeLock = { overflow: document.body.style.overflow, pad: document.body.style.paddingRight };
  document.body.style.overflow = "hidden";
  if (sbw > 0) document.body.style.paddingRight = sbw + "px";
  if (scrim) scrim.hidden = false;
  if (pop) { pop.hidden = false; pop.classList.remove("on-slide"); }
  requestAnimationFrame(function () {
    if (scrim) scrim.classList.add("on");
    if (pop) pop.classList.add("on-slide");
  });
}
function nodeDrawerClose() {
  const pop = nodePop();
  const scrim = document.getElementById("node-scrim");
  if (pop) { pop.classList.remove("on-slide"); pop.hidden = true; }
  if (scrim) { scrim.classList.remove("on"); scrim.hidden = true; }
  if (_nodeLock) {
    document.body.style.overflow = _nodeLock.overflow || "";
    document.body.style.paddingRight = _nodeLock.pad || "";
    _nodeLock = null;
  }
}

document.addEventListener("keydown", function (e) {
  if (e.key !== "Escape") return;
  const p = nodePop();
  if (p && !p.hidden) closeNodePop();
});

function closeNodePop() {
  const p = nodePop();
  if (p) { p.hidden = true; p.innerHTML = ""; }
  nodeDrawerClose();
  const b = document.querySelector(".node-btn.on");
  if (b) b.classList.remove("on");
}
/* 用抽屉自己记住的 pool/cid/ref 重开（2026-11-28）。
 * 从通知「直达项目」打开时，表格里那一行可能根本没渲染（分页/筛选），
 * 原来改完节点靠 `querySelector('.node-btn[data-node-ref]')` 找按钮，找不到就直接关抽屉，
 * 用户会以为保存失败。这里用抽屉自己的 dataset 造一个等价按钮，走同一个 openNodePop。 */
function nodeReopenFromPop() {
  const pop = nodePop();
  if (!pop || !pop.dataset.nodeRef) return false;
  const b = document.createElement("button");
  b.type = "button";
  b.dataset.nodePool = pop.dataset.nodePool || "ledger";
  b.dataset.nodeCid = pop.dataset.nodeCid || "";
  b.dataset.nodeRef = pop.dataset.nodeRef;
  openNodePop(b);
  return true;
}
/* 在台账里定位一份合同（2026-11-28）：切到台账 → 按编号搜索 → 滚到那一行并短时高亮。
 * 只有第一个池有搜索框（#lg-q），别的池只把池卡片滚出来，不硬造第二套筛选；
 * 也**不**替用户改别的筛选条件 —— 输入框回写只在这里「用户点了定位」时才做。 */
async function locateContractRow(pool, cid, ref) {
  closeNodePop();
  const nav = document.querySelector('.nav-item[data-view="ledger"]');
  if (nav) nav.click();
  await new Promise(function (r) { setTimeout(r, 60); });
  const _pool = pool || "ledger";
  if (_pool === "ledger" && cid) {
    const box = $("#lg-q");
    if (box && String(box.value || "").trim() !== String(cid)) {
      box.value = cid;
      LG_Q = String(cid).trim().toLowerCase();
      if (typeof loadLedger === "function") await loadLedger();
    }
  }
  const escd = (window.CSS && CSS.escape) ? CSS.escape(String(ref || "")) : String(ref || "");
  const b = document.querySelector('.node-btn[data-node-ref="' + escd + '"]');
  const tr = b && b.closest("tr");
  if (!tr) {
    toast("已切到「" + poolName(_pool) + "」，这一行不在当前筛选或已加载范围里", "err");
    return false;
  }
  tr.scrollIntoView({block: "center", behavior: "smooth"});
  tr.classList.add("row-flash");
  setTimeout(function () { tr.classList.remove("row-flash"); }, 2600);
  return true;
}
/* 从智能工作台点合同编号/合同 → 直接跳到台账并定位那一行（2026-12-01 用户口径）
 * 「目前打开一个小菜单显示详细内容，把这个去了，转为直接跳转到台账与数据部分」。
 *
 * 定位办法：台账每行的「开票节点」按钮带着 `data-node-ref`（内部主键）/`data-node-cid`（编号），
 * 在 F.html（单元格 HTML 矩阵）里按这两个值找行号，再算它在第几页 —— 不动搜索框、不改筛选，
 * 用户原来的台账状态不被破坏。
 * 池的判断优先用内部 id（两池编号会重，id 全局唯一）；今日待办的行只有编号，退化为按编号找。
 */
/* ================= 删除合同（2026-12-09） =================
 * 系统此前没有删除入口（只能进库删）。这里做成正式按钮：检索 → 选中 → 二次确认 → 调接口。
 * 数据源与「台账修改」同一份（edSearchList/edSearchNorm），不另建一套检索规则。
 * 有收款的合同后端会拒绝，前端在这里先把"会连带删掉什么"说清楚。 */
let DEL_PICK = null;          // 当前选中的合同对象

function delPool() { return ($("#del-pool") || {}).value || LG_SCOPE || "ledger"; }
function delList() { return delPool() === "main" ? POOL_CONTRACTS : CONTRACTS; }

function delReset() {
  DEL_PICK = null;
  if ($("#del-search-q")) $("#del-search-q").value = "";
  if ($("#del-target")) $("#del-target").innerHTML = "还没有选中合同";
  if ($("#del-actions")) $("#del-actions").hidden = true;
  if ($("#del-confirm")) { $("#del-confirm").hidden = true; $("#del-confirm").innerHTML = ""; }
  delRenderMenu();
}

function delRenderMenu() {
  const box = $("#del-search-menu");
  if (!box) return;
  const q = String(($("#del-search-q") || {}).value || "").trim();
  const by = ($("#del-search-by") || {}).value || "name";
  if (!q) { box.hidden = true; return; }
  const key = edSearchNorm(q);
  const hits = (delList() || []).filter(c => {
    const f = by === "cid" ? String(c.contract_id || "") : String(c.name || "");
    return edSearchNorm(f).indexOf(key) >= 0;
  }).sort((a, b) => {
    // 编号/名称完全相等的排最前：输 "003" 时别让 CY-JL-2020-003 顶在 003 前面
    const ea = edSearchNorm(String(by === "cid" ? a.contract_id : a.name) || "");
    const eb = edSearchNorm(String(by === "cid" ? b.contract_id : b.name) || "");
    return (ea === key ? 0 : 1) - (eb === key ? 0 : 1);
  }).slice(0, 20);
  $("#del-search-tip").textContent = hits.length ? `匹配 ${hits.length} 份` : "没有匹配的合同";
  if (!hits.length) { box.hidden = true; return; }
  box.innerHTML = hits.map((c, i) =>
    `<div class="combo-item" data-del-i="${i}">`
    + `<b>${esc(c.contract_id || "")}</b> · ${esc(c.name || "")}`
    + `<span class="muted">（${esc(c.counterparty || "")}）</span></div>`).join("");
  box.hidden = false;
  box.querySelectorAll("[data-del-i]").forEach(el => el.addEventListener("mousedown", (ev) => {
    ev.preventDefault();
    delPick(hits[Number(el.dataset.delI)]);
  }));
}

function delPick(c) {
  DEL_PICK = c;
  const box = $("#del-search-menu");
  if (box) box.hidden = true;
  const amt = Number(String(c.amount || "").replace(/,/g, ""));
  $("#del-target").innerHTML =
    `<b>${esc(c.contract_id || "")}</b> · ${esc(c.name || "")}`
    + `<br><span class="muted">业主 ${esc(c.counterparty || "—")} · 区 ${esc(c.district || "—")}`
    + ` · 实际合同额 ${isFinite(amt) ? amt.toLocaleString("zh-CN", { minimumFractionDigits: 2 }) : "—"} 元`
    + ` · ${esc(c.overdue_status || "")}</span>`;
  $("#del-actions").hidden = false;
  $("#del-confirm").hidden = true;
}

async function delOpen() {
  lgSyncModalPool("#del-pool");
  delReset();
  lgModalOpen("#del-card", "删除合同");
  await new Promise(r => setTimeout(r, 120));
  const q = $("#del-search-q");
  if (q) q.focus();
}

/* 二次确认：把"会删掉什么"摆出来，用户点"确认删除"才调接口 */
async function delAsk() {
  if (!DEL_PICK) return;
  const c = DEL_PICK;
  const box = $("#del-confirm");
  box.hidden = false;
  // 不另发一次详情请求：节点/收款的准确条数删完由接口回（toast 里报），
  // 这里只把"会连带删掉什么"讲清楚，避免为了显示数字再拼一套查询参数。
  box.innerHTML =
    `<div class="card" style="border-color:#e6b8b3;background:#fff8f7;margin:10px 0 0">`
    + `<div style="font-weight:600;color:#c0392b;margin-bottom:6px">确认删除这一份？删掉就恢复不了</div>`
    + `<div><b>${esc(c.contract_id || "")}</b> · ${esc(c.name || "")}</div>`
    + `<div class="muted">会同时删掉它的<b>应收节点</b>与<b>收款明细</b>，不可恢复。`
    + `已经登记过收款的合同，后端会拒绝删除（财务流水不能随手抹）。</div>`
    + `<div class="row" style="margin-top:10px">`
    + `<button class="btn" id="del-do" type="button" style="color:#fff;background:#c0392b;border-color:#c0392b">确认删除</button>`
    + `<button class="btn" id="del-cancel" type="button">取消</button></div></div>`;
  $("#del-cancel").addEventListener("click", () => { box.hidden = true; box.innerHTML = ""; });
  $("#del-do").addEventListener("click", async () => {
    const btn = $("#del-do");
    btn.disabled = true; btn.textContent = "删除中…";
    try {
      const r = await api("/api/contract_delete",
                          { pool: delPool(), contract_id: c.contract_id, ref: c.id });
      if (!r || !r.ok) throw new Error((r && r.error) || "删除失败");
      toast(`已删除 ${c.contract_id || ""}（节点 ${r.nodes_deleted || 0} 个、收款 ${r.payments_deleted || 0} 笔）`);
      /* 2026-12-09 用户口径：删完要自动刷新 —— 原来连续删时，刚删的那条还留在检索候选/列表里，
       * 只有手动 F5 才消失。这里三件事一起做：①两个池的前端缓存里摘掉这一条；
       * ②重置删除卡片（检索框/目标/确认区）；③台账重拉 + 首页重载（KPI 与合同清单）。 */
      try {
        [CONTRACTS, POOL_CONTRACTS].forEach(function (arr) {
          const i = (arr || []).findIndex(function (x) { return String(x.id) === String(c.id); });
          if (i >= 0) arr.splice(i, 1);
        });
      } catch (e) {}
      delReset();
      lgModalClose();
      await lgSwitchScope(delPool());
      try { await loadOverview(); } catch (e) {}
    } catch (e) {
      btn.disabled = false; btn.textContent = "确认删除";
      toast(String(e.message || e), "err");
    }
  });
}

async function gotoLedgerContract(cid, ref, name) {
  // 2026-12-02：用户口径「点编号跳去台账」= 结束上一处选中，这里统一清掉
  rowHlClearAll();
  const nav = document.querySelector('.nav-item[data-view="ledger"]');
  if (nav) nav.click();
  await new Promise(function (r) { setTimeout(r, 80); });

  // ① 这份合同在哪个池：内部 id 命中优先；没有 id 时按「编号 + 项目名称」认
  //    （两池编号会重合 —— 实测 CY-QZ-2021-007 在润达池是 209、晨越池是 709，
  //     只按编号会跳到另一份合同上）
  let pool = "ledger";
  try {
    const nm = String(name || "").trim();
    const hit = (arr) => (arr || []).some(x => ref
      ? String(x.id || "") === String(ref)
      : (String(x.contract_id || "") === String(cid)
         && (!nm || String(x.name || "").trim() === nm)));
    const inL = hit(CONTRACTS), inM = hit(POOL_CONTRACTS);
    if (!inL && inM) pool = "main";
  } catch (e) {}

  // ② 切到那个池（顺手把数据刷成最新）
  // ⚠️ 台账顶部的搜索框也要清：残留的旧搜索词会把目标合同筛掉（实测从首页点另一份合同，
  //    台账还停在上一次的搜索结果里 → 定位不到、只弹一句「没找到」）。
  try {
    const qbox = $("#lg-q");
    if (qbox && String(qbox.value || "").trim()) { qbox.value = ""; LG_Q = ""; }
  } catch (e) {}
  try {
    if (typeof lgSwitchScope === "function") await lgSwitchScope(pool);
    else if (pool === "main") await loadMainPool();
    else await loadLedger();
  } catch (e) {}

  const F = (pool === "main") ? F_RM : F_LG;
  /* 2026-12-01 QA 修复：台账若正带着列筛选，目标行可能被筛掉 → 原来只弹一句「没找到」。
   * 用户点编号就是要看这一行，所以先把这池的列筛选清掉、回第 1 页再找。 */
  if (Object.keys(F.filters || {}).length) { F.filters = {}; F.page = 1; tfBody(F); }
  const nm = String(name || "").trim();
  const refNeedle = ref ? ('data-node-ref="' + String(ref) + '"') : "";
  const cidNeedle = cid ? ('data-node-cid="' + String(cid) + '"') : "";
  const hasName = function (all) { return !nm || all.indexOf(esc(nm)) >= 0 || all.indexOf(nm.slice(0, 12)) >= 0; };
  const html = F.html || [];
  /* 依次尝试：ref+名称 → 编号+名称 → 编号 → ref。
   * 2026-12-04：原来只认 ref，ref 一旦对不上（比如那行渲染时没带属性）就直接判"没找到"，
   * 明明列表里有这份合同 —— 现在退回按编号找，同编号两份时靠名称区分。 */
  let idx = -1;
  if (refNeedle) idx = html.findIndex(function (h) { const a = h.join(""); return a.indexOf(refNeedle) >= 0 && hasName(a); });
  if (idx < 0 && cidNeedle) idx = html.findIndex(function (h) { const a = h.join(""); return a.indexOf(cidNeedle) >= 0 && hasName(a); });
  if (idx < 0 && cidNeedle) idx = html.findIndex(function (h) { return h.join("").indexOf(cidNeedle) >= 0; });
  if (idx < 0 && refNeedle) idx = html.findIndex(function (h) { return h.join("").indexOf(refNeedle) >= 0; });
  if (idx < 0) {
    toast("已切到「" + poolName(pool) + "」，但列表里没找到 " + String(cid || ref || "这份合同")
      + " —— 可能被搜索/列筛选挡住了", "err");
    return false;
  }
  // ③ 跳到它所在的那一页，再滚到这一行并闪一下
  if (F.pageSize > 0) F.page = Math.floor(idx / F.pageSize) + 1;
  tfRender(F);
  const pos = (F.pageSize > 0) ? (idx % F.pageSize) : idx;
  /* 高亮要补一次：tfRender 之后 ResizeObserver 可能还会再重画一次 tbody（innerHTML 重写），
   * 把刚加上的 row-flash 冲掉（实测：页码已跳到第 11 页，但高亮行找不到）。
   * 做法：先标一次并滚到中间，200ms 后再按行号重标一次。 */
  const mark = function () {
    const tbody = document.querySelector(F.table + " tbody");
    const row = tbody && tbody.children[pos];
    if (!row) return;
    row.scrollIntoView({block: "center", behavior: "smooth"});
    row.classList.add("row-flash");
    setTimeout(function () { row.classList.remove("row-flash"); }, 2600);
  };
  mark();
  setTimeout(mark, 200);
  return true;
}

/* 节点收款凭证（2026-10-22 用户口径）：「在已收款的下面加一个上传 pdf 按钮，里面存放 pdf 的」。
 * 每个**已收款**节点下面挂 PDF：可多份、同名覆盖、可单独 × 删除、可点文件名预览。
 * 存储：`receivables.csv` 的 `paid_attachment` 列（`;` 分隔），实体在 `附件/<合同键>/`。 */
function nodeAttList(n) {
  const raw = String((n && n.paid_attachment) || "").trim();
  if (!raw) return [];
  const out = [];
  raw.split(";").forEach(s => { const t = s.trim(); if (t && out.indexOf(t) < 0) out.push(t); });
  return out;
}
function nodeAttUrl(n, name) {
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const cid = n.contract_id || (pop && pop.dataset.nodeCid) || "";
  return "/api/node_attachment?contract=" + encodeURIComponent(cid)
    + "&node=" + encodeURIComponent(n.node_id) + "&name=" + encodeURIComponent(name)
    + "&pool=" + pool;
}
function nodeAttHtml(n) {
  const atts = nodeAttList(n);
  const rows = atts.length
    ? atts.map((nm, k) =>
        `<div class="node-att-row"><a href="${esc(nodeAttUrl(n, nm))}" target="_blank"`
        + ` rel="noopener" title="点击预览/下载">${esc(nm)}</a>`
        + `<button type="button" class="al-att-del" data-node-attdel="${k}" title="删除这个凭证">×</button></div>`)
        .join("")
    : "";
  if (!atts.length) return "";      // 没凭证就不占位（2026-11-18）
  return `<div class="node-atts"><div class="node-atts-hd">收款凭证（${atts.length}）</div>${rows}</div>`;
}
/* 节点编辑态（2026-10-30）：点「改」整行变输入框，保存走 /api/node_update。
 * 已收款的节点也允许改 —— 用户口径「录错了要能改」。 */
/* 节点名称下拉（2026-11-05 用户口径，2026-11-25 改「尾款」→「结算」）：
 *   预付款 / 进度款 / 结算 / 质保金 / 其他
 *   选「其他」时出现一个补充输入框，存成「其他-项目款」这种格式。
 * 老数据里像「合同款」这种不在选项内的，归到「其他」并把原文塞进补充框，不丢内容。
 * ⚠️ 预付款、结算一个合同各只能有一个（2026-11-25 用户口径）：已存在的类型在
 *   下拉里置灰并标「（已有）」，保存后端再兜一次。 */
const NODE_KINDS = ["预付款", "进度款", "结算", "质保金", "其他"];
const NODE_SINGLE_KINDS = ["预付款", "结算"];
function nodeKindSplit(cur) {
  const v = String(cur || "").trim();
  if (!v) return { kind: "", tail: "" };
  if (v === "其他") return { kind: "其他", tail: "" };
  if (v === "尾款") return { kind: "结算", tail: "" };   // 2026-11-25 术语统一，老数据不迁库只按结算显示
  if (NODE_KINDS.indexOf(v) >= 0) return { kind: v, tail: "" };
  // 2026-11-30：进度款可多笔，后端自动编号「进度款1 / 进度款2 …」。
  // 这里把它认回「进度款」类型 —— 否则编辑时会被当成「其他」，
  // 下拉显示成「其他」+ 说明框里塞「进度款2」（实测过的坑）。
  if (/^进度款\d+$/.test(v)) return { kind: "进度款", tail: "" };
  if (v.indexOf("其他-") === 0) return { kind: "其他", tail: v.slice(3) };
  return { kind: "其他", tail: v };          // 老数据原样落到补充框
}
/* 该合同已占用的「只能有一个」类型（预付款 / 结算），供下拉置灰。 */
function nodeTakenKinds(list) {
  const out = {};
  (list || []).forEach(n => {
    const k = nodeKindSplit(n.desc).kind;
    if (NODE_SINGLE_KINDS.indexOf(k) >= 0) out[k] = true;
  });
  return out;
}
function nodeKindJoin(kind, tail) {
  const k = String(kind || "").trim();
  const t = String(tail || "").trim();
  if (!k) return t;                           // 没选类型但有文本 → 原样
  if (k !== "其他") return k;
  return t ? ("其他-" + t) : "其他";
}
/* attr = "data-n"（新增表单）或 "data-e"（行内编辑） */
function bindKindToggle(scope, attr) {
  if (!scope) return;
  scope.querySelectorAll(`[${attr}="ksel"]`).forEach(sel => {
    const label = sel.closest("label");
    const txt = label && label.querySelector(`[${attr}="ktext"]`);
    if (!txt) return;
    const sync = () => { txt.style.display = sel.value === "其他" ? "" : "none"; };
    sel.addEventListener("change", sync);
    sync();
  });
}
function nodeNameFieldHtml(attr, cur, taken) {
  const { kind, tail } = nodeKindSplit(cur);
  const used = taken || {};
  const opts = ['<option value="">请选择</option>']
    .concat(NODE_KINDS.map(k => {
      // 已被本合同占用的「只能有一个」类型 → 置灰；当前节点自己的类型保持可选（编辑态）
      const dup = NODE_SINGLE_KINDS.indexOf(k) >= 0 && used[k] && k !== kind;
      return `<option value="${k}"${k === kind ? " selected" : ""}${dup ? " disabled" : ""}>`
        + `${k}${dup ? "（已有）" : ""}</option>`;
    }))
    .join("");
  return `<label>名称<select ${attr}="ksel">${opts}</select>`
    + `<input ${attr}="ktext" placeholder="其他说明，如 项目款" value="${esc(tail)}"`
    + ` style="margin-top:4px;${kind === "其他" ? "" : "display:none"}"`
    + ` autocomplete="off"></label>`;
}

function nodeEditHtml(n, list) {
  const amt = Number(n.amount || 0);
  // 2026-11-13：名称是「类型 + 说明」两个控件，拼回时会把非四类标准名（如导入生成的
  // 「合同款」）变成「其他-合同款」。所以把渲染时的初始值记下来，保存时**只有真的改过
  // 名称控件才回传 desc** —— 通用规则，不针对某一个名字做特判。
  const _ns = nodeKindSplit(n.desc);
  return `<div class="node-item editing" data-node-row="${esc(n.node_id)}" data-node-editrow="1"`
    + ` data-init-ksel="${esc(_ns.kind)}" data-init-ktext="${esc(_ns.tail)}">`
    + `<div class="node-edit-grid">`
    + nodeNameFieldHtml("data-e", n.desc, nodeTakenKinds(list))
    + `<label>金额（人民币）<input data-e="amount" value="${amt || ""}" inputmode="decimal"></label>`
    + `<label>时间<span class="dt-wrap"><input data-e="due_date" type="date" value="${esc(n.due_date || "")}"></span></label>`
    + `<label>开票次数<input value="1" disabled></label>`
    + `</div>`
    + `<div class="node-btnrow"><button type="button" class="btn mini primary" data-node-save="${esc(n.node_id)}">保存</button>`
    + `<button type="button" class="btn mini" data-node-cancel="${esc(n.node_id)}">取消</button>`
    + `<span class="muted" data-node-etip></span></div></div>`;
}
/* ===== 收款明细缓存（2026-11-12 节点改版）=====
 * 一个节点可挂多条收款；弹窗打开时按合同一次性拉全部明细，避免每节点一次请求。
 */
const NODE_PAYS = {};

async function loadNodePays(cid, force, ref) {
  if (!cid) return {};
  if (NODE_PAYS[cid] && !force) return NODE_PAYS[cid];
  try {
    // 2026-11-14：带上内部 id（ref）。编号允许重复（源表就有两组），只传编号时
    // 后端只能取第一条 → 第二条同编号合同的收款会显示成第一条的。
    const qs = "/api/node_payments?contract=" + encodeURIComponent(cid)
             + (ref ? "&ref=" + encodeURIComponent(ref) : "");
    const d = await api(qs);
    NODE_PAYS[cid] = (d && d.ok && d.by_node) ? d.by_node : {};
  } catch (e) {
    NODE_PAYS[cid] = NODE_PAYS[cid] || {};
  }
  return NODE_PAYS[cid];
}

function nodePaysOf(n) {
  const pop = nodePop();
  const cid = (pop && pop.dataset.nodeCid) || "";
  const m = NODE_PAYS[cid] || {};
  return m[n.node_id] || [];
}

/* 新增收款的内联表单（不另开浮层，避免层叠问题） */
function payFormHtml(nid) {
  const today = new Date().toISOString().slice(0, 10);
  return `<div class="pay-form" data-pay-form="${esc(nid)}">`
    + `<input data-pf="amount" placeholder="到账金额（人民币）" inputmode="decimal" autocomplete="off">`
    + `<input data-pf="date" type="date" value="${today}">`
    + `<button type="button" class="btn mini primary" data-pay-ok="${esc(nid)}">确定</button>`
    + `<button type="button" class="btn mini" data-pay-cancel="1">取消</button>`
    + `<span class="muted" data-pf-tip></span></div>`;
}

/* 一致/不一致标签（只读身份也要看得到） */
/* 2026-11-14：这条收款是不是「期初」——导入时源表的回款汇总，不是人点出来的。
 * 判据：created_by='import'，或备注以「期初」开头。 */
function isOpeningPay(p) {
  return String((p && p.created_by) || "") === "import"
      || String((p && p.note) || "").indexOf("期初") === 0;
}

/* 收款明细列表 */
function nodePaysHtml(n) {
  const pays = nodePaysOf(n);
  // 标题放进这里：.node-pays 会在明细加载完/收款变动后整块重绘，
  // 放在外面的话笔数和「一致/不一致」会停在首渲时的旧值（实测显示 0 笔）。
  // 2026-11-19 用户口径：一致/不一致标签删掉 —— 节点行上已经有「未收/部分/已收/超收」，
  // 同一件事说两遍只会互相打架。
  const head = `<div class="node-pays-hd"><span>收款记录</span>`
    + `<span class="np-cnt">${pays.length} 笔</span></div>`;
  if (!pays.length) return head + '<div class="muted" style="font-size:12px">还没有收款记录</div>';
  const ro = window.CAN_WRITE === false;
  const rows = pays.map(function (p) {
    return `<div class="pay-row">`
      + `<span class="pay-date">${esc(p.paid_date || "—")}</span>`
      + (isOpeningPay(p) ? `<span class="pay-tag" title="导入时源表的回款汇总，没有逐笔日期">期初</span>` : "")
      + `<span class="pay-amt">${fmtY(Number(p.amount || 0))}</span>`
      + (ro ? "" : `<button type="button" class="pay-op" data-pay-edit="${p.id}" title="修改这条收款">改</button>`
        + `<button type="button" class="pay-op" data-pay-del="${p.id}" title="删除这条收款">删</button>`)
      + `</div>`;
  }).join("");
  return head + rows;
}

function nodeItemHtml(n) {
  const amt = Number(n.amount || 0), got = Number(n.paid_amount || 0);
  const retention = !!n.is_retention;
  const pays = nodePaysOf(n);
  const lastDate = pays.length ? String(pays[pays.length - 1].paid_date || "") : "";
  // 2026-11-12：只读身份在**渲染时**就不输出写按钮 —— 之前靠事后 querySelectorAll 移除，
  // 异步刷新后会重新冒出来（实测踩过）。
  const ro = window.CAN_WRITE === false;

  // 2026-11-18 P2：抽屉里收起时也要能看见金额/已收/状态，否则一行只剩个名字。
  // 状态词按定稿口径：未收 / 部分 / 已收 / 超收。
  const _st = (amt > 0 && got >= amt) ? (got > amt ? ["over", "超收"] : ["done", "已收"])
            : (got > 0 ? ["part", "部分"] : ["none", "未收"]);
  return `<div class="node-item${n.status === "PAID" ? " is-paid" : ""}" data-node-row="${esc(n.node_id)}">`
    + `<div class="node-head"><span class="node-title"><b>${esc(n.desc || "节点")}`
    + `<i class="nd-src">${String(n.source || "") === "manual" ? "手动" : "导入"}</i></b>`
    // 2026-11-16 用户口径：节点编号要在界面能看到（否则无法确认新编号是否生效）
    + `<span class="node-nid">${esc(dispNodeId(n.node_id))}</span>`
    + (retention ? '<i class="rv-sub">不计入金额</i>' : "")
    + `</span>`
    + `<span class="node-row-amt" title="节点金额">${fmtY(amt)}</span>`
    + `<span class="node-row-paid" title="已收合计">${fmtY(got)}</span>`
    + `<span class="node-st ${_st[0]}">${_st[1]}</span>`
    + `</div>`
    + `<div class="node-body">`
    // ---------- 左：开票 ----------
    + `<div class="node-col node-inv">`
    + `<div class="node-line"><span class="k">金额</span><span class="v">${fmtY(amt)}</span></div>`
    + `<div class="node-line"><span class="k">时间</span><span class="v">${esc(n.due_date || "—")}</span></div>`
    + `<div class="node-line"><span class="k">开票次数</span><span class="v">1</span></div>`
    + (ro ? "" : `<div class="node-line"><button type="button" class="btn mini" data-node-attup`
      + ` title="上传PDF（可多选）">上传PDF文件</button><span class="muted" data-node-atip></span></div>`)
    + nodeAttHtml(n)
    + `</div>`
    // ---------- 右：收款 ----------
    + `<div class="node-col node-pay">`
    + `<div class="node-line"><span class="k">已收</span><span class="v">${fmtY(got)}</span></div>`
    + `<div class="node-line"><span class="k">最近收款</span><span class="v">${esc(lastDate || "—")}</span></div>`
    + (ro ? "" : `<button type="button" class="np-pay" data-node-pay="${esc(n.node_id)}"`
      + ` title="${retention ? "质保金缴纳不影响合同金额" : "记录一笔到账，合同已收随之更新"}">新增收款</button>`)
    + `<div class="node-pays" data-pays-box="${esc(n.node_id)}">` + nodePaysHtml(n) + `</div>`
    + `</div>`
    + (ro ? "" : `<div class="np-ops">`
      + `<button type="button" data-node-edit="${esc(n.node_id)}" title="修改这一笔">修改节点</button>`
      + `<span class="dot">·</span>`
      + `<button type="button" data-node-del="${esc(n.node_id)}" title="删除这一笔" class="danger">删除节点</button>`
      + `</div>`)
    + `</div></div></div>`;
}

/* 收款变化后**只刷新内容区**，不重建整行 —— 重建会让按钮的点击绑定失效（实测踩过） */
/* 合同对象统一从 contractOf(pool, ref) 取（2026-11-25）：编号可重复，必须用内部 id；
 * 以前的 findContractByRef 只接受「一份列表」，自建池传错列表就取到空对象，已删除。 */
function refreshNodeAfterPay(pool, cid, nid, paid) {
  const pop = nodePop();
  if (!pop) return;
  const list = NODE_CTX[nodeCtxKey(pool, (pop && pop.dataset.nodeRef) || cid)] || [];
  const n = list.find(function (x) { return String(x.node_id) === String(nid); });
  if (!n) return;
  if (paid != null) n.paid_amount = paid;
  const item = pop.querySelector('.node-item[data-node-row="'
    + ((window.CSS && CSS.escape) ? CSS.escape(nid) : nid) + '"]');
  if (!item) return;
  const pays = nodePaysOf(n);
  const got = Number(n.paid_amount || 0), amt = Number(n.amount || 0);
  // 2026-11-25：节点行头部的「已收/状态」也要跟着改 —— 原来只改右栏「已收」，
  // 头部仍是打开抽屉时的 ¥0.00/未收，看起来像收款没记上（明细已经 123.45）。
  const _st = (amt > 0 && got >= amt) ? (got > amt ? ["over", "超收"] : ["done", "已收"])
            : (got > 0 ? ["part", "部分"] : ["none", "未收"]);
  const headPaid = item.querySelector(".node-row-paid");
  if (headPaid) headPaid.textContent = fmtY(got);
  const headSt = item.querySelector(".node-st");
  if (headSt) { headSt.textContent = _st[1]; headSt.className = "node-st " + _st[0]; }
  const lines = item.querySelectorAll(".node-pay > .node-line");
  if (lines[0]) { const v = lines[0].querySelector(".v"); if (v) v.textContent = fmtY(got); }
  if (lines[1]) {
    const v = lines[1].querySelector(".v");
    if (v) v.textContent = pays.length ? String(pays[pays.length - 1].paid_date || "—") : "—";
  }
  const dates = pop.querySelector("[data-node-dates]");
  if (dates) {
    const _src = contractOf(pool, (pop && pop.dataset.nodeRef) || cid, cid);
    // 2026-11-25：这里原来传的是**未过滤**的原始 list，导入的「合同款」汇总节点会混进
    // 「节点合计」（实测加一个 10 元进度款后显示 475,679.34 = 汇总 475,669.34 + 10）。
    // 与顶部合计共用 visibleNodes 同一口径。
    dates.textContent = nodeDatesHtml(visibleNodes(list), _src,
      NODE_PAYS[(pop.dataset.nodeCid || "")] || {});
  }
  const box = item.querySelector(".node-pays");
  if (box) box.innerHTML = nodePaysHtml(n);
  // 顶部合计
  const vis = visibleNodes(list);
  const src = contractOf(pool, (pop && pop.dataset.nodeRef) || "", cid);
  const sumEl = pop.querySelector(".node-sum");
  if (sumEl) sumEl.outerHTML = nodeSumHtml(vis, src);
}

/* 收款保存后的联动（2026-11-18）。
 * ⚠️ 必须放在**保存成功之后**单独调用，不能塞进 refreshNodeAfterPay：
 * 那个函数在弹层首次渲染时也会对每个节点调用一次，里面再触发"重开弹层"
 * 就会形成 openNodePop → loadNodePays → refreshNodeAfterPay → openNodePop 的死循环，
 * 表现为点「+ 添加节点」后表单自己收起来（本地实测 1 秒后复现）。 */
function afterPaymentSaved(pool, cid) {
  refreshAfterNodeChange().then(function () {
    const pop = nodePop();
    const ref = (pop && pop.dataset.nodeRef) || cid;
    const esc = (window.CSS && CSS.escape) ? CSS.escape(String(ref)) : String(ref);
    const again = document.querySelector(`.node-btn[data-node-ref="${esc}"]`);
    if (again) openNodePop(again); else nodeReopenFromPop();
  });
}
function renderNodeList(pop, list) {
  const box = pop && pop.querySelector(".node-list");
  if (!box) return;
  box.innerHTML = list.length
    ? list.map(nodeItemHtml).join("")
    : '<div class="muted">（该合同还没有应收节点）</div>';

  // 2026-11-18 P2：抽屉里一行一个节点，点标题行展开，同一时间只展开一个。
  // 默认展开第一个 —— 大多数合同只有 1~3 个节点，全收起会显得"点了没反应"。
  const popEl = pop;
  box.querySelectorAll(".node-item").forEach(function (item) {
    const head = item.querySelector(".node-head");
    if (!head) return;
    head.addEventListener("click", function (e) {
      if (e.target.closest("button")) return;      // 改 / 删 按钮不算展开
      const wasOpen = item.classList.contains("open");
      box.querySelectorAll(".node-item.open").forEach(function (x) { x.classList.remove("open"); });
      if (!wasOpen) {
        item.classList.add("open");
        popEl.dataset.openRow = item.dataset.nodeRow || "";
      } else {
        popEl.dataset.openRow = "";
      }
    });
  });
  // 2026-11-18：默认全部收起（用户口径：打开后不该自己展开一个）。
  // 但要记住"上次展开的是哪个"——收款/改节点会整体重渲染，不记住就会跳回去或全收起。
  const keep = popEl.dataset.openRow || "";
  if (keep) {
    const hit = box.querySelector('.node-item[data-node-row="'
      + ((window.CSS && CSS.escape) ? CSS.escape(keep) : keep) + '"]');
    if (hit) hit.classList.add("open");
  }
}

let _NODE_OPEN_SEQ = 0;
async function openNodePop(btn) {
  const pop = nodePop();
  if (!pop || !btn) return;
  const seq = ++_NODE_OPEN_SEQ;
  const pool = btn.dataset.nodePool || "ledger";
  const cid = btn.dataset.nodeCid || "";
  // 2026-11-12：优先用内部 id 定位（编号可能重复，两条同编号合同不能混）
  const ref = btn.dataset.nodeRef || cid;
  // 有手动明细节点 → 汇总「合同款」不再列出（与表格「节点」按钮计数同口径）
  let list = visibleNodes(NODE_CTX[nodeCtxKey(pool, ref)] || []);
  // 2026-11-25：统一按「池 + 内部主键」取合同。自建池首次点开时列表可能还没进缓存，
  // 这里补拉一次该池；否则合同额会显示 0，或按同 id 取到别的池的合同。
  let src = contractOf(pool, ref, cid);
  if (!src || src.contract_id == null) {
    try {
      if (pool === "ledger" && !CONTRACTS.length) await loadOverview();
      else await ensurePoolContracts(pool);
    } catch (e) {}
    if (seq !== _NODE_OPEN_SEQ) return;      // 等数据期间又点了别的合同 → 这次作废
    src = contractOf(pool, ref, cid);
    list = visibleNodes(NODE_CTX[nodeCtxKey(pool, ref)] || []);
  }
  const poolCn = poolName(pool);
  if (pop.dataset.nodeRef && String(pop.dataset.nodeRef) !== String(ref)) {
    pop.dataset.openRow = "";          // 换了合同：别把上一家的展开状态带过来
  }
  pop.dataset.nodePool = pool;
  pop.dataset.nodeCid = cid;
  pop.dataset.nodeRef = ref;
  pop.innerHTML = `<div class="cq-pop-head nd-head">`
    + `<div class="nd-line1"><span class="nd-cid">${esc(contractLabel(cid))}</span>`
    + `<span class="nd-pool">${poolCn}</span>`
    + `<button type="button" class="nd-locate" data-node-locate="1" title="关掉抽屉，回台账定位到这一行">在台账中定位</button>`
    + `<button type="button" class="cq-pop-x nd-x" data-node-close aria-label="关闭">×</button></div>`
    + `<div class="nd-name" title="${esc(src.name || cid)}">${esc(src.name || cid)}</div></div>`
    + nodeSumHtml(list, src)
    + `<div class="node-dates" data-node-dates>${nodeDatesHtml(list, src, null)}</div>`
    + `<div class="node-list"></div>`
    + `<div class="node-add-wrap">`
    + `<button type="button" class="btn mini" data-node-addopen="1">+ 添加节点</button>`
    + `<div class="node-add" hidden>`
    + `<div class="node-edit-grid">`
    + nodeNameFieldHtml("data-n", "", nodeTakenKinds(list))
    + `<label>金额（人民币）<input data-n="amount" placeholder="0.00" inputmode="decimal"></label>`
    + `<label>时间<span class="dt-wrap"><input data-n="due_date" type="date"></span></label>`
    + `<label>开票次数<input value="1" disabled title="一个节点＝一笔开票，固定为 1"></label>`
    + `</div>`
    + `<div class="node-btnrow"><button type="button" class="btn mini primary" data-node-add="1">保存节点</button>`
    + `<button type="button" class="btn mini" data-node-addcancel="1">取消</button>`
    + `<span class="muted" data-node-addtip>都可以留空，保存后再点「改」补</span></div></div></div>`;

  // 先渲染（明细可能还没到），拿到收款明细后只刷内容区，不重建按钮（否则点击会失效）
  renderNodeList(pop, list);
  // 2026-11-25：必须 force=true（按内部 ref 重新拉）—— 原来走缓存，删掉带收款的节点后
  // 缓存里还留着那笔，抽屉里节点已经空了「最近收款」却显示刚删掉的日期（实测踩到）。
  // 明细是"已收"的唯一真源，前端缓存只用于两次打开之间，打开时必须跟服务器对齐。
  loadNodePays(cid, true, (pop && pop.dataset.nodeRef) || "").then(function () {
    if (pop.hidden || seq !== _NODE_OPEN_SEQ) return;
    const dates = pop.querySelector("[data-node-dates]");
    if (dates) dates.textContent = nodeDatesHtml(list, src, NODE_PAYS[cid] || {});
    // 这里不再回传 n.paid_amount：那是打开抽屉那一瞬间的快照，收款变动后会把刚更新的
    // 已收又盖回旧值（2026-11-25 实测：明细已 123.45、节点行仍 0.00）。
    visibleNodes(list).forEach(function (n) {
      refreshNodeAfterPay(pool, cid, n.node_id, null);
    });
  });
  // 2026-11-10 用户口径：片区经理/项目负责人（只读）节点**只能看** ——
  // 弹窗里所有写控件直接摘掉（CSS 的 no-write 只覆盖到部分按钮，实测"改/删/已收款"仍在）。
  if (window.CAN_WRITE === false) {
    pop.querySelectorAll("button").forEach(function (b) {
      // 定位不是写操作，只读身份也要留着（他们更需要知道这份合同在列表哪一行）
      if (!b.hasAttribute("data-node-close") && !b.hasAttribute("data-node-locate")) b.remove();
    });
    pop.querySelectorAll("input,select,textarea").forEach(function (el) { el.disabled = true; });
    // 按钮都摘掉后底部「＋添加节点」区会剩一条空框，一并去掉（2026-11-18）
    const addWrap = pop.querySelector(".node-add-wrap");
    if (addWrap) addWrap.remove();
    const tipRO = document.createElement("div");
    tipRO.className = "muted";
    tipRO.style.marginTop = "8px";
    tipRO.textContent = "当前身份为只读：只能查看节点。节点有问题可以点「反馈问题」，消息会发给经营部。";
    pop.appendChild(tipRO);
    // 2026-11-10：节点弹窗里不再放"反馈"入口 —— 统一走顶栏「发通知」
  }
  // 2026-11-18：改抽屉后不再按按钮坐标定位（原来的算法在靠右的合同上会把面板推到屏幕外）
  pop.style.top = "";
  pop.style.left = "";
  nodeDrawerOpen();
  btn.classList.add("on");
  pop.querySelector("[data-node-close]").addEventListener("click", closeNodePop);
  // 2026-11-28：「在台账中定位」—— 从通知直达抽屉时，关掉后总得知道这份合同在列表里的哪一行
  const _locBtn = pop.querySelector("[data-node-locate]");
  if (_locBtn) _locBtn.addEventListener("click", function (e) {
    e.preventDefault();
    e.stopPropagation();
    locateContractRow(pool, cid, ref);
  });
  bindNodeCrud(pop, pool, cid, btn, ref);
}

/* 节点合计 vs 合同额（2026-10-30）：不一致只提示，不拦。
 * 用户口径：实际项目到账金额与批次都不确定，合计对不上是常态。 */
/* 合同级的两个日期（2026-11-18 用户口径）：
 * 「最近开票」＝该项目所有节点里最晚的应付/开票日；「最近收款」＝所有收款记录里最晚的到账日。
 * 不是单看某一个节点 —— 用户明确说"是项目里所有节点取比对"。 */
function nodeDatesHtml(list, src, paysMap) {
  const dues = (list || []).map(function (n) { return String(n.due_date || "").trim(); })
    .filter(Boolean).sort();
  let paid = [];
  if (paysMap) {
    Object.keys(paysMap).forEach(function (k) {
      (paysMap[k] || []).forEach(function (p) {
        const d = String((p && p.paid_date) || "").trim();
        if (d) paid.push(d);
      });
    });
    paid.sort();
  }
  const d = dues.length ? dues[dues.length - 1] : "—";
  const p = paid.length ? paid[paid.length - 1] : "—";
  const lines = [`最近开票 ${d} · 最近收款 ${p}`];
  const total = Number((src || {}).amount || 0);
  const plan = (list || []).reduce(function (a, n) {
    return a + (n.is_retention ? 0 : Number(n.amount || 0));
  }, 0);
  if (plan > 0 && total > 0) {
    // 2026-11-25：节点只是「在合同额基础上加减」的增量，不再和合同额比差额
    // （导入汇总节点已隐藏，拿明细合计去减合同额必然会差一大截，那个红字只会误导）。
    lines.unshift(`节点合计 ${fmtY(plan)}`);
  }
  return lines.join("\n");
}

function nodeSumHtml(list, src) {
  const total = Number((src || {}).amount || 0);
  // 2026-11-18 用户实报「前端只显示 5 元、差 475,664.34」：
  // 原来已收是按**当前可见列表**累加的，一旦汇总节点被过滤掉，475,669.34 就不在列表里，
  // 于是"已收"只剩手动那几笔。现在直接取后端算好的合同已收（导入侧 + 手动节点合计），
  // 与台账列表、驾驶舱同一口径；后端没有该值时再回落到按节点累加。
  const _backendPaid = Number((src || {}).paid_amount);
  const got = Number.isFinite(_backendPaid)
    ? _backendPaid
    : (list || []).reduce((a, n) => a + Number(n.paid_amount || 0), 0);
  const plan = (list || []).reduce((a, n) => a + (n.is_retention ? 0 : Number(n.amount || 0)), 0);
  // 2026-11-18 P2：改成三栏数字（合同额 / 已收 / 差额），与设计稿一致。
  // 原来是一行长句「已收 X / 合同额 Y · 超收 Z（节点合计…）」，读起来像报错信息。
  const diff = total > 0 ? got - total : 0;
  let diffTxt = "—", diffCls = "";
  if (total > 0) {
    if (diff === 0) diffTxt = "已收满";
    else if (diff > 0) { diffTxt = `超收 ${fmtY(diff)}`; diffCls = "ok"; }
    else { diffTxt = `${fmtY(-diff)}`; diffCls = "bad"; }
  }
  return `<div class="node-sum">`
    + `<div class="ns"><span class="k">合同额（人民币）</span><span class="v">${fmtY(total)}</span></div>`
    + `<div class="ns"><span class="k">已收（人民币）</span><span class="v">${fmtY(got)}</span></div>`
    + `<div class="ns"><span class="k">差额（人民币）</span><span class="v ${diffCls}">${diffTxt}</span></div>`
    + `</div>`;
}

/* 日期框统一形态（2026-11-30 用户口径，第二轮）
 * 要求：空值时**聚焦与非聚焦都只显示浅色的「年/月/日」**，不要浏览器原生的 yyyy/mm/日 骨架。
 *
 * 做法（为什么不是纯 CSS）：`input[type=date]` 不支持 placeholder，它的 yyyy/mm/日 是分段编辑器
 * 画出来的，`:placeholder-shown` 对它无效，CSS 也判断不出「有没有值」。所以这里：
 *   ① 原生 date 输入**保留**（取值、弹日历、change 事件都靠它），把它的文字整段刷成透明、
 *      并 `pointer-events:none`（不再接鼠标，避免"点进去分段编辑但字看不见"）；
 *   ② 上面盖一层透明按钮 `.dt-face`：空值显示浅色「年/月/日」，有值显示深色日期，
 *      点击调 `showPicker()` 弹原生日期选择器；
 *   ③ 有值时右侧出现 `×` 清空（原生框被盖住后按 Delete 清不掉，不给 × 就没法改回空）。
 *
 * 代价（已与用户确认可接受）：日期变成**只能点选、不能手打**。样式见 styles.css 的 `.dt-wrap` 段。
 * 幂等：同一个 wrap 只绑一次；重复调用安全（每次增删改都会重新调）。 */
/* ============================================================================
 * 日期弹层（2026-12-02 用户口径：**所有日期控件都禁用滚轮**）
 *
 * 为什么要自己画：
 *   ① 输入框上滚一下滚轮，Chrome 会把 date 的值改掉 —— 手一抖日期就变了，
 *      用户没注意点保存，存下去就是错数据。这一层可以用 capture 阶段的 wheel 拦住。
 *   ② 原生日历面板里滚轮会翻月份，而原生面板是**浏览器 UI**：不在 DOM 里、
 *      事件不冒泡、CSS 也够不着，没有任何办法禁掉。唯一出路是不用 showPicker()。
 *
 * 形态按用户描述：右上角 ↑（上一月）/ ↓（下一月），点顶部「2026年12月」展开年月总览，
 * 底部保留「清除 / 今天」。面板内滚轮一律 preventDefault（既不翻月也不滚页面）。
 * 选完只写 `input.value`（yyyy-mm-dd 不变）+ 派发 input/change，所有既有保存逻辑不用动。
 * ========================================================================== */

/* ① 兜底：任何 input[type=date] 上的滚轮都不许改值。
 * 用 capture 阶段，连没走过 bindDatePlaceholder 的日期框也覆盖。 */
document.addEventListener("wheel", function (e) {
  const t = e.target;
  if (t && t.matches && t.matches('input[type="date"]')) {
    e.preventDefault();
  }
}, { passive: false, capture: true });

let _dtpEl = null;
let _dtpInp = null;

function _dtpClose() {
  if (_dtpEl) { try { _dtpEl.remove(); } catch (e) {} }
  _dtpEl = null;
  _dtpInp = null;
  document.removeEventListener("mousedown", _dtpOutside, true);
  document.removeEventListener("keydown", _dtpKey, true);
  window.removeEventListener("resize", _dtpClose);
  window.removeEventListener("scroll", _dtpClose, true);
}

function _dtpOutside(e) {
  if (_dtpEl && !_dtpEl.contains(e.target)) _dtpClose();
}

function _dtpKey(e) {
  if (e.key === "Escape") { e.stopPropagation(); _dtpClose(); }
}

function _dtpISO(y, m, d) {                 // m: 1-12
  const p2 = n => (n < 10 ? "0" + n : "" + n);
  return y + "-" + p2(m) + "-" + p2(d);
}

function openDatePanel(inp, face, sync) {
  if (_dtpInp === inp && _dtpEl) { _dtpClose(); return; }   // 再点一次＝收起
  _dtpClose();

  const today = new Date();
  let by = today.getFullYear(), bm = today.getMonth(), bd = today.getDate();
  const raw = String(inp.value || "").slice(0, 10);
  const mt = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
  if (mt) {
    const y = +mt[1], m = +mt[2], d = +mt[3];
    const probe = new Date(y, m - 1, d);      // 校验 2026-02-31 这类非法日期
    if (!isNaN(probe.getTime()) && probe.getMonth() === m - 1) { by = y; bm = m - 1; bd = d; }
  }

  const view = { y: by, m: bm };              // m: 0-11
  let mode = "day";

  const el = document.createElement("div");
  el.className = "dt-panel";
  el.setAttribute("role", "dialog");
  el.setAttribute("aria-label", "选择日期");
  el.addEventListener("wheel", function (e) {   // 面板内滚轮：什么也不做
    e.preventDefault();
    e.stopPropagation();
  }, { passive: false });
  el.addEventListener("mousedown", e => e.stopPropagation());
  el.addEventListener("click", e => e.stopPropagation());

  function commit(y, m, d) {                  // m: 1-12
    inp.value = _dtpISO(y, m, d);
    try { sync(); } catch (e) {}
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
    _dtpClose();
  }

  function head() {
    const label = (mode === "day")
      ? (view.y + "年" + (view.m + 1) + "月")
      : (view.y + "年");
    return '<div class="dtp-head">'
      + '<button type="button" class="dtp-title" data-dtp="title">' + label + '</button>'
      + '<span class="dtp-nav">'
      + '<button type="button" data-dtp="prev" aria-label="上一月" title="上一月">↑</button>'
      + '<button type="button" data-dtp="next" aria-label="下一月" title="下一月">↓</button>'
      + '</span></div>';
  }

  function dayGrid() {
    const startDow = new Date(view.y, view.m, 1).getDay();      // 0=周日
    const dim = new Date(view.y, view.m + 1, 0).getDate();
    const prevDim = new Date(view.y, view.m, 0).getDate();
    const sel = String(inp.value || "").slice(0, 10);
    const tISO = _dtpISO(today.getFullYear(), today.getMonth() + 1, today.getDate());
    let cells = "";
    for (let i = 0; i < 42; i++) {
      const off = i - startDow;
      let y = view.y, m = view.m + 1, d, out = false;
      if (off < 0) {
        d = prevDim + off + 1; m = view.m; if (m < 1) { m = 12; y--; } out = true;
      } else if (off >= dim) {
        d = off - dim + 1; m = view.m + 2; if (m > 12) { m = 1; y++; } out = true;
      } else {
        d = off + 1;
      }
      const iso = _dtpISO(y, m, d);
      const cls = ["dtp-d", out ? "out" : "", iso === sel ? "sel" : "",
                   iso === tISO ? "today" : ""].filter(Boolean).join(" ");
      cells += '<button type="button" class="' + cls + '" data-dtp="d" data-iso="' + iso + '">' + d + '</button>';
    }
    return '<div class="dtp-week"><span>日</span><span>一</span><span>二</span><span>三</span>'
      + '<span>四</span><span>五</span><span>六</span></div>'
      + '<div class="dtp-grid">' + cells + '</div>';
  }

  function monthGrid() {
    let html = "";
    for (let i = 1; i <= 12; i++) {
      html += '<button type="button" class="' + (i === view.m + 1 ? "sel" : "")
        + '" data-dtp="m" data-m="' + i + '">' + i + ' 月</button>';
    }
    return '<div class="dtp-months">' + html + '</div>';
  }

  function foot() {
    return '<div class="dtp-foot">'
      + '<button type="button" data-dtp="clear">清除</button>'
      + '<button type="button" data-dtp="today">今天</button>'
      + '</div>';
  }

  function place() {
    const r = face.getBoundingClientRect();
    const w = el.offsetWidth || 276;
    const h = el.offsetHeight || 330;
    let left = r.left;
    let top = r.bottom + 6;
    if (left + w > window.innerWidth - 8) left = Math.max(8, window.innerWidth - w - 8);
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    el.style.left = Math.round(left) + "px";
    el.style.top = Math.round(top) + "px";
  }

  function render() {
    if (!inp.isConnected) { _dtpClose(); return; }
    el.innerHTML = head() + (mode === "day" ? dayGrid() + foot() : monthGrid());
    place();
  }

  el.addEventListener("click", function (e) {
    const b = e.target.closest ? e.target.closest("[data-dtp]") : null;
    if (!b) return;
    const act = b.dataset.dtp;
    if (act === "prev" || act === "next") {
      const step = act === "prev" ? -1 : 1;
      if (mode === "day") {
        view.m += step;
        if (view.m < 0) { view.m = 11; view.y--; }
        if (view.m > 11) { view.m = 0; view.y++; }
      } else {
        view.y += step;
      }
      render();
    } else if (act === "title") {
      mode = (mode === "day") ? "month" : "day";
      render();
    } else if (act === "d") {
      const p = String(b.dataset.iso || "").split("-").map(Number);
      if (p.length === 3) commit(p[0], p[1], p[2]);
    } else if (act === "m") {
      view.m = Number(b.dataset.m) - 1;
      mode = "day";
      render();
    } else if (act === "clear") {
      inp.value = "";
      try { sync(); } catch (err) {}
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      inp.dispatchEvent(new Event("change", { bubbles: true }));
      _dtpClose();
    } else if (act === "today") {
      commit(today.getFullYear(), today.getMonth() + 1, today.getDate());
    }
  });

  document.body.appendChild(el);
  render();
  _dtpEl = el;
  _dtpInp = inp;
  /* 延后一拍再挂“点外面关闭”：否则本次 face.click 冒泡到 document 会当场把自己关掉 */
  setTimeout(function () {
    if (!_dtpEl) return;
    document.addEventListener("mousedown", _dtpOutside, true);
    document.addEventListener("keydown", _dtpKey, true);
    window.addEventListener("resize", _dtpClose);
    window.addEventListener("scroll", _dtpClose, true);
  }, 0);
}

function bindDatePlaceholder(root) {
  const scope = root || document;
  scope.querySelectorAll('input[type="date"]').forEach(function (inp) {
    let wrap = inp.closest(".dt-wrap");
    if (!wrap) {
      // 模板里没预先包好的（收款表单 / 明细行内编辑）就地包一层，保证四处形态一致
      wrap = document.createElement("span");
      wrap.className = "dt-wrap";
      inp.parentNode.insertBefore(wrap, inp);
      wrap.appendChild(inp);
    }
    if (wrap.dataset.dtBound === "1") return;
    wrap.dataset.dtBound = "1";
    inp.tabIndex = -1;                       // 交给 .dt-face 接管焦点，别 Tab 到看不见的分段编辑器

    const face = document.createElement("button");
    face.type = "button";
    face.className = "dt-face";
    face.setAttribute("aria-label", "选择日期");
    if (inp.getAttribute("title")) face.title = inp.getAttribute("title");

    // 2026-12-01 用户口径（图2）：去掉「×」清空按钮 —— 它和日历图标挤在一起。
    // 清空改了两条不会占位置的路：① 原生日历弹层里本来就有「清除」；
    // ② 聚焦在这个按钮上按 Backspace/Delete 直接清空。
    wrap.appendChild(face);

    const sync = function () {
      const v = String(inp.value || "");
      face.textContent = v || "年/月/日";
      wrap.classList.toggle("dt-empty", !v);
      wrap.classList.toggle("dt-hasvalue", !!v);
    };

    face.addEventListener("click", function () {
      if (inp.disabled) return;
      // 2026-12-02：不再调 showPicker() —— 原生面板里滚轮会翻月份且拦不住（浏览器 UI），
      // 改为自绘面板 openDatePanel()，滚轮在面板内一律 preventDefault。
      openDatePanel(inp, face, sync);
    });
    // 清空：不再放「×」按钮（2026-12-01 图2），改成聚焦日期按钮时按 Backspace/Delete
    face.addEventListener("keydown", function (e) {
      if (e.key !== "Backspace" && e.key !== "Delete") return;
      e.preventDefault();
      if (inp.disabled) return;
      inp.value = "";
      sync();
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      inp.dispatchEvent(new Event("change", { bubbles: true }));
    });
    inp.addEventListener("input", sync);
    inp.addEventListener("change", sync);
    inp.addEventListener("blur", sync);
    sync();
  });
}

/* 节点 增 / 改 / 删 的交互（2026-10-30） */
/* 节点/收款发生变动后的统一联动刷新（2026-11-18）。
 * 原来只刷当前池的表格，工作台的 KPI、驾驶舱的看板都不会变 —— 用户看到的是
 * 「改了节点，别的页面数字还是旧的」。这里统一走一遍：两池表格 + 工作台概览，
 * 驾驶舱只在它当前可见时才重算（不可见时没必要拉数据）。 */
async function refreshAfterNodeChange() {
  // 2026-11-30：两池都传 keepTop —— 用户在台账里滚到最右边点「开票节点」，保存/删除完
  // 不能把横向进度条甩回最左边（否则再添一个节点又得重新拖到底）。
  try { await loadLedger(true); await loadMainPool(true); } catch (e) {}
  try { if (typeof loadOverview === "function") await loadOverview(); } catch (e) {}
  try {
    const dv = document.querySelector("#view-dashboard");
    if (dv && dv.classList.contains("active") && typeof loadDashboard === "function") await loadDashboard();
  } catch (e) {}
}
function bindNodeCrud(pop, pool, cid, trigger, ref) {
  bindDatePlaceholder(pop);   // 日期框「日期」浅色占位（2026-11-30）
  // 2026-11-18 用户实报「节点变动以后数据没有联动成功」：
  // NODE_CTX 是按**内部 id**（数字 1）存的，这里原来却用**合同编号**（CY-JL-2019-001）去查，
  // 永远取不到 → 弹层不重开，界面停在改动前的旧数字上。
  // 另外 loadLedger() 会重建整张表，传进来的 `trigger` 已是游离节点，
  // 拿它的位置去定位弹层会算到 (0,0)。改为重载后在新 DOM 里按 data-node-ref 重新找按钮。
  const reload = async () => {
    await refreshAfterNodeChange();
    const esc = (window.CSS && CSS.escape) ? CSS.escape(String(ref || "")) : String(ref || "");
    const again = document.querySelector(`.node-btn[data-node-ref="${esc}"]`);
    if (again) openNodePop(again); else if (!nodeReopenFromPop()) closeNodePop();
  };

  // 浮层里任何点击都不该冒泡到 document（否则会触发页面级的"点外面关闭"）
  pop.querySelectorAll("[data-node-edit],[data-node-del],[data-node-add],[data-node-save],[data-node-cancel]")
     .forEach(b => b.addEventListener("click", e => e.stopPropagation()));

  // 改：整行切成表单
  pop.querySelectorAll("[data-node-edit]").forEach(b => b.addEventListener("click", () => {
    const nid = b.dataset.nodeEdit;
    const n = (NODE_CTX[nodeCtxKey(pool, (pop && pop.dataset.nodeRef) || cid)] || []).find(x => x.node_id === nid);
    if (!n) return;
    const row = pop.querySelector(`[data-node-row="${CSS.escape(nid)}"]`);
    if (row) row.outerHTML = nodeEditHtml(n, NODE_CTX[nodeCtxKey(pool, (pop && pop.dataset.nodeRef) || cid)] || []);
    bindDatePlaceholder(pop);   // 编辑行是刚换上的新 DOM，日期占位要重新绑
    bindKindToggle(pop, "data-e");
    pop.querySelectorAll("[data-node-editrow] [data-e]").forEach(i => i.addEventListener("keydown", e => e.stopPropagation()));
    const save = pop.querySelector(`[data-node-save="${CSS.escape(nid)}"]`);
    const cancel = pop.querySelector(`[data-node-cancel="${CSS.escape(nid)}"]`);
    if (cancel) cancel.addEventListener("click", () => { openNodePop(trigger); });
    if (save) save.addEventListener("click", async () => {
      const box = save.closest("[data-node-editrow]");
      const v = k => { const el = box.querySelector(`[data-e="${k}"]`); return el ? el.value.trim() : ""; };
      const _k = v("ksel"), _t = v("ktext");
      const _nameChanged = (_k !== (box.dataset.initKsel || "")) || (_t !== (box.dataset.initKtext || ""));
      const desc = nodeKindJoin(_k, _t);
      const tip = box.querySelector("[data-node-etip]");
      // 2026-11-30 用户口径：节点金额不许填负数（图 7 的 -10000）。
      // 后端 node_update 本来就拒，但先在界面拦住，省一次往返、也给得出人话。
      const _amt = v("amount");
      // 2026-12-01 QA：非数字（abc / 1,2,3）先在界面拦住。原来只拦负数，
      // 「abc」会一路发到后端，回来一句 Python 异常。
      if (_amt && !/^-?\d+(\.\d+)?$/.test(String(_amt).replace(/[,，\s]/g, ""))) {
        if (tip) tip.textContent = "";
        toast("金额只能填数字", "err");
        return;
      }
      if (_amt && Number(String(_amt).replace(/[,，\s]/g, "")) < 0) {
        if (tip) tip.textContent = "";
        toast("金额不能为负数", "err");
        return;
      }
      save.disabled = true; if (tip) tip.textContent = "保存中…";
      try {
        const _payload = {
          pool: pool, contract_id: cid, ref: (pop.dataset.nodeRef || ""), node_id: nid,
          amount: v("amount"), due_date: v("due_date"),
        };
        // 名称没动就不带 desc（后端「没传 = 保持原值」），避免拼装把原名字改掉
        if (_nameChanged) _payload.desc = desc;
        const r = await api("/api/node_update", _payload);
        if (!r.ok) throw new Error(r.error || "保存失败");
        toast("已保存", "ok");
        await reload();
      } catch (e) {
        if (tip) tip.textContent = "";
        save.disabled = false;
        toast("保存失败：" + e.message, "err");
      }
    });
  }));

  // 删
  pop.querySelectorAll("[data-node-del]").forEach(b => b.addEventListener("click", async () => {
    const nid = b.dataset.nodeDel;
    const n = (NODE_CTX[nodeCtxKey(pool, (pop && pop.dataset.nodeRef) || cid)] || []).find(x => x.node_id === nid);
    const g = Number((n || {}).paid_amount || 0);
    const msg = `删除节点「${(n || {}).desc || nid}」？` + (g > 0 ? `

这一笔已收 ${fmtY(g)}，删掉后已收合计会减少。` : "");
    if (!confirm(msg)) return;
    b.disabled = true;
    try {
      const r = await api("/api/node_delete", {pool: pool, contract_id: cid, ref: (pop.dataset.nodeRef || ""), node_id: nid});
      if (!r.ok) throw new Error(r.error || "删除失败");
      applyContractSummary(pool, (pop.dataset.nodeRef || cid), cid, r.contract_summary);
      toast("已删除", "ok");
      await reload();
    } catch (e) { b.disabled = false; toast("删除失败：" + e.message, "err"); }
  }));

  // 2026-11-05：四个栏默认折叠，点「+ 添加节点」才展开
  const addOpen = pop.querySelector("[data-node-addopen]");
  const addBox = pop.querySelector(".node-add");
  bindKindToggle(addBox || pop, "data-n");
  if (addOpen && addBox) {
    addOpen.addEventListener("click", () => {
      addBox.hidden = false;
      addOpen.hidden = true;
      const first = addBox.querySelector('[data-n="ksel"]');
      if (first) first.focus();
    });
  }
  const addCancel = pop.querySelector("[data-node-addcancel]");
  if (addCancel && addBox && addOpen) {
    addCancel.addEventListener("click", () => {
      addBox.hidden = true;
      addOpen.hidden = false;
    });
  }

  // 增
  const addBtn = pop.querySelector("[data-node-add]");
  if (addBtn) addBtn.addEventListener("click", async () => {
    const box = addBtn.closest(".node-add");
    const val = k => { const el = box.querySelector(`[data-n="${k}"]`); return el ? el.value.trim() : ""; };
    const tip = box.querySelector("[data-node-addtip]");
    const desc = nodeKindJoin(val("ksel"), val("ktext")), amount = val("amount"), due = val("due_date");
    // 2026-11-12 口径「保存节点不再自动记为已收」：新节点一律未收款，
    // 收款只能点「新增收款」记明细（2026-11-13 清理时发现这里还在传 paid_amount=amount，
    // 表格上没有「已收」输入框 → 每个新节点都被记成已收，且明细表里一条记录都没有）。
    if (!desc) { toast("请填节点名称", "err"); return; }
    if (!amount) { toast("请填金额", "err"); return; }
    // 2026-11-30 用户口径：金额不许填负数。原来只有「修改节点」后端拦，
    // **新增**这条路没拦 —— 图 6/7 那个 -11,000 的进度款就是这么进来的。
    if (!/^-?\d+(\.\d+)?$/.test(String(amount).replace(/[,，\s]/g, ""))) {
      toast("金额只能填数字", "err"); return;
    }
    if (Number(String(amount).replace(/[,，\s]/g, "")) < 0) { toast("金额不能为负数", "err"); return; }
    addBtn.disabled = true; if (tip) tip.textContent = "添加中…";
    try {
      const r = await api("/api/receivables", {
        pool: pool, contract_id: cid, desc: desc, amount: amount,
        due_date: due,
      });
      if (!r.ok) throw new Error(r.error || "添加失败");
      toast("已添加节点；到账后点「新增收款」记一笔", "ok");
      await reload();
    } catch (e) {
      if (tip) tip.textContent = "";
      addBtn.disabled = false;
      toast("添加失败：" + e.message, "err");
    }
  });
}
/* 新增收款：节点置已收款 → 合同「未收/未付」联动 → 刷新两池与态势，并重开这家的菜单
 * （一份合同常有多笔节点，连着点几下比每次都重新点开表格省事）。 */
/* 新增收款（2026-11-12 改版）
 * 点一次不是"确认整个节点"，而是展开内联表单填金额+日期；
 * 每提交一次＝新增一条收款记录，合同已收随之更新。 */
function confirmNodePay(btn) {
  const nid = btn.dataset.nodePay;
  const item = btn.closest(".node-item");
  const body = item && item.querySelector(".node-body");
  if (!body) return;
  const old = body.querySelector("[data-pay-form]");
  if (old) {
    const a = old.querySelector('[data-pf="amount"]');
    if (a) a.focus();
    return;
  }
  // 2026-11-19：输入行放在 node-body 里、横跨左右两栏。
  // 原来塞进左栏的收款记录里，宽度不够，确定/取消被挤成两行。
  const ops = body.querySelector(".np-ops");
  if (ops) ops.insertAdjacentHTML("beforebegin", payFormHtml(nid));
  else body.insertAdjacentHTML("beforeend", payFormHtml(nid));
  bindDatePlaceholder(body);   // 收款表单里的日期框也统一成「年/月/日」形态（2026-11-30）
  const a = body.querySelector('[data-pay-form] [data-pf="amount"]');
  if (a) a.focus();
}

async function submitNodePay(btn) {
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const cid = (pop && pop.dataset.nodeCid) || "";
  const nid = btn.dataset.payOk;
  const form = btn.closest("[data-pay-form]");
  if (!form) return;
  const amtEl = form.querySelector('[data-pf="amount"]');
  const dtEl = form.querySelector('[data-pf="date"]');
  const tip = form.querySelector("[data-pf-tip]");
  const amt = (amtEl.value || "").trim();
  if (!amt) { tip.textContent = "请填写到账金额"; amtEl.focus(); return; }
  // 2026-11-19 验收发现：负数金额后端是允许的（红冲/退款），但界面上原来**没有任何提示**，
  // 输 -5 就把合同已收直接扣掉了。后端注释写的是"前端已确认"，前端这层确认一直没做。
  if (Number(amt) < 0 && !confirm("你填的是负数（" + amt + "）。\n\n这会把该合同的已收金额**减少**，用于红冲/退款。\n确定要这样做吗？")) {
    return;
  }
  btn.disabled = true;
  tip.textContent = "提交中…";
  try {
    const r = await api("/api/node_payment_add", {
      pool: pool, contract_id: cid, ref: (pop.dataset.nodeRef || ""), node_id: nid, amount: amt,
      paid_date: (dtEl.value || "").trim(),
    });
    if (!r.ok) throw new Error(r.error || "登记失败");
    NODE_PAYS[cid] = NODE_PAYS[cid] || {};
    NODE_PAYS[cid][nid] = r.payments || [];
    // 2026-11-25：服务端已算好合同四列，先原子写回再重绘 —— 不再先画旧快照等全量刷新
    applyContractSummary(pool, (pop.dataset.nodeRef || cid), cid, r.contract_summary);
    refreshNodeAfterPay(pool, cid, nid, r.paid_amount);
    afterPaymentSaved(pool, cid);
    toast("已登记收款 " + fmtY(Number(amt)), "ok");
  } catch (e) {
    tip.textContent = e.message;
    btn.disabled = false;
  }
}

async function deleteNodePay(btn) {
  const pid = btn.dataset.payDel;
  const item = btn.closest(".node-item");
  const nid = item ? item.dataset.nodeRow : "";
  if (!pid || !nid) return;
  // 2026-11-14：期初那笔要给**具体后果**，不能只问"删不删"。
  // 它不是你录的，是导入时源表的回款汇总；删掉就是把这笔已收抹掉。
  const popover = nodePop();
  const contractId = (popover && popover.dataset.nodeCid) || "";
  const payRecord = (((NODE_PAYS[contractId] || {})[nid]) || [])
    .find(function (p) { return String(p.id) === String(pid); }) || {};
  const amountText = fmtY(Number(payRecord.amount || 0));
  const message = isOpeningPay(payRecord)
    ? "这是「期初」已收 —— 导入时源表的回款汇总，不是你自己录的。\n\n"
      + "删掉后，该合同已收会减少 " + amountText + " 元，且无法恢复（源表数字不会自动补回来）。\n\n确定删除？"
    : "删除这条收款记录？\n合同已收金额会同步减少 " + amountText + " 元。";
  if (!confirm(message)) return;
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const cid = (pop && pop.dataset.nodeCid) || "";
  try {
    const r = await api("/api/node_payment_del", { payment_id: Number(pid), pool: pool });
    if (!r.ok) throw new Error(r.error || "删除失败");
    NODE_PAYS[cid] = NODE_PAYS[cid] || {};
    NODE_PAYS[cid][nid] = r.payments || [];
    applyContractSummary(pool, (pop.dataset.nodeRef || cid), cid, r.contract_summary);
    refreshNodeAfterPay(pool, cid, nid, r.paid_amount);
    afterPaymentSaved(pool, cid);
    toast("已删除这条收款", "ok");
  } catch (e) {
    toast("删除失败：" + e.message, "err");
  }
}

async function editNodePay(btn) {
  // 2026-11-19：改成行内编辑（原来用系统 prompt，只能改金额、不能改日期）。
  const pid = btn.dataset.payEdit;
  const row = btn.closest(".pay-row");
  const item = btn.closest(".node-item");
  const nid = item && item.dataset.nodeRow;
  if (!pid || !nid || !row) return;
  const pop = nodePop();
  const cid = (pop && pop.dataset.nodeCid) || "";
  const cur = (NODE_PAYS[cid] || {})[nid] || [];
  const one = cur.find(function (p) { return String(p.id) === String(pid); }) || {};
  const isOpening = String(one.created_by || "") === "import"
    || String(one.note || "").indexOf("期初") === 0;
  // 期初是导入时源表的回款汇总，改它等于改合同已收的大头（实测能把 47 万改成 350），必须确认。
  if (isOpening && !confirm("这条是导入时的「期初」回款汇总，改它会让合同已收大幅变化。\n\n确定要改吗？")) return;
  row.classList.add("pay-row-edit");
  row.innerHTML = `<input class="pe-amt" inputmode="decimal" value="${esc(String(one.amount || ""))}"`
    + ` title="到账金额（人民币）"><input class="pe-date" type="date" value="${esc(String(one.paid_date || ""))}"`
    + ` title="${isOpening ? "期初回款没有逐笔日期，可留空" : "到账日"}">`
    + `<button type="button" class="btn mini primary" data-pay-save="${esc(String(pid))}">保存</button>`
    + `<button type="button" class="pay-op" data-payedit-cancel="1">取消</button>`;
  bindDatePlaceholder(row);   // 明细行内编辑的到账日同样统一（2026-11-30）
  const a = row.querySelector(".pe-amt");
  if (a) { a.focus(); a.select(); }
}

/* 保存某笔收款的修改（2026-11-19）。日期允许留空：导入的期初回款本来就没有逐笔日期。 */
async function saveNodePayEdit(btn) {
  const pid = btn.dataset.paySave;
  const row = btn.closest(".pay-row");
  const item = btn.closest(".node-item");
  const nid = item && item.dataset.nodeRow;
  if (!pid || !nid || !row) return;
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const cid = (pop && pop.dataset.nodeCid) || "";
  const amt = String((row.querySelector(".pe-amt") || {}).value || "").trim();
  const dt = String((row.querySelector(".pe-date") || {}).value || "").trim();
  if (!amt) { toast("金额不能为空", "err"); return; }
  btn.disabled = true;
  try {
    const payload = { payment_id: Number(pid), amount: amt, pool: pool };
    // 日期留空就别传：后端收到空串会当成"无法识别"直接拒绝，
    // 而导入的期初回款本来就没有逐笔日期（2026-11-19 实测踩到）。
    if (dt) payload.paid_date = dt;
    const r = await api("/api/node_payment_edit", payload);
    if (!r || !r.ok) throw new Error((r && r.error) || "修改失败");
    NODE_PAYS[cid] = NODE_PAYS[cid] || {};
    NODE_PAYS[cid][nid] = r.payments || [];
    applyContractSummary(pool, (pop.dataset.nodeRef || cid), cid, r.contract_summary);
    refreshNodeAfterPay(pool, cid, nid, r.paid_amount);
    afterPaymentSaved(pool, cid);
    toast("已修改这条收款", "ok");
  } catch (e) {
    btn.disabled = false;
    toast("修改失败：" + e.message, "err");
  }
}
/* 节点收款凭证：上传 / 删除（2026-10-22）。都按**节点浮层当前所在池**发起。 */
async function nodeAttachUpload(n, btn) {
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const tip = pop && pop.querySelector("[data-node-atip]");
  // 2026-10-27：节点对象里不一定带 contract_id（浮层把它放在 dataset 上）——
  // 不兜底就会报「缺少合同编号或节点编号」。
  const cidForUpload = String((n && n.contract_id) || (pop && pop.dataset.nodeCid) || "");
  const nidForUpload = String((n && n.node_id) || "");
  if (!cidForUpload || !nidForUpload) {
    toast("这条节点缺少合同编号/节点编号，无法上传（请刷新页面后重试）", "err");
    return;
  }
  const picks = await readPdfPicks();
  if (!picks.length) return;
  const okN = [], failN = [];
  if (btn) btn.disabled = true;
  for (let k = 0; k < picks.length; k++) {
    const p = picks[k];
    if (tip) tip.textContent = `上传中 ${k + 1}/${picks.length}…`;
    try {
      const r = await api("/api/node_attachment_upload", {
        contract_id: cidForUpload, node_id: nidForUpload,
        file_name: p.name, file_b64: p.b64, pool: pool,
      });
      if (!r.ok) throw new Error(r.error || "上传失败");
      okN.push(r.file_name);
      // 立即把服务端回传的完整文件名列表写回本地节点对象 —— 「凭证（N）」当场就变成 N，
      // 不依赖随后的整池重载（重载失败/慢时也能看见）。旧版后端不回 files 时按本地追加兜底。
      const files = (r.files && r.files.length) ? r.files
        : nodeAttList(n).concat([r.file_name || p.name]);
      n.paid_attachment = files.join(";");
      // 立即局部刷新这一行的凭证区（不等整池重载）
      nodeAttPatchRow(n);
    } catch (e) {
      // 2026-10-22：404 = 后端还是旧进程（server.py 改过需重启），提示说清楚免得误判
      const msg = /HTTP 40[34]/.test(e.message)
        ? "服务端还是旧版本：请关掉启动窗口后重新双击「启动合同管理系统.bat」"
        : e.message;
      failN.push(p.name + "（" + msg + "）");
      if (/HTTP 40[34]/.test(e.message)) break;      // 后端没这个接口，剩下的也不必试
    }
  }
  if (tip) tip.textContent = "";
  if (okN.length) toast("已上传收款凭证 " + okN.length + " 个：" + okN.join("、"), "ok");
  if (failN.length) toast("上传失败：" + failN.join("；"), "err");
  await refreshNodePop(n);
}
/* 局部刷新浮层里某一行节点的凭证区（上传/删除后立即生效，不等整池重载）。 */
function nodeAttPatchRow(n) {
  const pop = nodePop();
  if (!pop || !n) return false;
  const row = pop.querySelector(`.node-item[data-node-row="${(window.CSS && CSS.escape) ? CSS.escape(String(n.node_id)) : n.node_id}"]`);
  if (!row) return false;
  const html = nodeAttHtml(n);
  const old = row.querySelector(".node-atts");
  if (old) {
    if (html) old.outerHTML = html;
    else old.remove();                       // 凭证删光了 → 整块收掉，别留一个空框
    return true;
  }
  if (!html) return true;
  /* 2026-12-07 用户口径（截图）：上传后先跑到**卡片右下角**冒一下、约 1 秒后才"闪"回左列。
   * 根因：整页渲染时 `.node-atts` 是「上传PDF文件」那一行之后的兄弟节点（在 .node-col.node-inv 里），
   * 而这里原来 append 到整个 .node-item 末尾 = 跑到两列容器的下面。
   * 现在按整页渲染的同一个锚点插入，patch 与随后的 refreshNodePop 位置一致，不会再跳。 */
  const inv = row.querySelector(".node-col.node-inv");
  const upBtn = row.querySelector("[data-node-attup]");
  const upLine = upBtn ? upBtn.closest(".node-line") : null;
  if (upLine && inv && upLine.parentElement === inv) upLine.insertAdjacentHTML("afterend", html);
  else if (inv) inv.insertAdjacentHTML("beforeend", html);
  else row.insertAdjacentHTML("beforeend", html);
  return true;
}
/* 删除单个凭证：两段式（点 × → 变「确认」，4 秒内再点才真删）。 */
async function nodeAttachDelete(n, name, btn) {
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "确认";
    btn.classList.add("danger-on");
    setTimeout(() => {
      if (btn.isConnected) {
        btn.dataset.armed = ""; btn.textContent = "×"; btn.classList.remove("danger-on");
      }
    }, 4000);
    return;
  }
  btn.disabled = true;
  // 2026-11-11 修：审计删除报「缺少合同编号或节点编号」。
  // 节点对象里不一定带 contract_id（浮层把它存在 dataset 上）—— 上传那边 10-27 就兜过，
  // 删除这里漏了，导致点 × 永远删不掉。两边必须用同一套兜底。
  const cid = String((n && n.contract_id) || (pop && pop.dataset.nodeCid) || "");
  const nid = String((n && n.node_id) || "");
  if (!cid || !nid) {
    btn.disabled = false; btn.dataset.armed = ""; btn.textContent = "×";
    btn.classList.remove("danger-on");
    toast("这条节点缺少合同编号/节点编号，无法删除（请刷新页面后重试）", "err");
    return;
  }
  try {
    const r = await api("/api/node_attachment_delete", {
      contract_id: cid, node_id: nid, file_name: name, pool: pool,
    });
    if (!r.ok) throw new Error(r.error || "删除失败");
    // 2026-11-18：云端文件删不掉时后端会在 warn 里说明，必须照实弹出来 ——
    // 否则用户以为删干净了，实际对象还留在桶里继续占用空间。
    if (r.warn) toast("凭证已从台账移除，但云端文件未删除：" + name, "err");
    else toast("凭证已删除：" + name, "ok");
    // 立即局部更新该行（不等整池重载）
    n.paid_attachment = (r.files || []).join(";");
    nodeAttPatchRow(n);
    await refreshNodePop(n);
  } catch (e) {
    btn.disabled = false; btn.dataset.armed = ""; btn.textContent = "×";
    btn.classList.remove("danger-on");
    toast(e.message, "err");
  }
}
/* 凭证变更后重载该池并重开同一个合同节点的浮层（数据在 NODE_CTX / POOL_CONTRACTS 里）。
 * 2026-10-22：优先用传入的节点 n 定位（重载后 DOM 已重建，旧引用不可靠）。 */
async function refreshNodePop(n) {
  const pop = nodePop();
  const pool = (pop && pop.dataset.nodePool) || "ledger";
  const cid = (pop && pop.dataset.nodeCid) || (n && n.contract_id) || "";
  await refreshAfterNodeChange();
  const ref = (n && n.ref) || (pop && pop.dataset.nodeRef) || cid;
  const esc = (window.CSS && CSS.escape) ? CSS.escape(String(ref)) : String(ref);
  const again = document.querySelector(`.node-btn[data-node-ref="${esc}"]`);
  if (again) openNodePop(again); else if (!nodeReopenFromPop()) closeNodePop();
}
/* 从浮层里某条 DOM 反找他对应的节点对象（节点列表已按 visibleNodes 过滤，按 node_id 精确匹配）。 */
function nodeOfRowEl(el) {
  const pop = nodePop();
  if (!pop) return null;
  const pool = pop.dataset.nodePool || "ledger";
  const cid = pop.dataset.nodeCid || "";
  const row = el.closest(".node-item");
  const nid = row && row.dataset.nodeRow;
  const list = NODE_CTX[nodeCtxKey(pool, (pop && pop.dataset.nodeRef) || cid)] || [];
  return list.find(x => String(x.node_id) === String(nid)) || null;
}
document.addEventListener("click", (e) => {
  // 2026-11-18：点击后 DOM 被重建时（例如「取消」会立刻重渲染抽屉），
  // e.target 已经脱离文档，下面的 pop.contains 判定会把它当成"点在外面"而误关抽屉。
  // 实测：点取消编辑 → 抽屉直接空掉。已脱离的节点一律不处理。
  if (e.target && e.target.isConnected === false) return;
  const pay = e.target.closest && e.target.closest("[data-node-pay]");
  if (pay) { confirmNodePay(pay); return; }
  // 收款明细的增删改（2026-11-12）
  const payOk = e.target.closest && e.target.closest("[data-pay-ok]");
  if (payOk) { submitNodePay(payOk); return; }
  const payCancel = e.target.closest && e.target.closest("[data-pay-cancel]");
  if (payCancel) {
    const f = payCancel.closest("[data-pay-form]");
    if (f) f.remove();
    return;
  }
  const payDel = e.target.closest && e.target.closest("[data-pay-del]");
  if (payDel) { deleteNodePay(payDel); return; }
  const payEdit = e.target.closest && e.target.closest("[data-pay-edit]");
  if (payEdit) { editNodePay(payEdit); return; }
  const paySave = e.target.closest && e.target.closest("[data-pay-save]");
  if (paySave) { saveNodePayEdit(paySave); return; }
  const payEditCancel = e.target.closest && e.target.closest("[data-payedit-cancel]");
  if (payEditCancel) {
    const it = payEditCancel.closest(".node-item");
    const pop2 = nodePop();
    const nid2 = it && it.dataset.nodeRow;
    const pool2 = (pop2 && pop2.dataset.nodePool) || "ledger";
    const cid2 = (pop2 && pop2.dataset.nodeCid) || "";
    const n2 = (NODE_CTX[nodeCtxKey(pool2, (pop2 && pop2.dataset.nodeRef) || cid2)] || [])
      .find(function (x) { return String(x.node_id) === String(nid2); });
    if (n2) refreshNodeAfterPay(pool2, cid2, nid2, n2.paid_amount);
    return;
  }
  const up = e.target.closest && e.target.closest("[data-node-attup]");
  if (up) {
    const n = nodeOfRowEl(up);
    if (n) nodeAttachUpload(n, up);
    return;
  }
  const del = e.target.closest && e.target.closest("[data-node-attdel]");
  if (del) {
    const n = nodeOfRowEl(del);
    if (!n) return;
    const atts = nodeAttList(n);
    const nm = atts[Number(del.dataset.nodeAttdel)];
    if (nm) nodeAttachDelete(n, nm, del);
    return;
  }
  const b = e.target.closest && e.target.closest(".node-btn");
  if (b) {
    if (b.disabled) return;
    const on = b.classList.contains("on");
    closeNodePop();
    if (!on) openNodePop(b);
    return;
  }
  if (e.target && e.target.id === "node-scrim") { closeNodePop(); return; }
  const pop = nodePop();
  if (pop && !pop.hidden && !pop.contains(e.target)) closeNodePop();
});

/* ---------------- 台账分页加载（2026-11-20） ----------------
 * 用户口径：「不要分页，看着太麻烦」→ 不给页码，做**滚动加载**：
 * 首屏 100 条，滚到底自动补下一页，看到的始终是一张连续长表。
 * 搜索改走服务端（q 参数），列筛选前先把剩余页补齐再筛，保证筛选结果完整。
 * 不带 page 时后端仍按老逻辑返回全量 —— 出问题把这个开关关掉即可恢复。 */
/* 2026-11-30：limit 从 100 提到 500 —— 台账改成**客户端分页**（F_LG.pageSize=20）后，
 * 必须一次把全池数据取回来：列筛选/搜索要作用在全部行上，而不是当前页。
 * 现在每池 250 份，一次取回无压力；将来上千份也仍是「一次取回 + 前端分页」。 */
const LG_PG = { page: 0, limit: 500, total: 0, pages: 0, loading: false, allLoaded: false,
                rows: [], html: [], list: [] };
let LG_Q = "";          // 台账页搜索词（编号 / 项目名称 / 业主）
/* 追加一页（滚动到底时调用）。返回是否还有下一页。 */
async function lgLoadMore() {
  if (LG_PG.loading || LG_PG.allLoaded) return false;
  const box = document.querySelector("#lg-contracts");
  const host = box ? box.parentElement : null;
  LG_PG.loading = true;
  try {
    const next = LG_PG.page + 1;
    const url = "/api/contracts?page=" + next + "&limit=" + LG_PG.limit
      + (LG_Q ? "&q=" + encodeURIComponent(LG_Q) : "");
    const d = await api(url);
    const more = d.contracts || [];
    if (!more.length) { LG_PG.allLoaded = true; F_LG._allLoaded = true; return false; }
    // 生成单元格：整表过一次「长文本列」判定（与首屏同一套规则）
    const noteCols = new Set();
    LG_PG.rows.forEach(r => r.forEach((v, i) => {
      if (i >= LG_BASE_COLS && String(v == null ? "" : v).length >= LG_NOTE_MIN) noteCols.add(i);
    }));
    const base = LG_PG.rows.length;
    more.forEach((c, i) => {
      const [r, h] = lgCells(c, null, base + i, F_LG.pool);
      r.forEach((v, j) => { if (j >= LG_BASE_COLS && String(v == null ? "" : v).length >= LG_NOTE_MIN) noteCols.add(j); });
      LG_PG.rows.push(r); LG_PG.html.push(h); LG_PG.list.push(c);
    });
    // 若新数据出现了长文本列，需要重算全部 HTML（保证列定义一致），否则直接追加
    if (noteCols.size) {
      LG_PG.html = LG_PG.list.map((c, i) => lgCells(c, noteCols, i, F_LG.pool)[1]);
    }
    LG_PG.page = next;
    LG_PG.allLoaded = next >= (d.pages || next);
    // 2026-11-24：追加后 keepTop=true —— 保留滚动位置、按当前位置重画窗口。
    // 原来是"先归零、再恢复 scrollTop"，窗口还停在第 0 行，视口落在尾部占位行上 → 整屏空白。
    tfSetData(F_LG, lgTableCols(F_LG.pool), LG_PG.rows, LG_PG.html);
    F_LG.vTotal = LG_PG.total;
    F_LG._allLoaded = LG_PG.allLoaded;
    tfRender(F_LG, true);
    return !LG_PG.allLoaded;
  } catch (e) {
    toast("加载更多失败: " + e.message, "err");
    return false;
  } finally { LG_PG.loading = false; }
}

/* 把剩余页一次性补齐（打开列筛选前调用，保证筛选基于全部数据） */
async function lgEnsureAll() {
  let guard = 0;
  while (!LG_PG.allLoaded && !LG_PG.loading && guard < 200) {
    guard++;
    const more = await lgLoadMore();
    if (!more) break;
  }
}

/* 滚动到底自动加载。用 host 的 scroll 事件，节流 150ms。 */
let _lgScrollBound = false;
function lgBindScroll() {
  if (_lgScrollBound) return;
  const box = document.querySelector("#lg-contracts");
  const host = box ? box.parentElement : null;
  if (!host) return;
  _lgScrollBound = true;
  let t = null;
  host.addEventListener("scroll", function () {
    if (t) return;
    t = setTimeout(function () {
      t = null;
      const near = host.scrollTop + host.clientHeight >= host.scrollHeight - 300;
      if (near) lgLoadMore();
    }, 150);
  });
}

async function loadLedger(keepTop) {
  if (!$("#lg-contracts")) return;
  try {
    const _lgUrl = "/api/contracts?page=1&limit=" + LG_PG.limit
      + (LG_Q ? "&q=" + encodeURIComponent(LG_Q) : "");
    const d = await api(_lgUrl);
    LG_CUR_POOL = "ledger";
    nodeCachePut("ledger", d.contracts);
    // 池头份数：分页后要给**总数**，不是本页条数（否则显示 100）
    poolCountSet(0, (d.total != null ? d.total : (d.contracts || []).length));   // 池头份数（2026-11-18）
    // rows = 筛选用文本（数字列必须裸数字、日期列必须 ISO，否则比不了大小）；
    // html = 单元格显示。基础 18 栏 + 动态列 + 节点列逐格由 lgCells() 统一产出（与晨越池同一份定义）。
    lgSyncExtras(d.extra_cols);
    lgSyncSrcColumns("ledger", d.columns);   // 2026-10-23：表格列按本池源表表头
    // 2026-12-01 用户口径：列设置里「清除全部」后，表格要真的空 + 提示去勾选，
    // 不能再回落到默认列（colPrefLabels 已改成「存过就按存的来」）。
    if (!colPrefLabels("ledger").length) {
      F_LG.vTotal = 0;
      F_LG._emptyTextOverride = LG_NO_COLS_TIP;
      tfSetData(F_LG, [], [], []);
      tfRender(F_LG, false);
      return;                 // 另一池由调用方（colPrefApply / loadLedger 正常路径）刷
    }
    F_LG._emptyTextOverride = "";
    // 2026-11-16：搜索框（编号 / 项目名称 / 业主）—— 客户端过滤，不等接口
    const qbox = document.querySelector("#lg-q");
    if (qbox && !qbox.dataset.bound) {
      qbox.dataset.bound = "1";
      let timer = null;
      qbox.addEventListener("input", () => {
        clearTimeout(timer);
        timer = setTimeout(() => { LG_Q = qbox.value.trim().toLowerCase(); loadLedger(); }, 220);
      });
    }
    // 搜索已由服务端完成（q 参数），这里不再二次过滤
    const list = d.contracts || [];
    LG_PG.page = 1;
    LG_PG.total = (d.total != null ? d.total : list.length);
    LG_PG.pages = (d.pages != null ? d.pages : 1);
    LG_PG.allLoaded = LG_PG.page >= LG_PG.pages;
    LG_PG.list = list.slice();
    LG_PG.rows = []; LG_PG.html = [];
    const rows = [], html = [];
    // 两遍：先出筛选文本矩阵 → 按整表判定「长文本列」→ 再生成带回备注按钮的 HTML
    list.forEach((c, i) => rows.push(lgCells(c, null, i, "ledger")[0]));
    // ⚠️ 只对**导入带进来的动态列**（索引 ≥ 基础 18 栏）收进按钮：
    //    基础列里的「项目」「业主」名字再长也要直接看得见，收进按钮反而难用。
    const noteCols = new Set();
    rows.forEach(r => r.forEach((v, i) => {
      if (i >= LG_BASE_COLS && String(v == null ? "" : v).length >= LG_NOTE_MIN) noteCols.add(i);
    }));
    list.forEach((c, ri) => html.push(lgCells(c, noteCols, ri, "ledger")[1]));
    LG_PG.rows = rows.slice(); LG_PG.html = html.slice();
    // 2026-11-24：把服务端 total 交给表格 → 滚动条一打开就是全量长度（不再"加载一页长一截"）；
    // 视口滚到还没加载的行时由 rowNeed 回调补页。
    F_LG.vTotal = LG_PG.total;
    F_LG._allLoaded = LG_PG.allLoaded;
    F_LG.rowNeed = function () { lgLoadMore(); };
    tfSetData(F_LG, lgTableCols("ledger"), rows, html);
    // 2026-11-30：keepTop 由调用方决定 —— 节点增删改后的联动刷新传 true（保住纵向+横向位置），
    // 切池 / 搜索 / 首次加载保持默认 false（回顶部、回最左边）。
    tfRender(F_LG, !!keepTop);
    lgBindScroll();
    await loadMainPool(!!keepTop);   // 晨越池（与润达池对等，同列同筛选引擎）
    await loadActionsTable();   // 动作流水表已搬到作战台；此处保留调用，卡片不在时函数自己会跳过
  } catch (e) { toast("台账加载失败: " + e.message, "err"); }
}

/* ---------------- 主表池（对等台账） ----------------
 * 2026-10-20 用户拍板（推翻旧「重名池」）：删掉重名池，改建两个**对等**的池 ——
 * 台账池（`台账/`）与主表池（`台账/主表池/`）。字段结构 / 节点 / 筛选能力完全一致，
 * 编号：晨越池沿用源表自带编号，无编号则 num1/num2… 顺延；两池共同参与统计（默认合算）。
 * 列定义直接查列字典 COL / LG_COLS —— 保证「同一进度两处同色」等口径完全一致。 */
const F_RM = tfRegister("rm", {
  table: "#rm-contracts", chips: "#rmc-chips", clear: "#rmc-clear", tip: "#rmc-tip",
  kindOf: lgKindOf, nounUnit: "份合同", lockW: true, pool: "main",
  // 2026-11-30：与另一池同一套分页与列宽上限
  // 2026-12-01：省 / 市 压到 64、「区」抬到 96，并开放表头拖动调宽（与另一池同一套）
  pageSize: 20, pager: "#rm-pager", resizable: true,
  colMax: { "所属片区": 104, "省": 64, "市": 64 },
  colMin: { "区": 96 },
  emptyText: () => `${poolName("main")}暂无数据 —— 点上方「导入数据」，把「选择池」切到${poolName("main")}再导入`,
});
async function loadMainPool(keepTop) {
  if (!$("#rm-contracts")) return;
  try {
    const d = await api("/api/rm_contracts");
    LG_CUR_POOL = "main";
    nodeCachePut("main", d.contracts);
    lgSyncExtras(d.extra_cols);
    lgSyncSrcColumns("main", d.columns);   // 2026-10-23：表格列按本池源表表头
    // 与台账同一口径：列设置全清空 → 空表 + 提示（见 loadLedger 同段注释）
    if (!colPrefLabels("main").length) {
      F_RM.vTotal = 0;
      F_RM._emptyTextOverride = LG_NO_COLS_TIP;
      tfSetData(F_RM, [], [], []);
      tfRender(F_RM, false);
      poolCountSet(1, (d.contracts || []).length);
      return;
    }
    F_RM._emptyTextOverride = "";
    const rows = [], html = [];
    d.contracts.forEach((c, i) => { const [r, h] = lgCells(c, null, i, "main"); rows.push(r); html.push(h); });
    tfSetData(F_RM, lgTableCols("main"), rows, html);
    tfRender(F_RM, !!keepTop);
    POOL_CONTRACTS = d.contracts;               // 供动作留痕 / 台账修改 / 节点抽屉按池取合同
    poolCountSet(1, (d.contracts || []).length); // 池头份数（2026-11-18）
    // ⚠️ 2026-11-24：这里**禁止**反调 renderAcContractOptions()。
    // 动作留痕下拉走 ensurePoolContracts('main')，池列表为空时会再调 loadMainPool()；
    // 若这里再回调下拉，就形成 loadMainPool → 下拉 → loadMainPool 的无限递归（切池直接卡死）。
    // 数据加载函数只负责加载；谁需要下拉刷新，谁在调用处显式刷（切换池、登记后）。
  } catch (e) { toast(poolName("main") + "加载失败: " + e.message, "err"); }
}

/* ==========================================================================
   池（2026-11-10）：默认「池1 / 池2」，每家企业自己的一套
   · 前端所有 select[id$="-pool"] 由这里统一填充 —— 新增池后自动出现在所有下拉里
   · key 是数据分区键（ledger/main/p3…），名字只影响显示，改名不动数据
   ========================================================================== */
// ⚠️ 四个 `let` 在**文件顶部**（`scopeOptions()` 之前）声明，2026-11-27 移过去：
//    下面的配置对象（F_LG / F_RM 的 emptyText、统计口径菜单）在顶层求值时会调
//    `poolName()`，声明放在这里就变成 TDZ → `Cannot access 'POOLS' before initialization`
//    → 整个 app.js 从那一行起不执行，首页只剩壳。

async function loadPools(force) {
  if (POOLS_LOADED && !force) return POOLS;
  try {
    const d = await api("/api/pools");
    POOLS = (d.pools || []).slice().sort((a, b) => (a.sort || 0) - (b.sort || 0));
    POOL_CAN_MANAGE = d.can_manage === true;
    POOL_COMPANY_ID = String(d.company_id || "");
    POOLS_LOADED = true;
    try { fillPoolSelects(); } catch (e2) {}     // 池名到位 → 立刻回填所有池下拉
  } catch (e) {
    // 2026-11-27：原来兜底塞两个假名字（「池1 / 池2」）。池名现在只认库里的，
    // 假名字会和真实池名撞车（线上某企业的池真的叫「池1」），也会让自检误判。
    // 拉不到就保持空：poolName() 回落到 pool key（ledger/main），一眼看得出是没加载到。
    if (!POOLS.length) POOLS = [{ key: "ledger", name: "", sort: 1 },
                                { key: "main", name: "", sort: 2 }];
  }
  return POOLS;
}

const POOL_CACHE = {};          // pool key → 合同列表（企业自建池按需拉，避免和 CONTRACTS 串）
async function ensurePoolContracts(key) {
  key = key || "ledger";
  if (key === "ledger") return CONTRACTS;
  if (key === "main") return POOL_CONTRACTS.length ? POOL_CONTRACTS : (await loadMainPool(), POOL_CONTRACTS);
  if (POOL_CACHE[key]) return POOL_CACHE[key];
  try {
    const d = await api("/api/pool_contracts?pool=" + encodeURIComponent(key));
    POOL_CACHE[key] = d.contracts || [];
    // 节点抽屉按 NODE_CTX 取节点；这里不写的话，自建池首次点开只有合同、没有节点
    nodeCachePut(key, POOL_CACHE[key]);
  } catch (e) { POOL_CACHE[key] = []; }
  return POOL_CACHE[key];
}
/* ===== 合同对象的唯一入口（2026-11-25）=====
 * 台账页、主表池、自建池各有一份列表，节点抽屉原来直接读 CONTRACTS / POOL_CONTRACTS，
 * 自建池（池3 以后）根本没写进 POOL_CACHE → 抽屉里合同额 0，甚至按同 id 取到别的池的合同。
 * 现在统一走 contractOf(pool, ref)：按「池 + 内部主键」定位，O(1)，加池不用再改代码。
 * 写接口回传的 contract_summary 由 applyContractSummary 原子写回这里，抽屉不再先画旧值。 */
const _CONTRACT_INDEX = new WeakMap();
function contractListOf(key) {
  if (key === "ledger") return CONTRACTS;
  if (key === "main") return POOL_CONTRACTS;
  if (!POOL_CACHE[key]) POOL_CACHE[key] = [];
  return POOL_CACHE[key];
}
function _contractIndex(arr) {
  let m = _CONTRACT_INDEX.get(arr);
  if (!m || m.size !== arr.length) {
    m = new Map();
    (arr || []).forEach(c => {
      const k = (c && c.id !== undefined && c.id !== null && Number(c.id) > 0)
        ? String(c.id) : "";
      if (k) m.set(k, c);
    });
    _CONTRACT_INDEX.set(arr, m);
  }
  return m;
}
function contractOf(pool, ref, cid) {
  const arr = contractListOf(pool);
  const r = String(ref == null ? "" : ref).trim();
  if (r) {
    const hit = _contractIndex(arr).get(r);
    if (hit) return hit;
  }
  return (arr || []).find(c => c && c.contract_id === cid) || {};
}
/* 把服务端刚算好的合同金额列写回当前池的合同对象（唯一写入口）。
 * 找不到对象（自建池首次打开）就补一条最小对象，避免抽屉顶部又退回“按节点累加”。 */
function applyContractSummary(pool, ref, cid, summary) {
  if (!summary || !Object.keys(summary).length) return null;
  const arr = contractListOf(pool);
  const r = String(ref == null ? "" : ref).trim();
  let c = (r && _contractIndex(arr).get(r)) || null;
  if (!c) c = (arr || []).find(x => x && x.contract_id === cid) || null;
  if (!c) {
    c = { id: r || cid, contract_id: cid };
    arr.push(c);
    if (r) _contractIndex(arr).set(r, c);
  }
  Object.keys(summary).forEach(k => { c[k] = summary[k]; });
  return c;
}

function poolName(key) {
  const p = POOLS.find(x => x.key === key);
  // 名字为空（池列表没拉到 / 该企业没这个池）→ 回落到 key，不让界面出现空白或假名字
  return (p && p.name) || (key || "");
}
/* 池的短名：去掉末尾「池」字，给菜单按钮这种窄位用（「润达池」→「润达」）。
 * 2026-11-27：和 poolName 一样只读 POOLS，不在任何地方写死中文池名。 */
/* 2026-12-10 用户口径：催收作战台的「选择池」点开啥都没有 —— 池名改成动态（只认库里的
 * pool.name）之后，HTML 里那几处 `<option value="ledger"></option>` 的文本一直是空的，
 * 没有任何代码去填。这里统一按 value 补文本，所有池下拉（队列/动作留痕/动作日志/删除/导入/登记）一起生效。 */
function fillPoolSelects() {
  ["#cq-pool", "#ac-pool", "#alc-pool", "#del-pool", "#ed-pool", "#ct-pool", "#lg-scope"].forEach(function (sel) {
    const el = document.querySelector(sel);
    if (!el) return;
    Array.prototype.forEach.call(el.options || [], function (o) {
      if (o.value !== "ledger" && o.value !== "main") return;
      const nm = poolName(o.value);
      if (nm && String(o.textContent || "").trim() !== nm) o.textContent = nm;
    });
  });
}

function poolShort(key) {
  return poolName(key).replace(/池$/, "");
}

/* 所有「选池」下拉：统一按 POOLS 重填，尽量保留当前选中 */
function renderPoolSelects() {
  document.querySelectorAll('select[id$="-pool"]').forEach(function (sel) {
    const cur = sel.value;
    sel.innerHTML = POOLS.map(function (p) {
      return '<option value="' + esc(p.key) + '">' + esc(p.name) + '</option>';
    }).join("");
    if (POOLS.some(p => p.key === cur)) sel.value = cur;
    else if (POOLS.length) sel.value = POOLS[0].key;
  });
}

function renderPoolTitles() {
  document.querySelectorAll("[data-pool-title]").forEach(function (el) {
    const p = POOLS[Number(el.dataset.poolTitle)];
    if (p) el.textContent = p.name;
  });
  syncPoolMgrButtons();
}

// 池管理按钮的可见性 + 给池1/池2 补「删除池」按钮
// ⚠️ 只对 can_manage 的身份显示；别的身份连按钮都不该看到（后端还会再挡一次）
function syncPoolMgrButtons() {
  // 2026-11-18：池头改成「⋯」菜单后，权限只控制两个东西：
  //   ① 整个 .pool-tools 显不显示（非管理身份连菜单都没有）
  //   ② 「删除池」能不能点（只剩一个池时禁用，后端也会拒）
  // 不再往 h3 里动态插按钮 —— 那种写法让三个池的头部各长各的样。
  document.querySelectorAll("[data-pool-mgr]").forEach(function (el) {
    el.hidden = !POOL_CAN_MANAGE;
  });
  document.querySelectorAll("[data-pm-del],[data-pm-del-key]").forEach(function (btn) {
    btn.disabled = POOLS.length <= 1;
    btn.title = POOLS.length <= 1 ? "至少要保留一个池" : "";
  });

  // 池头绑定（2026-11-18 修正）：静态 HTML 里池1/池2 写的是**下标**，一旦新建池
  // 让 POOLS 顺序变化（例如同名导致插到前面），下标就指错池 —— 实测点了池1 的改名，
  // 结果改的是另一个池。这里在每次刷新后把下标翻译成 key，随后一切按 key 走。
  document.querySelectorAll("[data-pool-title]").forEach(function (el) {
    const p = POOLS[Number(el.dataset.poolTitle)];
    if (!p) return;
    el.textContent = p.name;
    const head = el.closest(".pool-head");
    if (!head) return;
    head.querySelectorAll("[data-pm-rename]").forEach(function (b) {
      b.dataset.pmRenameKey = p.key;
      delete b.dataset.pmRename;
    });
    head.querySelectorAll("[data-pm-del]").forEach(function (b) {
      b.dataset.pmDelKey = p.key;
      delete b.dataset.pmDel;
    });
  });
}

/* 池头份数（2026-11-18）：池1/池2 用下标当键（静态 HTML 里写死 0/1），
 * 自建池用池 key，同一个函数两边都能用。 */
function poolCountSet(sel, n) {
  document.querySelectorAll('[data-pool-cnt="' + String(sel) + '"]').forEach(function (el) {
    el.textContent = n === null || n === undefined ? "" : ("· " + n + " 份");
  });
}

/* 池3 以后：每张卡片一张表，用与池1/池2 同一套单元格/筛选引擎（TF 实例各自独立） */
async function loadExtraPool(key) {
  const F = TF["pool_" + key];
  if (!F) return;
  try {
    const d = await api("/api/pool_contracts?pool=" + encodeURIComponent(key) + "&lib=");
    LG_CUR_POOL = key;
    POOL_CACHE[key] = d.contracts || [];   // 节点抽屉按池+主键取合同，自建池也必须有
    nodeCachePut(key, d.contracts);
    poolCountSet(key, (d.contracts || []).length);  // 自建池份数（2026-11-18）
    lgSyncExtras(d.extra_cols);
    lgSyncSrcColumns(key, d.columns);
    const rows = [], html = [];
    d.contracts.forEach(function (c, i) { const [r, h] = lgCells(c, null, i, key); rows.push(r); html.push(h); });
    tfSetData(F, lgTableCols(key), rows, html);
    tfRender(F);
  } catch (e) { toast(poolName(key) + " 加载失败: " + e.message, "err"); }
}

async function renderExtraPoolCards() {
  const host = $("#extra-pools");
  if (!host) return;
  const extras = POOLS.slice(2);
  Array.from(host.children).forEach(function (c) {
    if (!extras.some(p => c.id === "pcard-" + p.key)) c.remove();
  });
  for (const p of extras) {
    let card = document.getElementById("pcard-" + p.key);
    if (!card) {
      card = document.createElement("div");
      card.className = "card";
      card.id = "pcard-" + p.key;
      // 2026-11-18：与池1/池2 保持同一套池头结构（份数 + 「⋯」菜单），
      // 三个池的头部只此一处模板，别再各自写一遍按钮。
      card.innerHTML = '<h3 class="pool-head"><span class="pool-name"'
        + ' title="本企业自建池 · 与第一个池同栏同筛选">' + esc(p.name) + '</span>'
        + '<span class="pool-cnt" data-pool-cnt="' + esc(p.key) + '"></span>'
        + '<span class="pool-tools" data-pool-mgr>'
        + '<button class="pool-more" data-pool-more="' + esc(p.key) + '" type="button" title="池设置">⋯</button>'
        + '<div class="pmenu" data-pmenu="' + esc(p.key) + '">'
        + '<button data-pm-rename-key="' + esc(p.key) + '" type="button">改 名</button>'
        + '<button data-pm-create="1" type="button">新建池</button>'
        + '<button class="danger" data-pm-del-key="' + esc(p.key) + '" type="button">删除池</button>'
        + '</div></span></h3>'
        + '<div class="row"><button class="btn" id="' + p.key + '-clear" type="button" disabled>清除全部筛选</button>'
        + '<span class="muted" id="' + p.key + '-tip"></span></div>'
        + '<div class="row cq-chips" id="' + p.key + '-chips" hidden></div>'
        + '<div class="scroll" style="max-height:420px"><table id="' + p.key + '-contracts"></table></div>';
      host.appendChild(card);
      tfRegister("pool_" + p.key, {
        table: "#" + p.key + "-contracts", chips: "#" + p.key + "-chips",
        clear: "#" + p.key + "-clear", tip: "#" + p.key + "-tip",
        kindOf: lgKindOf, nounUnit: "份合同", pool: p.key,
        emptyText: p.name + "暂无数据 —— 到下方「一键导入本地数据」把「选择池」切到本池再导入",
      });
    } else {
      const t = card.querySelector(".pool-name");
      if (t) t.textContent = p.name;
    }
    await loadExtraPool(p.key);
  }
  // 自建池卡片是动态生成的，权限可见性在这里再同步一次
  syncPoolMgrButtons();
}

async function refreshPools() {
  await loadPools(true);
  renderPoolTitles();
  renderPoolSelects();
  renderScopeMenu();      // 池改名/新建后「统计口径」菜单也要跟着换名字（2026-11-27）
  await renderExtraPoolCards();
  lgFillScope();          // 池名是数据：选择项按 POOLS 现填（2026-11-30）
  lgApplyScope();
}

/* ===== 台账页「池筛选」（2026-11-30 用户口径）=====
 * 一次只展示一个池：润达池 / 晨越池两张卡片互斥显示；导入 / 新增登记 / 台账修改
 * 三个弹窗的池＝这里选的池，弹窗里不再让人选第二次。
 * ⚠️ 自建池(p3+)**不进**这个开关：`api_import` 那条路只认 ledger/main，
 *    把 p3 塞进来会让「导入数据」静默写进润达池。自建池仍按原样单独成卡。
 */
let LG_SCOPE = "";                       // 当前页面级池筛选（key）
function lgScopePoolKeys() { return POOLS.map(function (p) { return p.key; }); }
function lgScopeNow() {
  const keys = lgScopePoolKeys();
  return (LG_SCOPE && keys.indexOf(LG_SCOPE) >= 0) ? LG_SCOPE : (keys[0] || "ledger");
}
function lgFillScope() {
  const sel = $("#lg-scope");
  if (!sel) return;
  sel.innerHTML = POOLS.map(function (p) {
    return '<option value="' + esc(p.key) + '">' + esc(p.name) + "</option>";
  }).join("");
  sel.value = lgScopeNow();
}
function lgScopeCardId(key) {
  if (key === "ledger") return "#card-ledger-pool";
  if (key === "main") return "#card-main-pool";
  return "#pcard-" + key;                // 自建池：卡片由 renderExtraPoolCards 生成
}
/* 当前页所有池卡片（两个固定池 + 自建池） */
function lgScopeCards() {
  const out = [];
  ["#card-ledger-pool", "#card-main-pool"].forEach(function (id) {
    const el = $(id);
    if (el) out.push(el);
  });
  document.querySelectorAll("#extra-pools > .card").forEach(function (el) { out.push(el); });
  return out;
}
function lgApplyScope() {
  const key = lgScopeNow();
  const want = lgScopeCardId(key);
  lgScopeCards().forEach(function (el) {
    el.hidden = ("#" + el.id !== want);   // .card 没有 display 规则，hidden 生效
  });
  const sel = $("#lg-scope");
  if (sel && sel.value !== key) sel.value = key;
  // 三个弹窗：池值跟着走 + 把「选择池」那一栏藏掉（用户不用再选一次）
  ["#imp-pool", "#ct-pool", "#ed-pool", "#del-pool"].forEach(function (s) {
    const el = $(s);
    if (!el) return;
    if (el.value !== key && el.querySelector('option[value="' + key + '"]')) el.value = key;
    const box = el.closest(".field");
    if (box) box.style.display = "none";
  });
  COL_PANEL_POOL = key;                    // 列设置默认对着当前池
  try { tfRelockStale(); } catch (e) {}    // 表从隐藏变可见要补量列宽（否则锁成 40px）
}
async function lgSwitchScope(key) {
  const keys = lgScopePoolKeys();
  LG_SCOPE = keys.indexOf(key) >= 0 ? key : (keys[0] || "ledger");
  if (LG_SCOPE === "main") { try { await loadMainPool(); } catch (e) {} }
  else if (LG_SCOPE !== "ledger") {
    // 自建池：卡片可能还没生成（新建池后）→ 先补卡片再拉数据
    try { await renderExtraPoolCards(); } catch (e) {}
    try { await loadExtraPool(LG_SCOPE); } catch (e) {}
  } else { try { await loadLedger(); } catch (e) {} }
  lgApplyScope();
}
/* 打开弹窗前把池对齐（2026-11-30）
 * ⚠️ 必须**无条件**发一次 change：`lgApplyScope()` 只改 `.value` 不触发事件，
 *    所以弹窗里的「栏目/提示」还停在上一个池（实测：切到晨越池后打开「新增登记」，
 *    提示仍写"写入润达池"、栏目也是润达池的）。change 会按该池重拉表头，代价一次请求。 */
function lgSyncModalPool(selId) {
  const key = lgScopeNow();
  const el = $(selId);
  if (!el) return;
  el.value = key;
  el.dispatchEvent(new Event("change", { bubbles: true }));
}
if ($("#lg-scope")) {
  $("#lg-scope").addEventListener("change", function () { lgSwitchScope(this.value); });
}

/* ---------------- 通用弹窗（2026-11-18） ----------------
 * 替代 prompt / alert：原生弹窗长得像十年前的网页，还无法在框内提示“为什么不能做”。
 * 用法：dlgAsk({title, msg, label, value, placeholder, warn, warnDanger,
 *               confirmText, danger, validate})
 *   返回 Promise<string|null>：确定→输入值（无输入框时返回 ""），取消→null。
 *   validate(v) 返回错误文案则不关闭，错误显示在框内。
 * 支持：Enter 提交、Esc 取消、点遮罩取消、打开即聚焦输入框。
 * 注意：这是**全局唯一**的弹窗实现，别再写第二套。 */
function dlgAsk(opt) {
  const o = opt || {};
  const mask = $("#dlgMask");
  if (!mask) return Promise.resolve(null);
  const elTitle = $("#dlgTitle"), elMsg = $("#dlgMsg"), elField = $("#dlgField");
  const elLabel = $("#dlgLabel"), elInput = $("#dlgInput");
  const elWarn = $("#dlgWarn"), elErr = $("#dlgErr");
  const btnOk = $("#dlgOk"), btnCancel = $("#dlgCancel");

  elTitle.textContent = o.title || "提示";
  elMsg.textContent = o.msg || "";
  elMsg.hidden = !o.msg;

  const hasInput = o.label !== undefined || o.value !== undefined || o.placeholder !== undefined;
  elField.hidden = !hasInput;
  elLabel.textContent = o.label || "";
  elInput.value = o.value == null ? "" : String(o.value);
  elInput.placeholder = o.placeholder || "";

  elWarn.hidden = !o.warn;
  elWarn.textContent = o.warn || "";
  elWarn.classList.toggle("danger", !!o.warnDanger);
  elErr.hidden = true;
  elErr.textContent = "";

  btnOk.textContent = o.confirmText || "确定";
  btnOk.classList.toggle("danger", !!o.danger);
  btnOk.disabled = false;

  mask.hidden = false;
  if (hasInput) { setTimeout(function () { elInput.focus(); elInput.select(); }, 30); }

  return new Promise(function (resolve) {
    function cleanup() {
      mask.hidden = true;
      btnOk.removeEventListener("click", onOk);
      btnCancel.removeEventListener("click", onCancel);
      $("#dlgX").removeEventListener("click", onCancel);
      mask.removeEventListener("click", onMask);
      document.removeEventListener("keydown", onKey);
    }
    function done(v) { cleanup(); resolve(v); }
    function onCancel() { done(null); }
    function onMask(e) { if (e.target === mask) done(null); }
    function onKey(e) {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      if (e.key === "Enter" && hasInput) { e.preventDefault(); onOk(); }
    }
    function onOk() {
      const v = hasInput ? String(elInput.value || "").trim() : "";
      if (typeof o.validate === "function") {
        const err = o.validate(v);
        if (err) { elErr.textContent = err; elErr.hidden = false; return; }
      }
      elErr.hidden = true;
      done(hasInput ? v : "");
    }
    btnOk.addEventListener("click", onOk);
    btnCancel.addEventListener("click", onCancel);
    $("#dlgX").addEventListener("click", onCancel);
    mask.addEventListener("click", onMask);
    document.addEventListener("keydown", onKey);
  });
}

/* 池名重复检查（前端先挡一次，后端仍会校验） */
function poolNameTaken(name, exceptKey) {
  return POOLS.some(function (p) {
    return p.key !== exceptKey && String(p.name || "").trim() === String(name || "").trim();
  });
}

async function poolCreatePrompt() {
  await loadPools(true);          // 重名检查要拿最新的池列表，别用内存里的旧值
  const name = await dlgAsk({
    title: "新建池",
    msg: "新建后是一个空池，与现有池同栏同筛选；导入时在「选择池」里能选到它。",
    label: "池名称",
    placeholder: "例如：池三 / 2026 新签",
    confirmText: "创建",
    validate: function (v) {
      if (!v) return "请填池名称";
      if (v.length > 20) return "名称不要超过 20 个字";
      if (poolNameTaken(v)) return "已经有同名池了";
      return "";
    },
  });
  if (name == null) return;
  const r = await api("/api/pool_save", { name: name });
  if (!r || r.ok === false) { await dlgAsk({ title: "创建失败", msg: (r && r.error) || "未知原因", confirmText: "知道了" }); return; }
  await refreshPools();
  toast("已创建池：" + name + "（所有「选池」下拉都已同步）", "ok");
}

async function poolRename(key) {
  await loadPools(true);
  const cur = poolName(key);
  const name = await dlgAsk({
    title: "池改名",
    msg: "只改显示名，不影响任何数据。",
    label: "池名称",
    value: cur,
    confirmText: "保存",
    validate: function (v) {
      if (!v) return "请填池名称";
      if (v.length > 20) return "名称不要超过 20 个字";
      if (v !== cur && poolNameTaken(v, key)) return "已经有同名池了";
      return "";
    },
  });
  if (name == null || name === cur) return;
  const r = await api("/api/pool_save", { key: key, name: name });
  if (!r || r.ok === false) { await dlgAsk({ title: "改名失败", msg: (r && r.error) || "未知原因", confirmText: "知道了" }); return; }
  await refreshPools();
  toast("已改名为：" + name, "ok");
}

// 删除池：二次输入池名确认；池里有合同会被后端拒绝（错误就地显示在弹窗里，不再弹 alert）
async function poolDelete(key) {
  const p = POOLS.find(function (x) { return x.key === key; });
  if (!p) return;
  if (POOLS.length <= 1) {
    await dlgAsk({ title: "不能删除", msg: "至少要保留一个池。", confirmText: "知道了" });
    return;
  }
  const typed = await dlgAsk({
    title: "删除池",
    msg: "删除「" + p.name + "」只删这个池的配置，不动任何合同数据；池里还有合同时会被拒绝。",
    label: "输入池名称确认",
    placeholder: p.name,
    warn: "至少保留一个池；物理目录保留，重建同名池会复用。",
    warnDanger: true,
    confirmText: "删除",
    danger: true,
    validate: function (v) {
      if (!v) return "请输入池名称";
      if (v !== p.name) return "名称不一致，已取消操作";
      return "";
    },
  });
  if (typed == null) return;
  const r = await api("/api/pool_del", { key: key, company_id: POOL_COMPANY_ID });
  if (!r || r.ok === false) {
    await dlgAsk({ title: "删除被拒绝", msg: (r && r.error) || "未知原因", confirmText: "知道了" });
    return;
  }
  await refreshPools();
  toast("已删除池：" + p.name, "ok");
}

(function poolBind() {
  /* 「⋯」菜单（2026-11-18）。原来 h3 里并排三个按钮，说明文字比按钮还长；
   * 现在只留一个 ⋯，三个操作进菜单。同一时间只开一个菜单。 */
  function closeMenus(except) {
    document.querySelectorAll(".pmenu.on").forEach(function (m) {
      if (m !== except) m.classList.remove("on");
    });
  }
  document.addEventListener("click", function (e) {
    const more = e.target.closest("[data-pool-more]");
    if (more) {
      e.preventDefault(); e.stopPropagation();
      const tools = more.closest(".pool-tools");
      const menu = tools && tools.querySelector(".pmenu");
      if (!menu) return;
      const wasOn = menu.classList.contains("on");
      closeMenus(menu);
      menu.classList.toggle("on", !wasOn);
      return;
    }
    const rk = e.target.closest("[data-pm-rename-key]");
    if (rk) { e.preventDefault(); closeMenus(); poolRename(rk.dataset.pmRenameKey); return; }
    const cr = e.target.closest("[data-pm-create]");
    if (cr) { e.preventDefault(); closeMenus(); poolCreatePrompt(); return; }
    const dk = e.target.closest("[data-pm-del-key]");
    if (dk) { e.preventDefault(); closeMenus(); poolDelete(dk.dataset.pmDelKey); return; }
    if (!e.target.closest(".pmenu")) closeMenus();
  });
})();


/* 「动作流水全量」只读汇总表的渲染。
 * ⚠️ 这张卡片已从「台账与数据」搬到「催收作战台」，所以切到作战台时也必须刷新它 ——
 *    见 nav-item 点击处理里的 workbench 分支，少了那一行它就是张死表。 */
/* 动作日志列（2026-10-19 第三十轮用户口径）：
 *   · 新增「合同」列（存**合同名称**，不是编号），放**第一列**；
 *   · 「中断」→「时效」、「凭证」→「回执」（纯改文字，取值类型不变）；
 *   · 「时效」列内容改为显示**是/否**（取表单里选的原值 statute_interrupt）。
 * 列序：合同 ｜ 类型 ｜ 日期 ｜ 时效 ｜ 回执 ｜ 备注 */
const AL_KIND = {
  "合同": "list", "类型": "list", "日期": "date", "时效": "list", "回执": "text", "备注": "text",
};
const AL_COLS = Object.keys(AL_KIND);
/* 动作日志选择池（2026-10-22 第52轮）：与「动作留痕」各自独立选择（用户要求三块各带选池栏）。
 * 台账池 → actions.csv（快照重建口径）；主表池 → 主表池/actions.csv。 */
function alcPoolNow() { return ($("#alc-pool") || {}).value === "main" ? "main" : "ledger"; }
const F_AL = tfRegister("al", {
  table: "#lg-actions", chips: "#alc-chips", clear: "#alc-clear", tip: "#alc-tip",
  kindOf: (c) => AL_KIND[c] || "list", nounUnit: "条动作",
});
/* 动作日志行数据缓存：备注按钮的二级菜单要用（tfBody 只渲染 HTML，菜单按行号回查原始值）。
 * key = 行索引（与 rows/html 同序），value = 该条动作的原始对象。 */
const AL_ROWS = {};
let AL_ORDER = [];            // 当前表格数据顺序的 action_id（供菜单按行号定位）
/* 删除模式开关（2026-10-19 第三十五轮用户口径）：
 * 只读表默认没有任何删除入口；点工具条右侧「删除」才进入本模式，
 * 此时每行末尾多一个红色「删除」按钮；点表格以外空白处退出、恢复原样。 */
let AL_DEL_MODE = false;

/* 备注按钮：单元格里只放一个「备注」按钮，不再平铺正文。
 * **有备注 或 有附件 → 按钮标蓝（.has）**（2026-10-19 第三十五轮补充用户口径：
 *   「上传pdf不填写备注也标蓝按钮」——光传了 PDF、备注框留空，也要一眼看出这条有东西可看）。
 * 无备注无附件仍可点（菜单里显示「（无备注）」+ 上传按钮）。 */
function alNoteBtn(i, note, att) {
  const hasNote = String(note || "").trim();
  const hasAtt = String(att || "").trim();
  const has = (hasNote || hasAtt) ? " has" : "";
  const tip = hasNote ? "查看备注" : (hasAtt ? "查看附件" : "备注（暂无内容）");
  return `<button type="button" class="al-note-btn${has}" data-al-note="${i}"`
    + ` title="${tip}">备注</button>`;
}
/* 行内删除按钮（仅在删除模式下渲染进「备注」格）。 */
function alDelBtn(i) {
  return `<button type="button" class="al-del-btn" data-al-delrow="${i}" title="删除这条动作日志（含其附件）">删除</button>`;
}

/* 动作日志「合同」列取**合同名称**（服务端 _action_contract_name 已按 contract_id 反查回传）。
 * 名称缺失时退回显示编号，避免整列空白认不出是哪份合同。 */
function alContractName(x) {
  const n = String((x && x.contract_name) || "").trim();
  if (n) return n;
  return contractLabel(x && x.contract_id);
}

async function loadActionsTable() {
  if (!$("#lg-actions")) return;
  const pool = alcPoolNow();
  try {
    const a = await api("/api/actions?pool=" + encodeURIComponent(pool));
    F_AL.pool = pool;
    const rows = [], html = [];
    Object.keys(AL_ROWS).forEach(k => delete AL_ROWS[k]);
    AL_ORDER = [];
    a.actions.forEach((x, i) => {
      x.pool = pool;                       // 附件上传/删除/预览按池定位（见 alAttUrl / alAttach*）
      AL_ROWS[i] = x;
      AL_ORDER.push(x.action_id);
      rows.push([alContractName(x), actionCn(x.type),
                 cqStr(x.done_date), x.interrupt ? "是" : "否",
                 cqStr(x.confirmed_by), cqStr(x.note)]);
      html.push([esc(alContractName(x)), actionCn(x.type), x.done_date || "—",
        x.interrupt ? "是" : "否", esc(x.confirmed_by || "—"),
        alNoteBtn(i, x.note, x.attachment) + (AL_DEL_MODE ? alDelBtn(i) : "")]);
    });
    tfSetData(F_AL, AL_COLS, rows, html);
    tfRender(F_AL);
  } catch (e) { toast("动作流水加载失败: " + e.message, "err"); }
}

/* ---------------- 动作日志「删除模式」（2026-10-19 第三十五轮用户口径） ----------------
 * 用户原话：「加一个删除按钮在备注表头上面的空白处，点击删除按钮以后下面的列表就多一个
 *   删除按钮，点击以后会删除对应的日志数据和内容，点击日志以外的空白处就恢复到原样」。
 * 实现：
 *   · 工具条最右（＝「备注」列正上方）一个「删除」按钮 → `setAlDelMode(true)`；
 *   · 进入后每行「备注」格追加一个红色 `.al-del-btn`；
 *   · 点行内删除 → 两段式确认（第一下变「确认删除」，4 秒内再点真删）→
 *     `POST /api/action_delete`（删 actions.csv 该行 + 该行动作挂的全部 PDF）→ 重渲染；
 *   · 点表格（`#lg-actions`）**以外**的空白处 → `setAlDelMode(false)`，列表恢复原样。 */
function setAlDelMode(on) {
  const next = !!on;
  if (AL_DEL_MODE === next) return;
  AL_DEL_MODE = next;
  const b = $("#alc-del");
  if (b) {
    b.dataset.on = next ? "1" : "0";
    b.textContent = next ? "退出删除" : "删除";
    b.title = next ? "退出删除模式（也可点表格以外的空白处）"
                   : "进入删除模式：下方每条记录右侧会出现删除按钮";
  }
  // ⚠️ 不写 #alc-tip —— 那是筛选引擎的计数位，tfRender 会在下一次渲染时把它改回「共 N 条动作」。
  //    删除模式的提醒靠按钮自身变红 + 文案变「退出删除」表达。
  closeAlNotePop();          // 删除模式下不弹备注浮层
  loadActionsTable();
}

/* 删一行：两段式（防误删，与附件删除同款）。 */
async function deleteActionRow(i, btn) {
  const x = AL_ROWS[i];
  if (!x || !btn) return;
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "确认删除";
    btn.classList.add("armed");
    setTimeout(() => {
      if (!btn.isConnected) return;
      btn.dataset.armed = ""; btn.textContent = "删除"; btn.classList.remove("armed");
    }, 4000);
    return;
  }
  btn.disabled = true; btn.textContent = "删除中…";
  try {
    const r = await api("/api/action_delete", {action_id: x.action_id,
      pool: (x.pool === "main" ? "main" : "ledger")});
    if (!r.ok) throw new Error(r.error || "删除失败");
    toast("已删除 1 条日志" + (r.removed_attachments ? `（含 ${r.removed_attachments} 个附件）` : ""), "ok");
    await loadActionsTable();
  } catch (e) {
    btn.disabled = false; btn.dataset.armed = ""; btn.textContent = "删除";
    btn.classList.remove("armed");
    toast(e.message, "err");
  }
}

(function () {
  const toggle = $("#alc-del");
  if (toggle) toggle.addEventListener("click", (e) => {
    e.stopPropagation();                 // 别让下面的「点表格外退出」把刚开的模式立刻关掉
    setAlDelMode(!AL_DEL_MODE);
  });
  const t = $("#lg-actions");
  if (t) t.addEventListener("click", (e) => {
    const d = e.target.closest && e.target.closest(".al-del-btn");
    if (!d) return;
    e.stopPropagation();
    deleteActionRow(Number(d.dataset.alDelrow), d);
  });
})();
/* 点「日志以外」的空白处退出删除模式（表格内任意位置都不退出，符合用户口径）。 */
document.addEventListener("click", (e) => {
  if (!AL_DEL_MODE) return;
  if (e.target.closest && (e.target.closest("#lg-actions") || e.target.closest("#alc-del"))) return;
  setAlDelMode(false);
});

/* ---------------- 备注浮层（动作日志「备注」列） ----------------
 * 点单元格里的「备注」按钮 → 在按钮下方弹出一个浮层：
 *   · 该条动作的备注正文（无内容显示「（无备注）」）；
 *   · **该动作挂的全部 PDF** 逐条列出（点名字 → /api/attachment 流式回源预览）；
 *     每条右侧一个「×」可单独删除（两段式确认）；
 *   · 底部「上传PDF（可多选）」→ **追加**新附件，已上传的也能再传（同名覆盖内容）。
 * 2026-10-19 第三十五轮用户口径：「允许上传多个pdf，已上传的也能再上传」。
 * 浮层复用 #cq-pop 的定位/关闭基建，但用独立 DOM（al-note-pop），避免与列筛选面板抢状态。 */
function alNotePop() { return $("#al-note-pop"); }
function closeAlNotePop() {
  const p = alNotePop();
  if (p) { p.hidden = true; p.innerHTML = ""; }
  const b = document.querySelector(".al-note-btn.on");
  if (b) b.classList.remove("on");
}
/* 一条动作的附件列表（`attachment` 列 `;` 分隔，与后端 ATTACH_SEP 同口径）。 */
function alAttList(x) {
  const raw = String((x && x.attachment) || "").trim();
  if (!raw) return [];
  const out = [];
  raw.split(";").forEach(s => { const n = s.trim(); if (n && out.indexOf(n) < 0) out.push(n); });
  return out;
}
function openAlNotePop(i) {
  const x = AL_ROWS[i];
  const pop = alNotePop();
  if (!x || !pop) return;
  const btn = document.querySelector(`.al-note-btn[data-al-note="${i}"]`);
  if (!btn) return;
  const note = String(x.note || "").trim();
  const atts = alAttList(x);
  const attHtml = atts.length
    ? atts.map((n, k) =>
        `<div class="al-att-row"><a href="${esc(alAttUrl(x, n))}" target="_blank" rel="noopener" title="点击预览/下载">${esc(n)}</a>`
        + `<button type="button" class="al-att-del" data-al-attdel="${k}" title="删除这个附件">×</button></div>`).join("")
    : `<div class="al-att-row"><span class="muted">（无附件）</span></div>`;
  pop.innerHTML = `<div class="cq-pop-head"><span class="cq-pop-title">备注</span>`
    + `<button type="button" class="cq-pop-x" data-al-close aria-label="关闭">×</button></div>`
    + `<div class="al-note-body">${note ? esc(note).replace(/\n/g, "<br>") : '<span class="muted">（无备注）</span>'}</div>`
    + `<div class="al-note-atts"><div class="al-atts-hd">附件（${atts.length}）</div>${attHtml}</div>`
    + `<div class="al-note-acts">`
    +   `<button type="button" class="btn small" data-al-upload>上传PDF（可多选）</button>`
    +   `<span class="muted" data-al-atip></span>`
    + `</div>`;
  pop.hidden = false;
  // 贴着按钮下方弹出（右边界不超出视口）
  const r = btn.getBoundingClientRect();
  const w = pop.offsetWidth || 320;
  const left = Math.min(Math.max(8, Math.round(r.left)), Math.max(8, window.innerWidth - w - 8));
  pop.style.top = Math.round(r.bottom + 6) + "px";
  pop.style.left = left + "px";
  btn.classList.add("on");
  pop.querySelector("[data-al-close]").addEventListener("click", closeAlNotePop);
  const up = pop.querySelector("[data-al-upload]");
  if (up) up.addEventListener("click", () => alAttachUpload(i));
  pop.querySelectorAll("[data-al-attdel]").forEach(b => {
    b.addEventListener("click", () => alAttachDeleteOne(i, atts[Number(b.dataset.alAttdel)], b));
  });
}

/* 已有动作：追加上传附件（**可多选**，一次选多个逐个上传；同名覆盖、不重复占位）。
 * 2026-10-19 第三十五轮用户口径：「允许上传多个pdf，已上传的也能再上传」。 */
async function alAttachUpload(i) {
  const x = AL_ROWS[i];
  if (!x) return;
  const tip = alNotePop() && alNotePop().querySelector("[data-al-atip]");
  const picks = await readPdfPicks();
  if (!picks.length) return;
  const okN = [], failN = [];
  for (let k = 0; k < picks.length; k++) {
    const p = picks[k];
    if (tip) tip.textContent = `上传中 ${k + 1}/${picks.length}…`;
    try {
      const r = await api("/api/attachment_upload", {
        action_id: x.action_id, file_name: p.name, file_b64: p.b64,
        pool: (x.pool === "main" ? "main" : "ledger"),
      });
      if (!r.ok) throw new Error(r.error || "上传失败");
      okN.push(r.file_name);
    } catch (e) { failN.push(p.name + "（" + e.message + "）"); }
  }
  if (okN.length) toast("已上传 " + okN.length + " 个附件：" + okN.join("、"), "ok");
  if (failN.length) toast("上传失败：" + failN.join("；"), "err");
  await loadActionsTable();
  openAlNotePop(i);                       // 重开浮层，立刻看到新附件列表
}

/* 已有动作：删除**其中一个**附件——两段式（× → 确认，4 秒内再点真删）。 */
let _alDelTimer = null;
async function alAttachDeleteOne(i, name, btn) {
  const x = AL_ROWS[i];
  if (!x || !name) return;
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "确认";
    btn.classList.add("danger-on");
    clearTimeout(_alDelTimer);
    _alDelTimer = setTimeout(() => {
      btn.dataset.armed = ""; btn.textContent = "×"; btn.classList.remove("danger-on");
    }, 4000);
    return;
  }
  clearTimeout(_alDelTimer);
  btn.disabled = true; btn.textContent = "…";
  try {
    const r = await api("/api/attachment_delete", {action_id: x.action_id, file_name: name,
      pool: (x.pool === "main" ? "main" : "ledger")});
    if (!r.ok) throw new Error(r.error || "删除失败");
    toast("附件已删除：" + name, "ok");
    await loadActionsTable();
    openAlNotePop(i);
  } catch (e) {
    btn.disabled = false; btn.dataset.armed = ""; btn.textContent = "×";
    btn.classList.remove("danger-on");
    toast(e.message, "err");
  }
}

/* 附件下载/查看地址（服务端 /api/attachment?action=<id>&pool=<池> 流式回源）。
 * 池取自该行数据自带的 x.pool（loadActionsTable 按池拉取时写入），保证与所在行同池。 */
function alAttUrl(x, att) {
  const pool = (x && x.pool) === "main" ? "main" : "ledger";
  return "/api/attachment?action=" + encodeURIComponent(x.action_id)
    + "&name=" + encodeURIComponent(att) + "&pool=" + pool;
}
/* ============ 新增合同登记（卡片全量渲染 · 2026-10-17 用户口径） ============
 * 用户原话：「这两个栏也是导入表的表头映射，现在缺失了很多栏」→「都改成可填的」。
 * 本卡栏目＝**导入表全量表头**（GET /api/import_fields），台账已扩列到源表全量表头 →
 * 18 栏**全部可填**，登记时一并写入台账；不再有只读展示栏。
 * 顺序沿用源表列序（与用户对照那张表逐栏核对）。
 * ⚠️ 台账 schema 已由 17 列扩为 29 列（含序号/项目类型/各金额/回款率/开票笔数/片区…）。 */
let CT_SPECS = [];      // 导入表全量表头规格
// 2026-11-23：片区改为**动态字典** —— 候选值来自合同数据里出现过的值（后端 `_zone_values()`
// 实时算），所以首屏不再内置固定 8 项。空数组就是"还没有任何片区"。
let ZONES_LIST = [];
// 省 / 市 / 区 的候选（2026-12-09）：与片区同款可填下拉，候选来自已有合同，
// 输入新值也不算错 —— 这三列本来就是自由文本，导入时也不做校验。
let PROV_LIST = [], CITY_LIST = [], DIST_LIST = [];
/* 从当前已加载的合同里收一遍省市区取值。去空、去重、按拼音/字面排序。 */
function refreshGeoLists() {
  const pick = (k) => {
    const set = new Set();
    [].concat(CONTRACTS || [], POOL_CONTRACTS || []).forEach(c => {
      const v = String((c || {})[k] || "").trim();
      if (v) set.add(v);
    });
    return Array.from(set).sort((a, b) => a.localeCompare(b, "zh"));
  };
  PROV_LIST = pick("province");
  CITY_LIST = pick("city");
  DIST_LIST = pick("district");
}
let CT_VALUES = {};     // 各栏当前输入值

/* ================= 片区选择器（2026-11-23） =================
 * 为什么不用原生 `<input list=datalist>`：候选只在聚焦/输入时才冒出来，用户看不到有哪些片区，
 * 得先点进去才知道 —— 就是「要手动过去才显示」。这里自己做：按钮常显当前值，点开就是完整列表，
 * 列表顶部还能直接输入新片区（片区是动态字典，输入即新建）。
 * 单选（新增登记 / 台账修改）与多选（设置页账号片区）共用同一套 DOM + 事件委托。
 */
/* 通用版（2026-12-09）：省 / 市 / 区 / 片区都用同一套交互 ——
 * 按钮常显当前值，点开是完整候选，顶部可直接输入新值（回车即新建）。
 * 片区是动态字典，省市区同理：候选来自已有数据，输入新值不算错。 */
function comboPickerHtml(opts) {
  const o = opts || {};
  const v = String(o.value || "");
  const list = (o.list || []).slice();
  if (v && list.indexOf(v) < 0) list.unshift(v);
  const empty = o.emptyLabel == null ? "（留空）" : o.emptyLabel;
  return `<div class="zp" data-zp="1" data-zp-attr="${esc(o.attr || "zone")}"`
    + ` data-zp-empty="${esc(empty)}">`
    + `<button type="button" class="zp-btn" data-zp-btn aria-expanded="false">`
    + `<span data-zp-text>${esc(v || empty)}</span><i class="zp-ar">▾</i></button>`
    + `<div class="zp-pop" data-zp-pop hidden>`
    + `<input type="search" class="zp-new" data-zp-new autocomplete="off"`
    + ` placeholder="${esc(o.placeholder || "输入新值，回车新建")}">`
    + `<div class="zp-list" data-zp-list>`
    + `<button type="button" class="zp-item" data-zp-val="">${esc(empty)}</button>`
    + list.map(z => `<button type="button" class="zp-item" data-zp-val="${esc(z)}">${esc(z)}</button>`).join("")
    + `</div></div>`
    + `<input type="hidden" id="${esc(o.id || "")}" ${esc(o.attr || "zone")}-field="${esc(o.key || "zone")}"`
    + ` value="${esc(v)}">`
    + `</div>`;
}

function zonePickerHtml(domId, value, dataAttr, extraAttr) {
  const v = String(value || "");
  const list = ZONES_LIST.slice();
  if (v && list.indexOf(v) < 0) list.unshift(v);        // 当前值不在数据里也要能看到它
  return `<div class="zp" data-zp="1">`
    + `<button type="button" class="zp-btn" data-zp-btn aria-expanded="false">`
    + `<span data-zp-text>${esc(v || "（无片区）")}</span><i class="zp-ar">▾</i></button>`
    + `<div class="zp-pop" data-zp-pop hidden>`
    + `<input type="search" class="zp-new" data-zp-new autocomplete="off"`
    + ` placeholder="输入新片区，回车新建；留空表示无片区">`
    + `<div class="zp-list" data-zp-list>`
    + `<button type="button" class="zp-item" data-zp-val="">（无片区）</button>`
    + list.map(z => `<button type="button" class="zp-item" data-zp-val="${esc(z)}">${esc(z)}</button>`).join("")
    + `</div></div>`
    + `<input type="hidden" id="${esc(domId)}" ${dataAttr}="zone"${extraAttr || ""} value="${esc(v)}">`
    + `</div>`;
}

/* 多选版：已选显示成标签，展开列表逐项勾选；隐藏 checkbox 保持原有收集逻辑不变。
 * `attr` 决定隐藏 checkbox 的属性名（老代码分别用 data-uzone / data-nzone 收集），
 * `uid` 为空时不写 data-uuid（新建账号那块按属性名收集，不需要行 id）。 */
function zoneMultiHtml(uid, selected, attr) {
  const a = attr || "uzone";
  const sel = (selected || []).slice();
  const list = ZONES_LIST.slice();
  sel.forEach(z => { if (list.indexOf(z) < 0) list.push(z); });   // 已绑定但暂时没合同用
  if (!list.length) {
    return '<span class="muted">还没有片区：导入带「所属片区」列的表之后，这里会自动出现</span>';
  }
  const label = sel.length ? sel.join("、") : "（未选）";
  return `<div class="zp zp-multi" data-zp="1" data-zp-multi="1" data-zp-attr="${esc(a)}">`
    + `<button type="button" class="zp-btn" data-zp-btn aria-expanded="false">`
    + `<span data-zp-text>${esc(label)}</span><i class="zp-ar">▾</i></button>`
    + `<div class="zp-pop" data-zp-pop hidden>`
    + `<input type="search" class="zp-new" data-zp-new autocomplete="off" placeholder="输入新片区，回车添加">`
    + `<div class="zp-list" data-zp-list>`
    + list.map(z => `<button type="button" class="zp-item" data-zp-mval="${esc(z)}" `
        + `data-on="${sel.indexOf(z) >= 0 ? 1 : 0}">${esc(z)}</button>`).join("")
    + `</div></div>`
    + list.map(z => `<input type="checkbox" data-${a}="${esc(z)}"`
        + (uid ? ` data-uuid="${esc(uid)}"` : "") + ` hidden`
        + (sel.indexOf(z) >= 0 ? " checked" : "") + `>`).join("")
    + `</div>`;
}

/* 收起所有下拉（点空白、按 Esc、或打开另一个时用）。 */
function zpCloseAll(except) {
  document.querySelectorAll("[data-zp-pop]").forEach(function (p) {
    if (p !== except) p.hidden = true;
  });
}

/* 在一个多选 picker 里按值找隐藏 checkbox（值可能含引号，不用拼选择器，直接遍历）。 */
function zpBoxOf(zp, val, attr) {
  const boxes = Array.from(zp.querySelectorAll("input[type=checkbox]"));
  for (let i = 0; i < boxes.length; i++) {
    const b = boxes[i];
    if ((b.dataset[attr || "uzone"] || "") === val) return b;
  }
  return null;
}

function zpPick(single, val) {
  const zp = single.closest("[data-zp]");
  if (!zp) return;
  if (zp.dataset.zpMulti === "1") {
    // 多选：切换勾选，不收起（要能连点几个）
    const box = zpBoxOf(zp, val, zp.dataset.zpAttr || "uzone");
    if (!box) return;
    box.checked = !box.checked;
    single.dataset.on = box.checked ? "1" : "0";
    // 页面别处的 change 监听（如新建账号那块按 data-nzone 收值）靠事件驱动，必须派发出去。
    box.dispatchEvent(new Event("change", { bubbles: true }));
    zpSyncText(zp);
    return;
  }
  const hidden = zp.querySelector("input[type=hidden]");
  if (hidden) {
    hidden.value = val;
    // 页面别处按 input 事件打「已改动」标记（台账修改卡的 ●），选中后要派发出去。
    hidden.dispatchEvent(new Event("input", { bubbles: true }));
  }
  zpSyncText(zp);
  const pop = zp.querySelector("[data-zp-pop]");
  if (pop) pop.hidden = true;
  const btn = zp.querySelector("[data-zp-btn]");
  if (btn) btn.setAttribute("aria-expanded", "false");
}

/* 按钮上显示的文字：单选=当前值，多选=已选列表。 */
function zpSyncText(zp) {
  if (!zp || !zp.querySelector) return;
  const txt = zp.querySelector("[data-zp-text]");
  if (!txt) return;
  if (zp.dataset.zpMulti === "1") {
    const a = zp.dataset.zpAttr || "uzone";
    const sel = Array.from(zp.querySelectorAll("input[type=checkbox]"))
      .filter(b => b.checked).map(b => b.dataset[a] || "");
    txt.textContent = sel.length ? sel.join("、") : "（未选）";
    return;
  }
  const hidden = zp.querySelector("input[type=hidden]");
  // 空值文案跟着各自的下拉走（2026-12-09）：片区是「（无片区）」，省/市/区 是「（留空）」。
  // 原来这里写死「（无片区）」，省和市也跟着显示"无片区"，语义是错的。
  txt.textContent = (hidden && hidden.value) || zp.dataset.zpEmpty || "（无片区）";
}

/* 按隐藏 checkbox 重刷多选面板的勾选样式 + 按钮文字。
 * 有些逻辑会绕过点击直接改 .checked（项目负责人只能选一个片区），
 * 那种情况不会派发 change，得手动刷一次，否则面板上的 ✓ 与真实值不一致。 */
function zpRefresh(zp) {
  if (!zp || !zp.querySelectorAll) return;
  const a = zp.dataset.zpAttr || "uzone";
  const on = {};
  Array.from(zp.querySelectorAll("input[type=checkbox]")).forEach(function (b) {
    if (b.checked) on[b.dataset[a] || ""] = 1;
  });
  Array.from(zp.querySelectorAll("[data-zp-mval]")).forEach(function (it) {
    it.dataset.on = on[it.dataset.zpMval] ? "1" : "0";
  });
  zpSyncText(zp);
}

/* 下拉面板的定位：一律 fixed + 按按钮实测坐标摆放。
 * 为什么不用 CSS 的 top:100%：账号表的片区下拉在 `.scroll`（overflow:auto）里，
 * 绝对定位会被容器裁掉、只露半截。fixed 相对视口，不受容器裁剪。 */
function zpPlace(pop, btn) {
  const r = btn.getBoundingClientRect();
  const w = Math.max(Math.round(r.width), 220);
  const vh = window.innerHeight, vw = window.innerWidth;
  pop.style.position = "fixed";
  pop.style.width = w + "px";
  pop.style.left = Math.max(8, Math.min(Math.round(r.left), vw - w - 8)) + "px";
  pop.hidden = false;                                  // 先显示才量得到高度
  const h = Math.min(pop.offsetHeight || 260, 320);
  const below = vh - r.bottom;
  const top = (below < h + 12 && r.top > h + 12) ? (r.top - h - 4) : (r.bottom + 4);
  pop.style.top = Math.max(8, Math.min(top, vh - h - 8)) + "px";
  pop.style.maxHeight = Math.min(320, vh - 24) + "px";
}

document.addEventListener("click", function (e) {
  const t = e.target;
  if (!t || !t.closest) return;
  const btn = t.closest("[data-zp-btn]");
  if (btn) {
    const zp = btn.closest("[data-zp]");
    const pop = zp.querySelector("[data-zp-pop]");
    const wasOpen = pop && !pop.hidden;
    zpCloseAll(pop);
    if (pop) {
      pop.hidden = wasOpen;
      if (!wasOpen) zpPlace(pop, btn);
    }
    btn.setAttribute("aria-expanded", String(!wasOpen));
    if (!wasOpen) {
      const inp = pop && pop.querySelector("[data-zp-new]");
      if (inp) setTimeout(function () { inp.focus(); }, 0);
    }
    return;
  }
  const item = t.closest("[data-zp-val]");
  if (item) { zpPick(item, item.dataset.zpVal); return; }
  const mitem = t.closest("[data-zp-mval]");
  if (mitem) { zpPick(mitem, mitem.dataset.zpMval); return; }
  if (!t.closest("[data-zp]")) zpCloseAll(null);
});

// 页面/容器一滚，fixed 面板就跟按钮脱位了 —— 直接收起，比追着算位置可靠。
// 例外：滚的是面板自己的列表（[data-zp-pop] 内部），不能连自己也收起。
window.addEventListener("scroll", function (e) {
  const t = e && e.target;
  if (t && t.nodeType === 1 && t.closest && t.closest("[data-zp-pop]")) return;
  zpCloseAll(null);
}, true);
window.addEventListener("resize", function () { zpCloseAll(null); });

document.addEventListener("keydown", function (e) {
  if (e.key === "Escape") {
    // 有面下拉开着时，Esc 只收下拉，不要连着把外层弹窗（台账修改/新增登记）一起关掉。
    const opened = Array.prototype.slice.call(document.querySelectorAll("[data-zp-pop]"))
      .filter(function (p) { return !p.hidden; });
    zpCloseAll(null);
    if (opened.length) e.stopImmediatePropagation();
    return;
  }
  if (e.key !== "Enter") return;
  const inp = e.target && e.target.closest && e.target.closest("[data-zp-new]");
  if (!inp) return;
  e.preventDefault();
  const zp = inp.closest("[data-zp]");
  const v = inp.value.trim();
  if (!v) {                                   // 空回车 = 选「无片区」（单选）
    if (zp.dataset.zpMulti !== "1") zpPick(inp, "");
    return;
  }
  if (v.length > 32) { toast("片区名最多 32 字", "err"); return; }
  if (ZONES_LIST.indexOf(v) < 0) ZONES_LIST.push(v);   // 新值先进候选，重开下拉能看到
  if (zp.dataset.zpMulti === "1") {
    // 多选新建：造一个隐藏 checkbox 再勾上（属性名沿用本 picker 的 data-zp-attr）
    const a = zp.dataset.zpAttr || "uzone";
    let box = zpBoxOf(zp, v, a);
    if (!box) {
      const first = zp.querySelector("input[type=checkbox]");
      box = document.createElement("input");
      box.type = "checkbox"; box.hidden = true;
      box.dataset[a] = v;
      if (first && first.dataset.uuid) box.dataset.uuid = first.dataset.uuid;
      zp.appendChild(box);
      const listBox = zp.querySelector("[data-zp-list]");
      if (listBox) {
        const b = document.createElement("button");
        b.type = "button"; b.className = "zp-item";
        b.dataset.zpMval = v; b.dataset.on = "0";
        b.textContent = v;
        listBox.appendChild(b);
      }
    }
    box.checked = true;
    box.dispatchEvent(new Event("change", { bubbles: true }));
    inp.value = "";
    zpSyncText(zp);
    return;
  }
  zpPick(inp, v);
  inp.value = "";
});

/* ================= 新增登记：逐字段生成输入控件 ================= */
/* 新增登记里的附件列（2026-12-01）：**先选文件、登记成功后再上传**。
 * 原因：登记前还没有合同编号，附件没有归属；先暂存在内存里，提交成功后按新编号归档。 */
let CT_FILES = {};          // { 列key: [File, ...] }
function ctAttachHtml(f) {
  const files = CT_FILES[f.key] || [];
  const txt = files.length
    ? files.map(function (x) { return esc(x.name); }).join("、")
    : '<span class="muted">还没有选择文件</span>';
  return '<div class="field ed-att-field">'
    + '<label class="f">' + esc(f.label) + '</label>'
    + '<div class="row" style="gap:8px;align-items:center">'
    + '<button type="button" class="btn small" data-ct-att-up="' + esc(f.key) + '">选择文件</button>'
    + '<span class="muted">PDF / Word / Excel（登记成功后自动归档到该合同）</span>'
    + '</div>'
    + '<div class="ed-att-list" data-ct-att-list="' + esc(f.key) + '">' + txt + '</div>'
    + '<input type="file" hidden multiple accept="' + ED_ATTACH_ACCEPT + '"'
    + ' data-ct-att-input="' + esc(f.key) + '">'
    + '</div>';
}

/* 一栏是不是省/市/区：先认 std，再认表头文字（动态列只有表头可用） */
function geoKindOf(f) {
  const std = String((f && f.std) || "").trim();
  if (std === "province" || std === "city" || std === "district") return std;
  const lab = String((f && f.label) || "").trim();
  if (lab === "省" || lab === "省份") return "province";
  if (lab === "市" || lab === "城市") return "city";
  if (lab === "区" || lab === "区县") return "district";
  return "";
}

function ctFieldHtml(f) {
  // 2026-11-06 用户口径：「所有栏都不是必填项」—— 连名称也不标星号了。
  // 名称留空时服务端会自动命名成「未登记-<编号>」，不会出现空标题行。
  const req = "";
  // 2026-12-01：附件列 → 与「台账修改」同款的选择文件按钮；登记成功后自动归档到新合同
  if (/附件/.test(String(f.label || ""))) return ctAttachHtml(f);
  // 2026-12-01：日期列 → 日历选择器（与开票节点/台账修改同一套 .dt-wrap）
  if (edIsDateField(f.key, f.label || "", "")) {
    return `<div class="field"><label class="f">${esc(f.label)}${req}</label>`
      + `<span class="dt-wrap"><input id="ct-in-${esc(f.key)}" type="date" data-ct-field="${esc(f.key)}"></span></div>`;
  }
  // 2026-11-23：片区 = 固定式可填下拉（不是 datalist，候选常显）。候选是数据里已有片区，
  // 也能直接输入新值 —— 存进合同后后端 `_zone_values()` 下次就把它算进候选，设置页自动同步。
  if (f.key === "zone") {
    return `<div class="field"><label class="f">${esc(f.label)}${req}</label>`
      + zonePickerHtml("ct-in-zone", "", "data-ct-field")
      + `</div>`;
  }
  // 2026-12-09：省 / 市 / 区 改成与片区同款的可填下拉（候选来自已有数据，也能直接输入新值）。
  // ⚠️ 这三栏在本池是**动态列**（key 是 x6/x7/x8，std 为空），只能按表头文字认，
  // 按 key 或 std 匹配都会漏掉（实测第一版就是因此一个下拉都没出来）。
  const _geo = geoKindOf(f);
  if (_geo) {
    const cfg = { province: [PROV_LIST, "输入新省份，回车新建"],
                  city: [CITY_LIST, "输入新城市，回车新建"],
                  district: [DIST_LIST, "输入新区，回车新建"] }[_geo];
    return `<div class="field"><label class="f">${esc(f.label)}${req}</label>`
      + comboPickerHtml({ id: "ct-in-" + f.key, key: f.key, attr: "data-ct-field",
                          value: "", list: cfg[0], placeholder: cfg[1], emptyLabel: "（留空）" })
      + `</div>`;
  }
  const ph = {
    name: "项目/合同名称", counterparty: "甲方（业主）全称",
    amount: "如 860000", sign_date: "YYYY-MM-DD",
    acceptance_date: "YYYY-MM-DD（条例第10条起算点）",
    progress: "如 在建 / 已完工有竣工报告 / 项目已完结",
    cp_type: "如 ORGAN / PUBLIC_INST / LARGE_ENT / SME",
    delivery_date: "YYYY-MM-DD", pay_term_days: "如 60",
    dispute_clause: "如 LITIGATION / ARBITRATION",
    status: "如 ACTIVE / CLOSED",
    seq: "如 1", proj_type: "如 监理 / 全过程",
    amount_all: "如 860000", amount_cy: "如 860000",
    paid_amount: "如 300000", invoice_unpaid: "如 0",
    unpaid_by_contract: "如 560000", unpaid_by_invest: "如 560000",
    collect_rate: "如 0.3488（小数）", collect_rate_actual: "如 0.3487（小数）",
    invoice_count: "如 12", zone: "如 本部 / 大鹏",
  }[f.key] || "";
  // 2026-10-23 用户口径：「（name）（counterparty）这些都是啥」——内部键名对业务人员是噪音，
  // 不再显示在标签后面。需要认键名的场合（导表核对）在「更多栏目」里看 placeholder 即可。
  return `<div class="field">`
    + `<label class="f">${esc(f.label)}${req}</label>`
    + `<input id="ct-in-${esc(f.key)}" data-ct-field="${esc(f.key)}" autocomplete="off"`
    + (ph ? ` placeholder="${esc(ph)}"` : "") + `></div>`;
}

/* 拉全量表头并重建本卡表单（首屏 + 切池都走这里）。 */
let POOL_EXT_COLS = { ledger: {contracts: [], receivables: []}, main: {contracts: [], receivables: []} };

async function ctLoadFields(keep) {
  const box = $("#ct-fields");
  if (!box) return;
  try {
    // 2026-10-23：按**当前选池**拉表头。原来固定拉润达池那份，
    // 选「晨越池」时栏位还是润达池的（用户实测指出）。
    const d = await api("/api/import_fields?pool=" + encodeURIComponent(ctPoolNow()));
    if (!d.ok) throw new Error(d.error || "读取导入表表头失败");
    // 2026-10-20：只渲染可填写回的栏（标准列 + 动态列），容错只读列（editable=false）不进登记表单。
    CT_SPECS = (Array.isArray(d.fields) ? d.fields : []).filter(f => f.editable !== false);
    // 2026-10-23：片区固定 8 项（后端 /api/import_fields 的 zones）—— 下拉渲染用
    // 2026-11-23：片区动态字典 —— 空数组也是合法结果（企业还没导入过带片区的合同），
    // 所以无条件覆盖，不再"空了就保留内置 8 项"。
    if (Array.isArray(d.zones)) ZONES_LIST = d.zones.slice();
    // 双池动态列：保存后端按池返回的动态列（合同登记 / 台账修改共用，2026-10-20）。
    POOL_EXT_COLS = d.pool_extra_cols || POOL_EXT_COLS;
    const keepVal = keep ? Object.assign({}, CT_VALUES) : {};
    renderCtFields(keepVal);
    // 2026-11-10：只读身份会把「新增合同」整卡移除；api 返回时卡可能已经不在，
    // 直接取 #ct-tip 会抛 TypeError（实测：领导/片区/负责人登录后台账页报错）。
    const _tip1 = $("#ct-tip");
    if (_tip1) _tip1.textContent = `栏目＝导入表全量表头（当前池 ${CT_ACTIVE_SPECS.length} 栏，全部可填写回）`
      + `；来源 ${d.source || "—"}。登记后立刻写入${poolName("ledger")}（不建档案目录），编号自动顺延`;
  } catch (e) {
    // 取不到表头 → 退回 5 栏硬骨架（保证登记功能永远可用）
    CT_SPECS = [
      {key: "name", label: "项目/合同名称", std: "name", editable: true},
      {key: "counterparty", label: "甲方（业主）全称", std: "counterparty", editable: true},
      {key: "amount", label: "合同金额（元）", std: "amount", editable: true},
      {key: "sign_date", label: "签订日期", std: "sign_date", editable: true},
      {key: "acceptance_date", label: "验收合格日", std: "acceptance_date", editable: true},
    ];
    renderCtFields({});
    const _tip2 = $("#ct-tip");
    if (_tip2) _tip2.textContent = "表头读取失败（" + e.message + "），已退回默认 5 栏";
  }
}

/* 当前池生效的字段规格（2026-10-21 修复：切池后字段栏必须跟着池换）。
 * · 标准栏（f.std 非空）两池一致；
 * · 动态列每池各一份（后端 /api/import_fields 的 pool_extra_cols.contracts）：
 *   润达池 = x1…x31（档案编号/项目概况…），晨越池 = 无动态列（只有 29 标准栏）。
 * · 只影响「新增合同登记」卡的表单；提交时也只送当前池实际存在的栏。 */
let CT_ACTIVE_SPECS = [];
function ctPoolNow() { return ($("#ct-pool") || {}).value || "ledger"; }
function ctSpecsForPool(pool) {
  // 2026-11-06 修「登记卡只露 11 栏」：原来这里 `filter(f => f.std)` 把**动态列全过滤掉**，
  // 再拿 POOL_EXT_COLS[pool].contracts 去补 —— 那个源在库模式下读池根、恒为空，
  // 于是 47 栏只剩 11 个标准列。后端 /api/import_fields 现在已经按池/库返回完整栏位
  //（标准列 + 动态列，按源表原序），这里直接用，不再二次拆分。
  // 2026-12-09 用户口径：登记卡**不再开放「所属片区」** —— 片区＝区，只留「区」一栏。
  // 后端 zone 字段仍在（权限按它过滤），提交时由「区」自动补齐，见 ctCollect。
  const specs = (CT_SPECS || []).filter(f => f.editable !== false
    && f.key !== "zone" && String(f.std || "") !== "zone"
    && String(f.label || "").trim() !== "所属片区");
  /* 2026-12-09 用户口径（截图）：晨越池新增登记报「请先选择所属片区」，可表单里根本没有这一栏
   * —— 晨越池的源表头里没有「区」列，district 不在 specs 里，zone 就永远补不出来。
   * 所以这里兜底：**任何池只要没有「区」栏，就强制补一栏「区」**（可填下拉，能选也能新建）。
   * 提交时 ctCollect 会把它的值同时写进 zone（片区＝区，一对一），后端校验就过了。 */
  if (!specs.some(function (f) { return geoKindOf(f) === "district"; })) {
    specs.unshift({ key: "__district", label: "区", kind: "list", std: "district" });
  }
  return specs;
}

/* 2026-10-23 用户口径（第二次纠正，覆盖同日早些时候的硬编码白名单）：
 * 「新增的手动合同栏里面的内容就按池里的来，池里的表头是动态的对不对」。
 * → 登记卡的栏 = **当前池实际表头**（标准栏 + 该池动态列），一律全渲染，
 *   **不在前端写死任何"该显示/该隐藏"的名单**。写死白名单会造成两套口径：
 *   池里加了一列、登记卡却不跟着出，又变成"表头和表单对不上"。
 *   真要砍列，砍的是池的列定义（后端），不是在这里藏。 */
function renderCtFields(keepVal) {
  const box = $("#ct-fields");
  if (!box) return;
  const keep = keepVal || {};               // 无参调用也不炸（切池/重绘都可能不传）
  try { refreshGeoLists(); } catch (e) {}   // 省市区候选跟着数据走
  CT_ACTIVE_SPECS = ctSpecsForPool(ctPoolNow());
  // 纯映射：本池导入表头映射到什么就出什么；没导入 = 空（不做全量兜底）
  box.innerHTML = CT_ACTIVE_SPECS.length
    ? CT_ACTIVE_SPECS.map(ctFieldHtml).join("")
    : '<div class="field" style="grid-column:1/-1"><span class="muted">'
      + '当前池还没有导入表头 —— 先把源表导进来，这里会按那张表的表头原样生成栏目。</span></div>';
  // 回填保留值（切池时不丢用户已敲的字；对方池没有的栏自然丢弃）
  CT_ACTIVE_SPECS.forEach(f => {
    const el = $(`#ct-in-${f.key}`);
    if (el && keep[f.key] != null) el.value = keep[f.key];
  });
  // 片区是隐藏 input + 按钮显字，改 value 后要把按钮文字一起刷新，否则显示还是「无片区」。
  box.querySelectorAll("[data-zp]").forEach(zpSyncText);
  CT_VALUES = {};
  CT_ACTIVE_SPECS.forEach(f => { const el = $(`#ct-in-${f.key}`); CT_VALUES[f.key] = el ? el.value : ""; });
  // 2026-12-01：日期栏绑定日历组件（与开票节点/台账修改同一套）
  try { bindDatePlaceholder(box); } catch (e) {}
}

/* 收集本卡所有栏的输入（全栏参与提交，登记时一并写台账）。 */
function ctCollect() {
  const out = {};
  CT_ACTIVE_SPECS.forEach(f => {
    const el = $(`#ct-in-${f.key}`);
    out[f.key] = el ? String(el.value || "").trim() : "";
  });
  // 2026-12-09：登记卡不开放「所属片区」，但它仍是权限过滤的字段 ——
  // 统一由「区」补齐（片区＝区，一对一）。留空就是无片区，与旧口径一致。
  // 「区」在不同池可能是动态列（x8），所以按 geoKindOf 找，不写死 key。
  const dSpec = CT_ACTIVE_SPECS.find(f => geoKindOf(f) === "district");
  const dVal = dSpec ? String(out[dSpec.key] || "").trim() : "";
  if (dVal) {
    if (!String(out.district || "").trim()) out.district = dVal;   // 区列本身也补上
    if (!String(out.zone || "").trim()) out.zone = dVal;           // 片区＝区，权限字段跟着走
  }
  delete out.__district;      // 虚拟栏只是界面占位，不往后端传
  return out;
}

/* 删除卡：输入即检索（沿用台账修改那套归一化，别另起一套） */
(function bindDelSearch() {
  const q = $("#del-search-q");
  if (!q) return;
  q.addEventListener("input", delRenderMenu);
  q.addEventListener("focus", delRenderMenu);
  q.addEventListener("keydown", (e) => { if (e.key === "Escape") delRenderMenu(); });
  const ask = $("#del-ask");
  if (ask) ask.addEventListener("click", delAsk);
  const by = $("#del-search-by");
  if (by) by.addEventListener("change", () => {
    q.placeholder = by.value === "cid" ? "输入档案编号…" : "输入项目名称关键字…";
    delRenderMenu();
  });
  document.addEventListener("click", (e) => {
    const box = $("#del-search-menu");
    if (box && !box.hidden && !e.target.closest("#del-srch-wrap")) box.hidden = true;
  });
})();

$("#ct-submit").addEventListener("click", async () => {
  const pool = ($("#ct-pool") || {}).value || "ledger";   // 选择池：任意池
  // 2026-10-16 用户口径：合同编号框已删除 —— 登记时由服务端按已有顺序自动往后加编号
  // （润达池 CY-####；晨越池 num1、num2…）。前端不再传 contract_id。
  // 2026-10-17 用户口径：两卡都按导入表全量表头露栏、全栏可填 → 提交送**全部 18 栏**，
  //   服务端按台账真实列（CONTRACT_COLS 29 列）落盘；金额/整数/日期列自动归一化。
  const body = ctCollect();
  body.pool = pool;                 // 2026-11-10：登记落到所选池（含企业自建池）
  /* 2026-12-01 QA：三栏全空也能提交，会生成一条「未登记-XXX / 金额空」的合同，
   * 而系统**没有删除合同的入口**，只能进库删。11-06 的「所有栏都不是必填」口径不改，
   * 但全空时加一道二次确认，挡住误点。 */
  if (!String(body.name || "").trim()
      && !String(body.counterparty || "").trim()
      && !String(body.amount || "").trim()) {
    const _go = await dlgAsk({
      title: "登记一份空合同？",
      msg: "项目名称、甲方、金额都还没填。\n\n登记后会得到一条「未登记-XXX」的空合同，"
         + "而系统没有删除合同的入口（只能进数据库删）。确定要创建吗？",
      confirmText: "仍然登记",
      danger: true,
    });
    if (_go === null) return;
  }
  try {
    const r = await api(pool === "main" ? "/api/rm_contracts" : "/api/contracts", body);
    if (!r.ok) throw new Error(r.error);
    const poolCn = poolName(pool);
    // 显示口径：润达池编号走 contractLabel（CY-0007 → 7）；晨越池 num 体系不匹配 CY 规则 → 原样返回
    const shown = pool === "main" ? r.contract_id : contractLabel(r.contract_id);
    $("#ct-tip").textContent = `已登记到${poolCn}：已自动分配编号「${shown}」`;
    toast(`合同已登记（${poolCn}）`, "ok");
    CT_ACTIVE_SPECS.forEach(f => {
      const el = $(`#ct-in-${f.key}`);
      if (el) el.value = "";
    });
    CT_VALUES = {};
    // 2026-12-01：登记成功后把「选择文件」暂存的附件按新合同编号归档（失败不影响登记本身）
    const _fkeys = Object.keys(CT_FILES).filter(function (k) { return (CT_FILES[k] || []).length; });
    if (_fkeys.length) {
      let okN = 0, badN = 0;
      for (const fk of _fkeys) {
        for (const file of CT_FILES[fk]) {
          try { await contractAttachUpload(r.contract_id, pool, fk, file); okN++; }
          catch (e) { badN++; }
        }
      }
      CT_FILES = {};
      _fkeys.forEach(function (fk) {
        const lb = document.querySelector('[data-ct-att-list="' + CSS.escape(fk) + '"]');
        if (lb) lb.innerHTML = '<span class="muted">还没有选择文件</span>';
      });
      toast("附件已归档 " + okN + " 个" + (badN ? `（失败 ${badN} 个）` : ""), badN ? "err" : "ok");
    }
    // 两池登记都影响首页 KPI（默认合算）；刷新对应池表与主档表
    // 2026-11-24：loadMainPool 不再反调动作留痕下拉（会与 ensurePoolContracts 递归）。
    // 登记到晨越池可能改变下拉选项，由调用处显式刷新一次。
    if (pool === "main") { await loadMainPool(); renderAcContractOptions(); loadLedger(); }
    else { loadLedger(); loadOverview(); }
  } catch (e) { $("#ct-tip").textContent = "登记失败：" + e.message; toast(e.message, "err"); }
});

if ($("#ct-pool")) $("#ct-pool").addEventListener("change", async () => {
  const main = $("#ct-pool").value === "main";
  // 2026-10-23：切池必须**重新拉该池的表头**再重建。
  // 原来只 renderCtFields(keep)，CT_SPECS 还是上一个池的 —— 栏位和池对不上。
  ctCollect();                 // 先把已敲的字收进 CT_VALUES
  await ctLoadFields(true);    // 带 ?pool= 重新取表头，内部按 CT_VALUES 回填
  $("#ct-tip").textContent = main
    ? `登记后写入${poolName("main")}（与${poolName("ledger")}对等，一并参与统计）；编号沿用源表自带编号，无编号则 num1、num2…`
    : `登记后立刻写入${poolName("ledger")}（不建实体档案目录）；编号按已有顺序自动顺延`;
});

/* ================= 台账修改模块（2026-10-16 用户要求） =================
 * 「字段也是同步导入的表格的，就是表头有的修改节点里面也有对应的栏」——
 *   栏目 = 该合同导入时实际映射到的标准列（由服务端 /api/edit_field_set 给出）。
 * 交互（用户逐条口径）：
 *   ① 点右侧 ▾ = 打开二级菜单，自己找对应选项；
 *   ② 点框内左侧空白 / 点已选文字 = 蓝色全选高亮该栏文字 + 开启搜索；
 *   ③ 点框内非 ▾ 处 = 开启搜索；输入文字 → 该栏候选里过滤出「搜索结果的二级菜单」；
 *   ④ 点目标结果 → 填进框；
 *   ⑤ **自动填充只发生在「项目名称」框**：选项目 → 其余栏自动回填该合同当前值；
 *   ⑥ 其余栏：只支持「搜索选择 + ▾ 菜单选择」，**不接受自由输入**（不在候选里的字写不进去）。
 * 保存：只把**改动过的栏** POST 回 /api/edit_row（未改栏保留台账原值）。
 * ⚠️ 顶层绑定一律带元素存在守卫 —— 缺守卫会在脚本加载时抛错、整页交互全废。 */
let ED_FIELDS = [];        // 可编辑栏的 key 列表（收集改动 / 保存只认这些）
let ED_ALL = [];           // 全量表头（含只读栏）—— 卡片全量渲染（2026-10-17）
let ED_EDIT_SPECS = [];    // ED_ALL 里 editable=true 的那些
let ED_LABELS = {};        // 栏名 → 中文标签
let ED_VALUES = {};        // 台账当前值（点「放弃改动」可整体还原）
let ED_OPTIONS = {};       // 每栏候选值
let ED_READONLY = {};      // 主键等只读列（只做回显）
let ED_DROPDOWN = null;    // 当前展开的菜单元素
let ED_IS_COMPOSING = false;
let edCurrentCid = "";     // 当前载入的合同编号
/* 载入序号：切池/换合同时会有多个 edLoadFields 并发在飞，**最后一个发起的才算数**，
 * 先发起但后返回的响应直接丢弃 —— 否则快速来回切池会把重名池的空值盖到主档卡上
 * （2026-10-17 真机自检复现：切 rm 再切回 main，只读栏全被池内空值覆盖）。 */
let ED_LOAD_SEQ = 0;

/* 候选过滤：子串、不区分大小写；空串 → 列出全部（点 ▾ 就是看全量） */
function edFilter(field, q) {
  const pool = ED_OPTIONS[field] || [];
  const s = String(q || "").trim().toLowerCase();
  if (!s) return pool.slice();
  return pool.filter(v => String(v).toLowerCase().includes(s));
}

/* 渲染某一栏的候选菜单。menu = .combo-menu 容器 */
function edRenderMenu(field, q) {
  const menu = document.querySelector(`.combo-menu[data-ed-field="${field}"]`);
  if (!menu) return;
  const list = edFilter(field, q);
  const cur = ($(`#ed-in-${field}`) || {}).value || "";
  if (!list.length) {
    menu.innerHTML = '<div class="muted" style="padding:8px 10px">该栏没有匹配的候选项' +
      '（本栏只允许从候选里选，不能自由输入）</div>';
    return;
  }
  const head = String(q || "").trim()
    ? `<div class="mi-sub" style="padding:6px 10px">搜索「${esc(String(q).trim())}」命中 ${list.length} 项</div>`
    : `<div class="mi-sub" style="padding:6px 10px">全部候选（${list.length} 项）</div>`;
  menu.innerHTML = head + list.slice(0, 300).map(v => {
    const on = String(v) === String(cur) ? " selected" : "";
    return `<button type="button" class="menu-item${on}" data-ed-pick="${esc(v)}" role="option">`
      + `${esc(v)}</button>`;
  }).join("");
}

function edCloseMenu() {
  if (!ED_DROPDOWN) return;
  ED_DROPDOWN.hidden = true;
  const caret = ED_DROPDOWN.parentElement.querySelector(".combo-btn");
  if (caret) { caret.classList.remove("active"); caret.setAttribute("aria-expanded", "false"); }
  ED_DROPDOWN = null;
}

/* 打开某一栏的二级菜单。只负责「打开」；「再点一次关闭」由调用方（▾）自行判断。
 * keepQuery=true  → 按框里现成的文字过滤（点框内继续搜索时用）
 * keepQuery=false → 列出该栏全部候选（点 ▾「自己去找」时用） */
function edOpenMenu(field, focusBox, keepQuery) {
  const menu = document.querySelector(`.combo-menu[data-ed-field="${field}"]`);
  if (!menu) return;
  edCloseMenu();
  menu.hidden = false;
  ED_DROPDOWN = menu;
  const caret = menu.parentElement.querySelector(".combo-btn");
  if (caret) { caret.classList.add("active"); caret.setAttribute("aria-expanded", "true"); }
  const box = $(`#ed-in-${field}`);
  edRenderMenu(field, keepQuery && box ? box.value : "");
  if (focusBox && box) { box.focus(); box.select(); }
}

/* 选中候选 → 填框 + 蓝色选中态；返回该栏是否发生了变化 */
function edPick(field, val) {
  const box = $(`#ed-in-${field}`);
  if (!box) return false;
  box.value = val;
  box.dataset.edPicked = "1";          // 来自候选选择（后续失焦时用它决定是否回退非法输入）
  edCloseMenu();
  edDot(field);
  if (field === "name") edAutoFill(val);
  edRefreshExtrasNote();
  return true;
}

/* 「项目名称」栏选中后：其余栏自动回填该合同当前值（用户口径：只在项目名称框触发） */
function edAutoFill(nameVal) {
  const cid = edCidOfName(nameVal);
  if (!cid) return;
  edLoadFields(cid, /*keepPool*/ true);
}

/* 按项目名称反查合同编号（台账池 / 主表池） */
function edCidOfName(nameVal) {
  const list = edPool() === "main" ? POOL_CONTRACTS : CONTRACTS;
  const hit = list.find(c => String(c.name) === String(nameVal));
  if (hit) return hit.contract_id;
  // 兜底：按名称大小写不敏感匹配
  const hit2 = list.find(c => String(c.name).toLowerCase() === String(nameVal).toLowerCase());
  return hit2 ? hit2.contract_id : "";
}

/* 改动标记：改过的栏在标签后打一个「●」 */
function edDot(field) {
  const lb = document.querySelector(`label.f[data-ed-label="${field}"]`);
  if (!lb) return;
  const val = ($(`#ed-in-${field}`) || {}).value;
  const base = ED_VALUES[field] == null ? "" : ED_VALUES[field];
  const dot = lb.querySelector(".ed-dot");
  if (!dot) return;
  dot.hidden = String(val == null ? "" : val) === String(base);
}

/* 保存改动时同步一下只读回显区标题（目前无额外动作，保留钩子便于后续扩展） */
function edRefreshExtrasNote() {}

/* 这一栏是不是「日期」栏（2026-12-01 用户口径：竣工报告时间、合同签订时间等一律用日历选择器）。
 * 判据：标准日期列（sign_date/acceptance_date/delivery_date/last_invoice_date），
 * 或列字典按表头名判定为 date。
 * ⚠️ 值不是完整 YYYY-MM-DD（如源表里只填了「2021-09」）时**不换成日期控件** ——
 *    date 控件表示不了半截日期，会显示成空，一保存就把原值抹掉了。 */
const ED_DATE_KEYS = ["sign_date", "acceptance_date", "delivery_date", "last_invoice_date"];
function edIsDateField(f, label, val) {
  const s = String(val == null ? "" : val).trim();
  if (s && !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  if (ED_DATE_KEYS.indexOf(f) >= 0) return true;
  return lgKindOf(label) === "date";
}

/* 附件列（2026-12-01 用户口径）：「其他附件（立项批复／成果文件／定案表／履约评价表）」这类列
 * 改成「上传文件」按钮；文件走 attach_store（COS / 本地自动选），列的值存**文件名列表**（`;` 分隔），
 * 台账、导出、文书读到的仍是同一列文本 —— 不新增字段、不改口径。 */
const ED_ATTACH_ACCEPT = ".pdf,.doc,.docx,.xls,.xlsx";
/* 该列的现值可能是源表里的占位符（`/`、`-`、`无`、`0`…），不是文件名 —— 一律滤掉，
 * 否则界面上会把 `/` 当成一个可下载的附件（本轮实测就渲染出一个叫 `/` 的链接）。 */
const ED_ATTACH_JUNK = ["/", "／", "-", "—", "－", "无", "0"];
function edAttachNames(val) {
  return String(val == null ? "" : val).split(";")
    .map(function (s) { return s.trim(); })
    .filter(function (s) { return s && ED_ATTACH_JUNK.indexOf(s) < 0; });
}
function edAttachHtml(f, label, val) {
  const names = edAttachNames(val);
  const list = names.length
    ? names.map(function (n) {
        return '<a class="ed-att-link" href="#" data-ed-att-open="' + esc(n) + '"'
          + ' data-ed-att-field="' + esc(f) + '" title="点击下载">' + esc(n) + "</a>";
      }).join("")
    : '<span class="muted">还没有上传文件</span>';
  return '<div class="field ed-att-field">'
    + '<label class="f" data-ed-label="' + esc(f) + '">' + esc(label) + '<span class="ed-dot" hidden title="已改动">●</span></label>'
    + '<div class="row" style="gap:8px;align-items:center">'
    + '<button type="button" class="btn small" data-ed-att-up="' + esc(f) + '">上传文件</button>'
    + '<span class="muted" data-ed-att-tip="' + esc(f) + '">请上传文件：PDF / Word / Excel（可多次上传）</span>'
    + "</div>"
    + '<div class="ed-att-list" data-ed-att-list="' + esc(f) + '">' + list + "</div>"
    + '<input type="file" hidden accept="' + ED_ATTACH_ACCEPT + '" data-ed-att-input="' + esc(f) + '">'
    + "</div>";
}

/* ===== 台账修改：检索区（2026-12-01 用户口径）=====
 * 两种检索方式**二选一**：项目名称 / 项目档案编号。
 * 输入关键字 → 弹出候选（最多 60 条，编号 + 名称一起显示）→ 点选载入该合同。
 * 为什么不做成一个「编号 · 名称」的合并搜索：用户明确要"二选一"，
 * 分开才能保证按编号检索时不会被名称里的数字误命中。
 */
function edSearchList() { return edPool() === "main" ? POOL_CONTRACTS : CONTRACTS; }
function edSearchNorm(s) {
  return String(s == null ? "" : s).toLowerCase().replace(/\s+/g, "");
}
function edSearchRender() {
  const menu = $("#ed-search-menu");
  if (!menu) return;
  const q = String(($("#ed-search-q") || {}).value || "").trim();
  const by = (($("#ed-search-by") || {}).value === "cid") ? "cid" : "name";
  const list = edSearchList();
  if (!list.length) {
    menu.innerHTML = '<div class="ed-srch-empty">本池还没有合同数据</div>';
    menu.hidden = false;
    return;
  }
  const nq = edSearchNorm(q);
  const hits = list.filter(function (c) {
    if (!nq) return true;
    const key = by === "cid" ? String(c.contract_id || "") : String(c.name || "");
    return edSearchNorm(key).indexOf(nq) >= 0;
  }).slice(0, 60);
  menu.innerHTML = hits.length
    ? hits.map(function (c) {
        return '<div class="menu-item ed-srch-item" data-ed-pick="' + esc(String(c.contract_id || "")) + '">'
          + '<span class="ed-srch-cid">' + esc(String(c.contract_id || "")) + "</span>"
          + '<span class="ed-srch-name">' + esc(String(c.name || "（无名称）")) + "</span></div>";
      }).join("")
    : '<div class="ed-srch-empty">没有匹配的合同</div>';
  menu.hidden = false;
}
function edSearchHide() {
  const menu = $("#ed-search-menu");
  if (menu) menu.hidden = true;
}
function edPickContract(cidStr) {
  const cid = String(cidStr || "").trim();
  if (!cid) return;
  edSearchHide();
  const q = $("#ed-search-q");
  if (q) q.value = cid;
  edLoadFields(cid, true);
}
/* 上传附件（PDF / Word / Excel）—— 2026-12-01 */
function edFileToB64(file) {
  return new Promise(function (resolve, reject) {
    const fr = new FileReader();
    fr.onload = function () {
      const s = String(fr.result || "");
      resolve(s.indexOf(",") >= 0 ? s.slice(s.indexOf(",") + 1) : s);
    };
    fr.onerror = function () { reject(new Error("读文件失败")); };
    fr.readAsDataURL(file);
  });
}
/* 合同附件的**唯一上传实现**（台账修改 / 新增登记 两处共用）—— 2026-12-01 */
async function contractAttachUpload(cid, pool, field, file) {
  const name = String((file && file.name) || "");
  if (!cid) throw new Error("缺少合同编号");
  if (!/\.(pdf|docx?|xlsx?)$/i.test(name)) throw new Error("只支持 PDF / Word / Excel");
  if (file.size > 64 * 1024 * 1024) throw new Error("文件太大（上限 64MB）");
  const b64 = await edFileToB64(file);
  const r = await api("/api/contract_attach_upload", {
    contract_id: cid, pool: pool, field: field, file_name: name, file_b64: b64,
  });
  if (!r.ok) throw new Error(r.error || "上传失败");
  return r;
}
async function edAttachUpload(field, file) {
  if (!file) return;
  if (!edCurrentCid) { toast("请先在上方检索并选中一个项目", "err"); return; }
  const name = String(file.name || "");
  if (!/\.(pdf|docx?|xlsx?)$/i.test(name)) { toast("只支持 PDF / Word / Excel", "err"); return; }
  if (file.size > 64 * 1024 * 1024) { toast("文件太大（上限 64MB）", "err"); return; }
  const tip = document.querySelector('[data-ed-att-tip="' + CSS.escape(field) + '"]');
  const oldTip = tip ? tip.textContent : "";
  if (tip) tip.textContent = "上传中…";
  try {
    const r = await contractAttachUpload(edCurrentCid, edPool(), field, file);
    if (!r.ok) throw new Error(r.error || "上传失败");
    ED_VALUES[field] = r.value || "";
    const listBox = document.querySelector('[data-ed-att-list="' + CSS.escape(field) + '"]');
    if (listBox) {
      const names = edAttachNames(r.value);
      listBox.innerHTML = names.length
        ? names.map(function (n) {
            return '<a class="ed-att-link" href="#" data-ed-att-open="' + esc(n) + '"'
              + ' data-ed-att-field="' + esc(field) + '" title="点击下载">' + esc(n) + "</a>";
          }).join("")
        : '<span class="muted">还没有上传文件</span>';
    }
    toast("已上传：" + name, "ok");
  } catch (e) {
    toast("上传失败：" + e.message, "err");
  } finally {
    if (tip) tip.textContent = oldTip;
  }
}
function edAttachOpen(field, name) {
  const cid = encodeURIComponent(edCurrentCid || "");
  const q = "/api/contract_attach?contract_id=" + cid
    + "&name=" + encodeURIComponent(name || "")
    + "&pool=" + encodeURIComponent(edPool());
  window.open(q, "_blank", "noopener");
}


/* 组装一栏的控件（2026-10-17 用户口径，2026-12-01 调整）：
 *   · 「项目名称」→ 普通输入框（检索已移到卡片顶部的检索区，这里就是可改的栏目）；
 *   · 附件列 → 上传按钮；日期列 → 日历选择器；
 *   · 片区 → 固定式可填下拉；其余 → 纯文本输入框。
 * 标签取 `ED_LABELS`（服务端 `all_fields` 已覆盖成源表头原文）。 */
function edFieldHtml(f) {
  const label = (ED_LABELS[f] || f);
  const val = ED_VALUES[f] == null ? "" : ED_VALUES[f];
  const dot = `<span class="ed-dot" hidden title="已改动">●</span>`;
  const head = `<label class="f" data-ed-label="${esc(f)}">${esc(label)}${dot}</label>`;
  // ① 附件列 → 上传按钮
  if (/附件/.test(String(label))) return edAttachHtml(f, label, val);
  // ② 日期列 → 日历选择器（复用节点表单那套 .dt-wrap / bindDatePlaceholder）
  if (edIsDateField(f, label, val)) {
    const iso = /^\d{4}-\d{2}-\d{2}$/.test(String(val).trim()) ? String(val).trim() : "";
    return `<div class="field">${head}`
      + `<span class="dt-wrap"><input id="ed-in-${esc(f)}" type="date" data-ed-field="${esc(f)}"`
      + ` data-ed-plain="1" value="${esc(iso)}"></span></div>`;
  }
  // ③ 片区 = 固定式可填下拉（同新增卡）
  if (f === "zone") {
    return `<div class="field">${head}`
      + zonePickerHtml(`ed-in-${f}`, val, "data-ed-field", ' data-ed-plain="1"')
      + `</div>`;
  }
  // ④ 其余（含「项目名称」）→ 纯文本输入：无 ▾、无候选菜单、无失焦回退
  return `<div class="field">${head}`
    + `<input id="ed-in-${esc(f)}" autocomplete="off" data-ed-field="${esc(f)}" data-ed-plain="1"`
    + ` value="${esc(val)}"></div>`;
}

/* 只读展示栏：两种来路 ——
 *   ① `derived`：由合同额/节点已收自动算出来的列（未收款×2、回款率×2，2026-11-25），
 *      写了也会被重算覆盖，所以只回显；
 *   ② 其余：源表头没映射到台账标准列（`editable=False`），值取自导入表快照。 */
function edReadonlyHtml(f) {
  const label = f.label || f.key;
  const val = f.value == null ? "" : String(f.value);
  const empty = val.trim() === "";
  const std = f.std ? `<span class="hint">（${esc(f.std)}）</span>` : "";
  const badge = f.derived
    ? `<span class="readonly-badge" title="由合同额与节点已收自动计算，不能手填">自动计算 · 只读</span>`
    : `<span class="readonly-badge" title="台账里没有对应标准列，值取自导入表快照">只读 · 未映射</span>`;
  return `<div class="field ro-wide">`
    + `<label class="f">${esc(label)}${badge}${std}</label>`
    + `<div class="ro-box${empty ? " empty" : ""}" data-ro-key="${esc(f.key)}">`
    + (empty ? "—（无值）" : esc(val)) + `</div></div>`;
}

/* 当前「台账修改」卡选的是哪个池：ledger（台账池）/ main（主表池）。
 * 两个池各有自己的读栏 / 保存端点，任何请求都必须带上池的选择，否则会打到错的那个池。 */
function edPool() {
  return ($("#ed-pool") || {}).value || "ledger";
}

/* 2026-12-04 用户口径：台账里点了某一行（该行高亮）→ 再点「台账修改」，
 * 默认就改这一条，不用每次手工按编号/名称检索。
 * 高亮行里带着节点按钮（data-node-cid / data-node-ref），从它取编号即可；
 * 池已由 lgSyncModalPool 同步成当前池，所以直接按该池的表格找。 */
async function edPrefillFromActiveRow() {
  const pool = edPool();
  const tbl = document.getElementById(pool === "main" ? "rm-contracts" : "lg-contracts");
  const tr = tbl && tbl.querySelector("tbody tr.row-active");
  if (!tr) return false;
  const nb = tr.querySelector("[data-node-cid]");
  const cid = nb ? String(nb.getAttribute("data-node-cid") || "") : "";
  if (!cid) return false;
  const q = $("#ed-search-q");
  if (q) q.value = cid;                          // 检索框回显，用户能看到当前在改哪一条
  const qtip = $("#ed-search-tip");
  if (qtip) qtip.textContent = "已带出台账选中的这一行";
  try { await edLoadFields(cid, true); return true; } catch (e) { return false; }
}

/* 拉取该合同能改的栏 + 候选 + 当前值，并重建整块表单。
 * 卡片全量渲染（2026-10-17 用户口径）：优先用服务端给的 `all_fields`（导入表**全量表头**）
 * 渲染 —— 18 栏全部可填（仅「项目名称」带搜索 + ▾ 二级菜单）。
 * `all_fields` 缺失（老服务端）→ 退回原口径（ED_FIELDS 渲染，全 combo）。 */
async function edLoadFields(cid, keepPool) {
  if (!cid || !$("#ed-fields")) return;
  const pool = edPool();
  const seq = ++ED_LOAD_SEQ;
  const url = pool === "main" ? "/api/rm_edit_field_set" : "/api/edit_field_set";
  try {
    const d = await api(url, {contract_id: cid});
    // 响应到达时若「池已切走」或「又发起了更新的载入」→ 本次结果作废（防竞态串数据）
    if (seq !== ED_LOAD_SEQ || pool !== edPool()) return;
    if (!d.ok) throw new Error(d.error || "读取可修改栏失败");
    edCurrentCid = d.contract_id || cid;
    ED_LABELS = d.labels || {};
    ED_VALUES = d.values || {};
    ED_OPTIONS = d.options || {};
    ED_READONLY = d.readonly || {};
    ED_FIELDS = (d.fields || []).filter(f => !(f in ED_READONLY));
    // 「项目名称」排第一个（它是自动填充的触发栏）
    ED_FIELDS.sort((a, b) => (a === "name" ? -1 : b === "name" ? 1 : 0));

    // ---- 全量渲染 ----
    // 2026-10-23 用户口径「无需兜底……纯净式映射栏」：
    // `all_fields` 是**数组就是准的**（哪怕长度为 0＝本池没导入过）。
    // 原来判 `&& .length`，空数组被当成"老服务端"→ 退回旧的全字段渲染，
    // 等于又凭空造出源表里没有的栏目。现在只有"字段缺失"才退回。
    const all = Array.isArray(d.all_fields) ? d.all_fields : null;
    if (all) {
      ED_ALL = all;
      // 2026-12-08：「所属片区」栏不再露出（片区已并入「区」，zone 值＝区值）。
      // 留着它会让用户看到两栏一模一样的内容，改哪个都糊涂。
      ED_EDIT_SPECS = all.filter(f => f.editable && !(f.key in ED_READONLY) && f.key !== "zone");
      // 可编辑栏的标签：全量表头给的是**源表头原文**（用户从那张表来），
      // 覆盖服务端的标准中文名，避免同一个键在两卡显示成两个名字。
      // 同时把全量表头带的当前值写进 ED_VALUES —— 保证 18 栏都有「改动基准」。
      ED_EDIT_SPECS.forEach(f => {
        ED_LABELS[f.key] = f.label;
        ED_VALUES[f.key] = f.value == null ? "" : f.value;
      });
      // 排序：「项目名称」排第一（自动同步触发栏），其余沿用源表列序（用户逐栏核对）
      const ordered = ED_EDIT_SPECS.slice().sort((a, b) =>
        (a.key === "name" ? -1 : b.key === "name" ? 1 : 0));
      // 只读区拆两拨：自动计算的（本该如此）与没映射到的（容错），文案不同别混着说
      const ros = all.filter(f => !f.editable);
      const rosCalc = ros.filter(f => f.derived);
      const rosUn = ros.filter(f => !f.derived);
      const _roHd = (n, txt) => `<div class="field ro-wide" style="margin:2px 0 6px">`
        + `<span class="muted">${txt.replace("N", n)}</span></div>`;
      $("#ed-fields").innerHTML = (all.length === 0
        ? '<div class="field" style="grid-column:1/-1"><span class="muted">'
          + '当前池还没有导入表头 —— 导入源表后这里会按那张表的表头生成可改栏目。</span></div>'
        : ordered.map(f => edFieldHtml(f.key)).join("")
          + (rosCalc.length
              ? _roHd(rosCalc.length, "以下 N 栏由系统按「合同额 ÷ 已收」自动计算 —— 只读回显，不参与保存"
                      + "（要改请改合同额，或在节点里登记收款）：")
                + rosCalc.map(edReadonlyHtml).join("")
              : "")
          + (rosUn.length
              ? _roHd(rosUn.length, "以下 N 栏未匹配到台账列 —— 只读展示，不参与保存：")
                + rosUn.map(edReadonlyHtml).join("")
              : ""));
    } else {
      ED_ALL = []; ED_EDIT_SPECS = [];
      $("#ed-fields").innerHTML = ED_FIELDS.map(edFieldHtml).join("");
    }

    edRenderExtras(d.extras || {});
    edApplyPaidLock(!!d.paid_locked, d.paid_lock_hint || "");   // 回款金额能否在这一栏改（后端判定）
    // 2026-12-01：档案编号只读回显 + 日期控件绑定（日历选择器）
    const cidEl = $("#ed-cid");
    if (cidEl) cidEl.textContent = edLabel(edCurrentCid) || "—";
    try { bindDatePlaceholder($("#ed-fields")); } catch (e) {}
    const _roAll = ED_ALL.filter(f => !f.editable);
    const roCalcN = _roAll.filter(f => f.derived).length;
    const roUnN = _roAll.length - roCalcN;
    const _roTxt = [
      roCalcN ? `自动计算 ${roCalcN} 栏` : "",
      roUnN ? `未映射 ${roUnN} 栏` : "",
    ].filter(Boolean).join(" · ");
    $("#ed-tip").textContent = `已载入 ${edLabel(d.contract_id || cid)} · 共 ${ED_ALL.length || ED_FIELDS.length} 栏`
      + (_roTxt ? `（可改 ${ED_EDIT_SPECS.length} 栏 · ${_roTxt}）` : "（全部可填写回）")
      + `；改完点「保存修改」同步到该项目；栏数 = 导入表全量表头`;
  } catch (e) {
    $("#ed-tip").textContent = "载入失败：" + e.message;
    toast("台账修改载入失败：" + e.message, "err");
  }
}

/* 2026-12-04：「回款金额」这一栏能不能改，由后端判断后下发（paid_locked）。
 * 手动登记的合同没有导入的「合同款」汇总节点，改这一栏必然被拒 —— 与其让用户填完
 * 再吃一句「保存失败」，不如直接置灰并把"去哪儿记收款"写在下面。 */
function edApplyPaidLock(locked, hint) {
  const inp = $("#ed-in-paid_amount");
  if (!inp) return;
  const fld = inp.closest(".field");
  if (fld) {
    const old = fld.querySelector(".ed-lock-note");
    if (old) old.remove();
    if (locked) {
      const n = document.createElement("div");
      n.className = "ed-lock-note";
      n.textContent = hint || "这一栏改不了：请到「开票节点」里用「新增收款」记账";
      fld.appendChild(n);
    }
  }
  if (locked) {
    inp.readOnly = true;
    inp.classList.add("ed-locked");
    inp.title = hint || "";
  } else {
    inp.readOnly = false;
    inp.classList.remove("ed-locked");
    inp.removeAttribute("title");
  }
}

/* 编号显示：台账池走 contractLabel（CY-0001 → 1、未编号 → —）；
 * 晨越池的 num 编号不在 CONTRACTS 里 → contractLabel 原样返回，正好。 */
function edLabel(cid) {
  return contractLabel(cid);
}

/* 只读回显（未付 / 逾期 / 时效…）——改完立刻能看到有没有跟着变 */
function edRenderExtras(x) {
  const el = $("#ed-extras");
  if (!el) return;
  if (!x || x.error) { el.textContent = x && x.error ? "回显失败：" + x.error : ""; return; }
  const st = (x.statute_remaining === null || x.statute_remaining === undefined)
    ? "—" : (x.statute_remaining + " 天");
  el.innerHTML = "只读回显：甲方 " + esc(x.counterparty || "—")
    + " · 已付 " + esc(x.paid || "—") + " · 未付 " + esc(x.unpaid || "—")
    + " · 逾期 " + esc(String(x.overdue_count || 0)) + " 个节点"
    + " · 时效剩余 " + esc(st) + " · 片区 " + esc(x.zone || "—");
}

/* 收集「改动过的栏」：遍历**全量可编辑栏**（ED_EDIT_SPECS），
 * 基准值 = 载入时回填的台账原值（ED_VALUES）。 */
function edCollectChanges() {
  const out = {};
  const keys = ED_EDIT_SPECS.length ? ED_EDIT_SPECS.map(s => s.key) : ED_FIELDS;
  keys.forEach(f => {
    const box = $(`#ed-in-${f}`);
    if (!box) return;
    const cur = String(box.value == null ? "" : box.value);
    const base = ED_VALUES[f] == null ? "" : String(ED_VALUES[f]);
    if (cur !== base) out[f] = cur;
  });
  return out;
}

async function edSave() {
  const t = $("#ed-tip");
  const pool = edPool();
  const url = pool === "main" ? "/api/rm_edit_row" : "/api/edit_row";
  // 2026-11-30：原来先读 `#ed-in-name` 再回落 `edCurrentCid`，但那个元素早已随
  // 「台账修改」卡片改版删除（`$("#ed-in-name")` 恒为 null）—— 恒定走 edCurrentCid，
  // 死分支删掉，行为不变。
  const cid = edCurrentCid;
  if (!cid) { toast("请先在上方检索并选中一个项目", "err"); return; }
  const changes = edCollectChanges();
  if (!Object.keys(changes).length) { toast("没有任何改动", "ok"); t.textContent = "没有改动，无需保存"; return; }
  // 2026-12-01 用户口径：点「保存修改」先弹二次确认，逐栏列出「旧值 → 新值」，再点一次才真正生效。
  // 用 dlgAsk 的通用弹窗（全站唯一弹窗实现），多行用 \n + CSS white-space: pre-line 呈现。
  const _lines = Object.keys(changes).map(function (k) {
    const lbl = ED_LABELS[k] || k;
    const oldV = String(ED_VALUES[k] == null ? "" : ED_VALUES[k]);
    const newV = String(changes[k] == null ? "" : changes[k]);
    return "· " + lbl + "：" + (oldV === "" ? "（空）" : oldV) + "  →  " + (newV === "" ? "（空）" : newV);
  });
  const _okv = await dlgAsk({
    title: "确认修改",
    msg: "将改动 " + _lines.length + " 栏：\n\n" + _lines.join("\n"),
    confirmText: "确认修改",
  });
  if (_okv === null) { t.textContent = "已取消，没有做任何修改"; return; }
  try {
    const r = await api(url, {contract_id: cid, changes});
    if (!r.ok) throw new Error(r.error || "保存失败");
    const n = Object.keys(r.applied || {}).length;
    // 2026-12-01 QA：这句要留到最后写 —— edLoadFields 会把 #ed-tip 重置成「已载入 …」，
    // 原来提示一闪就没了，用户回看面板根本不知道保存成功没有。
    const _doneTip = `已同步 ${edLabel(cid)} 的 ${n} 栏`
      + (r.notes && r.notes.length ? "；" + r.notes.join("；") : "");
    toast(`已同步 ${n} 栏`, "ok");
    if (pool === "main") { await loadMainPool(); } else { await loadLedger(); await loadOverview(); }
    await edLoadFields(cid, true);
    t.textContent = _doneTip;
  } catch (e) { t.textContent = "保存失败：" + e.message; toast(e.message, "err"); }
}

/* 首屏启动：若台账修改卡片还在、且尚未载入过 → 载入第一份合同 */
async function edBoot() {
  if (!$("#ed-fields")) return;
  if (ED_FIELDS.length) return;                  // 已经载过，别把用户正在编辑的内容冲掉
  // 切到晨越池时由 edRefreshNameOptions 负责载入；这里只兜底润达池首屏。
  if (edPool() === "main") return;
  if (!CONTRACTS.length) await loadLedger();
  if (CONTRACTS.length) edLoadFields(CONTRACTS[0].contract_id, true);
}

/* 台账修改：检索区 / 附件上传 / 日期框的事件绑定（2026-12-01）
 * 一律 document 级委托 + 元素存在守卫（缺守卫会在脚本加载时抛错、整页交互全废）。 */
(function edBindSearchAndAttach() {
  const q = $("#ed-search-q");
  const by = $("#ed-search-by");
  const syncPh = function () {
    if (!q) return;
    q.placeholder = (by && by.value === "cid") ? "输入项目档案编号关键字…" : "输入项目名称关键字…";
  };
  syncPh();
  if (by) by.addEventListener("change", function () { syncPh(); edSearchRender(); });
  if (q) {
    q.addEventListener("input", edSearchRender);
    q.addEventListener("focus", edSearchRender);
    q.addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        const first = document.querySelector("#ed-search-menu [data-ed-pick]");
        if (first) { e.preventDefault(); edPickContract(first.dataset.edPick); }
      } else if (e.key === "Escape") { edSearchHide(); }
    });
  }
  document.addEventListener("click", function (e) {
    const t = e.target;
    if (!t || !t.closest) return;
    const pick = t.closest("[data-ed-pick]");
    if (pick) { e.preventDefault(); edPickContract(pick.dataset.edPick); return; }
    const up = t.closest("[data-ed-att-up]");
    if (up) {
      const inp = document.querySelector('[data-ed-att-input="' + CSS.escape(up.dataset.edAttUp) + '"]');
      if (inp) inp.click();
      return;
    }
    const op = t.closest("[data-ed-att-open]");
    if (op) { e.preventDefault(); edAttachOpen(op.dataset.edAttField, op.dataset.edAttOpen); return; }
    // 新增登记里「选择文件」：只把文件暂存到 CT_FILES，登记成功后再上传（2026-12-01）
    const cup = t.closest("[data-ct-att-up]");
    if (cup) {
      const inp = document.querySelector('[data-ct-att-input="' + CSS.escape(cup.dataset.ctAttUp) + '"]');
      if (inp) inp.click();
      return;
    }
    // 点检索框/候选菜单以外的地方 → 收起候选
    if (!t.closest("#ed-srch-wrap") && !t.closest("#ed-search-by")) edSearchHide();
  });
  document.addEventListener("change", function (e) {
    const t = e.target;
    if (!t || !t.closest) return;
    const cInp = t.closest("[data-ct-att-input]");
    if (cInp) {
      const f = cInp.dataset.ctAttInput;
      const files = Array.prototype.slice.call(cInp.files || []);
      cInp.value = "";
      if (files.length) {
        CT_FILES[f] = (CT_FILES[f] || []).concat(files);
        const box = document.querySelector('[data-ct-att-list="' + CSS.escape(f) + '"]');
        if (box) box.innerHTML = CT_FILES[f].map(function (x) { return esc(x.name); }).join("、");
      }
      return;
    }
    const inp = t.closest("[data-ed-att-input]");
    if (!inp) return;
    const f = inp.dataset.edAttInput;
    const file = (inp.files || [])[0];
    inp.value = "";                     // 允许同一个文件再传一次
    if (file) edAttachUpload(f, file);
  });
})();

/* 「新增合同登记」卡首屏：按导入表全量表头渲染一次（只渲一次，别把用户敲的字冲掉） */
let CT_BOOTED = false;
async function ctBoot() {
  if (!$("#ct-fields") || CT_BOOTED) return;
  CT_BOOTED = true;
  await ctLoadFields(false);
}

/* 切池：重建「项目名称」候选（台账池 / 主表池）。
 * ⚠️ 必须 await loadMainPool()：池列表为空时先拉一次再读 POOL_CONTRACTS，否则读到空数组。 */
async function edRefreshNameOptions() {
  const pool = edPool();
  if (pool === "main" && !POOL_CONTRACTS.length) await loadMainPool();
  const list = pool === "main" ? POOL_CONTRACTS : CONTRACTS;
  ED_OPTIONS.name = list.map(c => c.name);
  if (list.length) { ED_FIELDS = []; ED_ALL = []; ED_EDIT_SPECS = []; edLoadFields(list[0].contract_id, true); }
  else {
    const _ef = $("#ed-fields"), _et = $("#ed-tip");
    if (_ef) _ef.innerHTML = "";
    ED_FIELDS = []; ED_ALL = []; ED_EDIT_SPECS = [];
    if (_et) _et.textContent = pool === "main"
      ? `${poolName("main")}里还没有项目（先登记或一键导入进${poolName("main")}）`
      : `${poolName("ledger")}里还没有项目`;
  }
}

if ($("#ed-pool")) $("#ed-pool").addEventListener("change", async () => {
  const main = $("#ed-pool").value === "main";
  $("#ed-tip").textContent = main
    ? `${poolName("main")}：与${poolName("ledger")}对等、一并参与统计（改哪栏就写回哪栏；候选只取池内自身）`
    : "改哪栏就写回哪栏，其余栏保留台账原值";
  await edRefreshNameOptions();
});
if ($("#ed-save")) $("#ed-save").addEventListener("click", edSave);
if ($("#ed-reset")) $("#ed-reset").addEventListener("click", () => {
  const cid = edCurrentCid; if (!cid) return;
  edLoadFields(cid, true);
});

/* 点框内任意处 → 开启搜索并全选高亮；点 ▾ → 打开二级菜单。
 * 2026-10-17 用户口径：**只有「项目名称」栏**有 combo/▾/搜索；
 *   其余纯文本栏（data-ed-plain="1"）不触发任何菜单逻辑。 */
if ($("#ed-fields")) $("#ed-fields").addEventListener("click", e => {
  const caret = e.target.closest("[data-ed-caret]");
  if (caret) {
    e.preventDefault(); e.stopPropagation();
    const f = caret.dataset.edCaret;
    const menu = document.querySelector(`.combo-menu[data-ed-field="${f}"]`);
    const open = menu && !menu.hidden;
    edCloseMenu();
    if (!open) { edOpenMenu(f, false); }
    return;
  }
  const pick = e.target.closest("[data-ed-pick]");
  if (pick) { e.preventDefault(); e.stopPropagation();
    const menu = pick.closest(".combo-menu");
    edPick(menu.dataset.edField, pick.dataset.edPick); return; }
  const box = e.target.closest("input[data-ed-field]");
  // 纯文本栏：不弹菜单、不搜索，直接让用户手动输入
  if (box && box.dataset.edPlain !== "1") {
    // 点框内任何非 ▾ / 非菜单处 = 开启搜索 + 全选高亮（用户口径：点框内即开启搜索）
    const f = box.dataset.edField;
    edOpenMenu(f, true, true);
    setTimeout(() => {
      if (!box.value) return;
      const p = box.selectionStart, q = box.selectionEnd;
      if (p === 0 && q === box.value.length) return;   // 已经是全选，别打断用户拖动选择
      box.focus(); box.select();
    }, 0);
  }
});
/* 输入：项目名称栏 = 在该栏候选里搜索；纯文本栏 = 只打改动标记，不弹菜单 */
if ($("#ed-fields")) $("#ed-fields").addEventListener("input", e => {
  const box = e.target.closest("input[data-ed-field]");
  if (!box) return;
  const f = box.dataset.edField;
  box.dataset.edPicked = "";
  edDot(f);
  if (box.dataset.edPlain === "1") return;            // 纯文本栏无候选菜单
  const menu = document.querySelector(`.combo-menu[data-ed-field="${f}"]`);
  if (menu && menu.hidden) edOpenMenu(f, false, true);
  else edRenderMenu(f, box.value);
});
/* 中文输入法合成中不要动菜单（否则候选会被半截拼音打成空） */
if ($("#ed-fields")) $("#ed-fields").addEventListener("compositionstart", e => {
  const box = e.target.closest("input[data-ed-field]");
  if (box && box.dataset.edPlain !== "1") ED_IS_COMPOSING = true;
});
if ($("#ed-fields")) $("#ed-fields").addEventListener("compositionend", e => {
  const box = e.target.closest("input[data-ed-field]");
  ED_IS_COMPOSING = false;
  if (box && box.dataset.edPlain !== "1") edRenderMenu(box.dataset.edField, box.value);
});
/* 失焦回退：**仅对「项目名称」栏**（只允许从候选里选）。
 * 2026-10-17 用户口径：其余 17 栏都是纯文本，支持手动更改 → 绝不回退。 */
if ($("#ed-fields")) $("#ed-fields").addEventListener("focusout", e => {
  const box = e.target.closest("input[data-ed-field]");
  if (!box || box.dataset.edPlain === "1") return;
  const f = box.dataset.edField;
  if (f !== "name") return;
  setTimeout(() => {
    const clean = box.dataset.edPicked === "1";
    const ok = clean || (ED_OPTIONS[f] || []).some(v => String(v) === String(box.value));
    if (!ok && box.value !== "") {
      box.value = ED_VALUES[f] == null ? "" : ED_VALUES[f];
      edDot(f);
      edRefreshExtrasNote();
      toast("该栏只能从候选里选，已还原", "err");
    }
  }, 180);
});
/* 键盘导航：仅「项目名称」栏的候选菜单 */
if ($("#ed-fields")) $("#ed-fields").addEventListener("keydown", e => {
  const box = e.target.closest("input[data-ed-field]");
  if (!box || box.dataset.edPlain === "1") return;
  if (e.isComposing) return;
  const menu = document.querySelector(`.combo-menu[data-ed-field="${box.dataset.edField}"]`);
  const items = menu ? Array.from(menu.querySelectorAll("[data-ed-pick]")) : [];
  if (!items.length) return;
  const idx = items.findIndex(x => x.classList.contains("hover"));
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const nx = e.key === "ArrowDown" ? Math.min(idx + 1, items.length - 1) : Math.max(idx - 1, 0);
    items.forEach(x => x.classList.remove("hover"));
    items[nx].classList.add("hover");
    items[nx].scrollIntoView({block: "nearest"});
  } else if (e.key === "Enter") {
    if (idx >= 0) { e.preventDefault(); edPick(box.dataset.edField, items[idx].dataset.edPick); }
  } else if (e.key === "Escape") { edCloseMenu(); box.blur(); }
});

/* 「修改项目状态」卡片已在 2026-10-16 被「台账修改」模块整体取代：
 * 后者是新模块的真子集（项目进度是它的一栏），且多出「按导入表头露栏 + 候选搜索」。
 * 服务端 /api/contract_progress 与 /api/rm_contract_progress 保留不动（脚本/接口层面兼容），
 * 2026-11-30：前端 `renderMsContractOptions()` 空守卫及其两处调用一并删除 ——
 * 页面上从来没有 `#ms-*` 元素，这个函数从改版起就是空转。 */

/* ---------------- 一键导入本地数据（v1.1.1 多格式 · 批量/文件夹） ----------------
 * 支持 .xlsx / .xlsm / .xls / .csv / .txt / .tsv：文件读出为 base64 直传本机 server.py，
 * 由服务端解析（Excel 多工作表逐表自动识别数据类型；CSV/TSV 支持 UTF-8/GBK 与分隔符嗅探），
 * 数据不经第三方、不落盘。表头中英文别名自动映射；**纯追加导入**（不覆盖、不拦截、不跳过 ——
 * 每一行都新建一条，重新导入相同数据会再建一条、编号冲突自动顺延；异常字段按 0/留空照常进入）。
 * 批量：可选多个文件、选整个文件夹、或把文件/文件夹拖进虚线框 —— 前端逐个 POST /api/import，
 * 汇总每个文件的新增/跳过与工作表明细（服务端负责「纯追加 + 编号顺延」的判定）。
 * 优先级：已选文件队列 > 粘贴文本（编辑粘贴框会清空队列，切回文本模式）。 */
const IMP_TEMPLATES = {
  contracts: "合同编号,项目名称,甲方全称,业主类型,合同金额,签订日期,验收合格日,项目现实进度,约定付款期限,逾期利率条款,争议解决,状态\n" +
    "HT-2026-001,某某监理合同,某某城投公司,PUBLIC_INST,860000,2025-06-01,2025-08-01,已完工有竣工报告,60,daily_5_per_10000,LITIGATION,ACTIVE\n" +
    "HT-2026-002,某某咨询合同,某某产业集团,LARGE_ENT,420000,2025-09-15,2025-12-01,在建,60,LPR_1Y_MARKUP,LITIGATION,ACTIVE",
  receivables: "节点编号,合同编号,节点描述,金额,应付日,发票号,已付金额\n" +
    "HT-2026-001-N1,HT-2026-001,竣工验收后付70%,602000,2025-09-30,INV-2025-88,0\n" +
    "HT-2026-001-N2,HT-2026-001,质保期满付30%,258000,2026-08-01,,0",
};
const IMP_ACCEPT = [".xlsx", ".xlsm", ".xls", ".csv", ".txt", ".tsv"];
const IMP_TEXT_EXT = ["csv", "txt", "tsv"];
const IMP_MAX_FILES = 200;              // 单次批量文件数上限（防止误拖整个磁盘）
let impQueue = [];                      // 待导入文件队列（多选 / 整个文件夹）——优先于粘贴文本

const fileExt = (name) => (String(name).split(".").pop() || "").toLowerCase();
// Uint8Array → base64（分块避免超大文件栈溢出）
function bytesToB64(u8) {
  let s = "";
  const CH = 0x8000;
  for (let i = 0; i < u8.length; i += CH) s += String.fromCharCode.apply(null, u8.subarray(i, i + CH));
  return btoa(s);
}
// 文本预览解码：UTF-8 优先，出现替换符则回退 GBK（服务端仍会做权威解码）
function decodePreview(u8) {
  try {
    const s = new TextDecoder("utf-8").decode(u8);
    if (!s.includes("\uFFFD")) return s;
  } catch (e) { /* 继续尝试 GBK */ }
  try { return new TextDecoder("gbk").decode(u8); } catch (e) { /* 回退 UTF-8 容错 */ }
  return new TextDecoder("utf-8").decode(u8);
}
const queueKey = (f) => `${f.webkitRelativePath || f.name}|${f.size}|${f.lastModified || 0}`;
const displayName = (f) => f.webkitRelativePath || f.name;
// 加入队列：按扩展名筛选、同名同大小去重、按文件名排序，并提示忽略了多少个文件
function addImpFiles(list) {
  const ignored = [];
  let added = 0;
  const seen = new Set(impQueue.map(queueKey));
  (list || []).forEach(f => {
    if (!f || typeof f.name !== "string") return;
    if (!IMP_ACCEPT.includes("." + fileExt(f.name))) { ignored.push(f.name); return; }
    const k = queueKey(f);
    if (seen.has(k)) return;
    if (impQueue.length >= IMP_MAX_FILES) { ignored.push(`${f.name}（超出上限 ${IMP_MAX_FILES} 个）`); return; }
    seen.add(k); impQueue.push(f); added++;
  });
  impQueue.sort((a, b) => displayName(a).localeCompare(displayName(b), "zh"));
  renderImpQueue();
  if (ignored.length) {
    toast(`已忽略 ${ignored.length} 个不支持的文件：${ignored.slice(0, 3).join("、")}${ignored.length > 3 ? " 等" : ""}`, "err");
  }
  if (added) toast(`已加入 ${added} 个文件，点「一键导入」执行`, "ok");
  else if (!ignored.length) toast("没有新增文件（重复选择已忽略）", "err");
  updateImpTip();
}
// 清空队列（tip 非空时同时改写提示行）
function clearImpQueue(tip) {
  impQueue = [];
  renderImpQueue();
  const f1 = $("#imp-file"), f2 = $("#imp-dir");
  if (f1) f1.value = "";
  if (f2) f2.value = "";
  if (tip) $("#imp-tip").textContent = tip;
}
function renderImpQueue() {
  const box = $("#imp-queue");
  if (!box) return;
  const clr = $("#imp-clear");
  if (clr) clr.style.display = impQueue.length ? "" : "none";
  if (!impQueue.length) { box.innerHTML = ""; return; }
  const kb = impQueue.reduce((s, f) => s + f.size, 0) / 1024;
  const rows = impQueue.map((f, i) => `<tr><td>${esc(displayName(f))}</td><td>${(f.size / 1024).toFixed(1)} KB</td>` +
    `<td><button class="btn small" data-rm="${i}" type="button">移除</button></td></tr>`).join("");
  box.innerHTML = `<div class="muted" style="margin-top:8px">待导入 ${impQueue.length} 个文件（合计 ${kb.toFixed(1)} KB），按文件名顺序逐个导入</div>` +
    `<div class="scroll" style="max-height:150px"><table><thead><tr><th>文件</th><th>大小</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`;
  $$("#imp-queue [data-rm]").forEach(b => b.addEventListener("click", () => {
    impQueue.splice(Number(b.dataset.rm), 1);
    renderImpQueue();
    updateImpTip();
  }));
}
// 提示行：单文件时给出「N 行 · X KB」预览信息（仅提示，导入仍走文件解析）
async function updateImpTip() {
  const tip = $("#imp-tip");
  if (!tip) return;
  if (!impQueue.length) {
    tip.textContent = "支持 .xlsx/.xlsm/.csv/.txt/.tsv（.xls 请另存为 .xlsx）；可多选文件或整个文件夹；表头支持中英文别名；纯追加导入（重新导入会再建一条，编号冲突自动顺延）";
    return;
  }
  if (impQueue.length > 1) {
    tip.textContent = `已选 ${impQueue.length} 个文件：逐个导入并汇总结果（纯追加导入）`;
    return;
  }
  const f = impQueue[0], kb = (f.size / 1024).toFixed(1);
  if (!IMP_TEXT_EXT.includes(fileExt(f.name))) {
    tip.textContent = `已读取 ${displayName(f)}（Excel · ${kb} KB）：导入时由本机服务端解析工作表（多工作表会逐表识别类型）`;
    return;
  }
  try {
    const text = decodePreview(new Uint8Array(await f.arrayBuffer()));
    const n = text.split("\n").filter(x => x.trim()).length;
    tip.textContent = `已读取 ${displayName(f)}（${n} 行 · ${kb} KB），点「一键导入」执行`;
  } catch (e) {
    tip.textContent = `已读取 ${displayName(f)}（${kb} KB），点「一键导入」执行`;
  }
}
// 拖入内容 → File 列表（支持整个文件夹递归；Edge/Chrome 走 webkitGetAsEntry）
async function filesFromDataTransfer(dt) {
  const out = [];
  const entries = [];
  Array.from((dt && dt.items) || []).forEach(it => {
    if (it.kind === "file" && typeof it.webkitGetAsEntry === "function") {
      const en = it.webkitGetAsEntry();
      if (en) entries.push(en);
    }
  });
  if (entries.length) {
    for (const en of entries) await walkEntry(en, out, 0);
    return out;
  }
  Array.from((dt && dt.files) || []).forEach(f => out.push(f));
  return out;
}
async function walkEntry(entry, out, depth) {
  if (!entry || out.length >= IMP_MAX_FILES || depth > 6) return;
  if (entry.isFile) {
    await new Promise(res => entry.file(f => { out.push(f); res(); }, () => res()));
    return;
  }
  if (!entry.isDirectory) return;
  const reader = entry.createReader();
  for (;;) {
    const batch = await new Promise(res => reader.readEntries(res, () => res([])));
    if (!batch.length) break;
    for (const en of batch) await walkEntry(en, out, depth + 1);
  }
}
$("#imp-file").addEventListener("change", () => {
  addImpFiles(Array.from($("#imp-file").files || []));
  $("#imp-file").value = "";                    // 清空 input，允许再次选择同一个文件
});
$("#imp-dir").addEventListener("change", () => {
  addImpFiles(Array.from($("#imp-dir").files || []));
  $("#imp-dir").value = "";
});
$("#imp-pick-files").addEventListener("click", (e) => { e.preventDefault(); $("#imp-file").click(); });
$("#imp-pick-dir").addEventListener("click", (e) => { e.preventDefault(); $("#imp-dir").click(); });
// 点虚线框空白处 = 选择文件（等价于「选择文件」按钮）
$("#imp-drop").addEventListener("click", (e) => {
  if (e.target.closest && e.target.closest("button")) return;
  $("#imp-file").click();
});
$("#imp-clear").addEventListener("click", () =>
  clearImpQueue("已清除所选文件：可重新选择文件/文件夹，或直接粘贴文本后导入"));
// 手工编辑粘贴框 → 切回文本导入模式（避免"改了文本却仍按文件导入"）
$("#imp-text").addEventListener("input", () => {
  if (impQueue.length) {
    clearImpQueue("");
    $("#imp-tip").textContent = "已切换为粘贴文本导入（已清空待导入文件）";
  }
});
// 拖拽上传：虚线框优先，卡片任意位置也可接收文件与整个文件夹
(function initImpDrop() {
  const dropZone = $("#imp-drop"), card = $("#imp-card");
  if (!card) return;
  const on = (el) => (e) => { e.preventDefault(); e.stopPropagation(); el.classList.add("over"); };
  const off = (el) => (e) => { e.preventDefault(); e.stopPropagation(); el.classList.remove("over"); };
  const onDrop = (el) => async (e) => {
    e.preventDefault(); e.stopPropagation();
    el.classList.remove("over");
    card.style.outline = "";
    try {
      const files = await filesFromDataTransfer(e.dataTransfer);
      if (!files.length) { toast("没有读取到可导入的文件", "err"); return; }
      addImpFiles(files);
    } catch (err) { toast("读取拖入内容失败: " + err.message, "err"); }
  };
  if (dropZone) {
    ["dragenter", "dragover"].forEach(t => dropZone.addEventListener(t, on(dropZone)));
    dropZone.addEventListener("dragleave", off(dropZone));
    dropZone.addEventListener("drop", onDrop(dropZone));
  }
  card.addEventListener("dragenter", (e) => { e.preventDefault(); e.stopPropagation(); card.style.outline = "2px dashed #5b7cfa"; });
  card.addEventListener("dragover", (e) => { e.preventDefault(); e.stopPropagation(); });
  card.addEventListener("dragleave", (e) => { e.preventDefault(); card.style.outline = ""; });
  card.addEventListener("drop", onDrop(card));
})();
$("#imp-template").addEventListener("click", () => {
  clearImpQueue("");
  // 2026-10-16 用户口径：导入不再选数据类型，一律按表头自动识别。
  // 「填入示例模板」现在固定给**合同主档**模板（导入侧就是用户那份主表格式，两池通用）。
  const kind = "contracts";
  $("#imp-text").value = IMP_TEMPLATES[kind];
  $("#imp-tip").textContent = "已填入合同示例模板（含中文表头），可直接修改后导入";
});
// 导入结果里的工作表明细（多工作表 / 有异常 / 建了节点时才展开）
function impSheetLines(r) {
  const sheets = (r.sheets || []).filter(Boolean);
  if (!(sheets.length > 1 || sheets.some(s => s.error) || sheets.some(s => s.nodes))) return [];
  return sheets.map(s => s.error
    ? `· 工作表「${s.name}」：${s.error}`
    : `· 工作表「${s.name}」→ ${s.kind === "receivables" ? "应收节点" : "合同"}：新增 ${s.imported}` +
      (s.nodes ? ` · 建应收节点 ${s.nodes}` : "") + ` · 跳过 ${s.skipped}`);
}
// 跳过明细（2026-10-21 用户要求：跳过的是**哪一行、哪一个、为什么**必须写出来）
function impSkipLines(skips, sheetName) {
  const arr = (skips || []).filter(Boolean);
  const pre = sheetName ? `工作表「${sheetName}」` : "";
  return arr.map(s => {
    const who = [s.seq ? `序号${s.seq}` : "", s.name ? `「${s.name}」` : "",
                 s.contract_id ? `编号${s.contract_id}` : ""].filter(Boolean).join(" · ");
    return `· ${pre}第 ${s.line} 行${who ? "（" + who + "）" : ""}：${s.reason}`;
  });
}
function impSkipHtml(skips, limit) {
  const lines = impSkipLines(skips, "");
  if (!lines.length) return "";
  const n = limit || 20;
  const shown = lines.slice(0, n);
  return `<div class="pending">跳过明细（${lines.length} 条${lines.length > n ? "，显示前 " + n + " 条" : ""}）：<br>` +
    shown.map(esc).join("<br>") + "</div>";
}
function renderImportSheets(r) {
  const src = r.source ? `来源：${esc(r.source)}` : "";
  const lines = impSheetLines(r);
  if (!lines.length) return src ? `<div class="muted" style="margin-top:6px">${src}</div>` : "";
  return `<div class="muted" style="margin-top:6px">${src}<br>${lines.map(esc).join("<br>")}</div>`;
}
// 批量结果：汇总行 + 逐文件表格（含工作表明细与失败原因）+ 校验提示
function renderImpBatch(files, rows, sum) {
  const head = `<div class="${sum.failed ? "gate-bad" : "gate-ok"}">${sum.failed ? "!" : "✓"} 批量导入完成：` +
    `${files.length} 个文件 · 成功 ${sum.okFiles} · 失败 ${sum.failed} · 新增 ${sum.imported} 条` +
    (sum.nodes ? ` · 建应收节点 ${sum.nodes} 个` : "") + ` · 跳过 ${sum.skipped} 条</div>`;
  const skipLines = rows.reduce((a, r) => a.concat(
    (r.sheets || []).length
      ? (r.sheets || []).reduce((b, s) => b.concat(impSkipLines(s.skips, s.name)), [])
      : impSkipLines(r.skips, "")), []);
  const skipHtml = skipLines.length
    ? `<div class="pending">跳过明细（${skipLines.length} 条${skipLines.length > 30 ? "，显示前 30 条" : ""}）：<br>` +
      skipLines.slice(0, 30).map(esc).join("<br>") + "</div>" : "";
  const body = rows.map(r => {
    const lines = r.ok ? impSheetLines(r) : [];
    // 2026-11-16：编号重复 / 金额是文字 属正常情况，不再逐条报错，这里汇总一句
    const amtText = Number(r.amount_text || 0)
      + (r.sheets || []).reduce((a, x) => a + Number((x || {}).amount_text || 0), 0);
    const dupIds = Number(r.dup_ids || 0)
      + (r.sheets || []).reduce((a, x) => a + Number((x || {}).dup_ids || 0), 0);
    const notes = [];
    if (dupIds) notes.push(`${dupIds} 条编号重复，原样导入（用内部 id 区分）`);
    // 2026-11-17：金额文字已改为逐条进入 warns（黄色区），这里不再重复汇总一句
    const note = r.ok ? notes.concat(lines).map(esc).join("<br>") : esc(r.err || "未知错误");
    return `<tr><td>${esc(r.name)}</td><td>${r.ok ? "✓ 完成" : "✗ 失败"}</td>` +
      `<td>${r.ok ? r.imported : "-"}</td>` +
      `<td>${r.ok ? r.skipped : "-"}</td><td>${r.ok && r.nodes ? r.nodes : "-"}</td>` +
      `<td class="muted">${note}</td></tr>`;
  }).join("");
  // 2026-11-17：红色 = 真错误（校验/解析失败）；黄色 = 导入值与源表不一致（如金额是文字、系统记 0）
  const collect = (key) => rows.reduce((a, r) => a.concat(
    (r[key] || []).concat(...(r.sheets || []).map(x => (x || {})[key] || []))
      .map(e => `${r.name}：${e}`)), []).slice(0, 20);
  const errs = collect("errors");
  const warns = collect("warns");
  const errHtml = errs.length
    ? `<div class="pending">校验错误（前 ${errs.length} 条）：<br>${errs.map(e => "· " + esc(e)).join("<br>")}</div>` : "";
  const warnHtml = warns.length
    ? `<div class="pending warn">与源表不一致（前 ${warns.length} 条）：<br>${warns.map(e => "· " + esc(e)).join("<br>")}</div>` : "";
  return head + `<div class="scroll" style="max-height:260px;margin-top:8px"><table><thead><tr>` +
    `<th>文件</th><th>结果</th><th>新增</th><th>跳过</th><th>建节点</th><th>说明</th></tr></thead><tbody>${body}</tbody></table></div>` + skipHtml + warnHtml + errHtml;
}
// 批量导入：逐个 POST /api/import（后端幂等），逐个读取文件避免一次性占内存
// ctx（2026-11-20）：确认页给出的 {maps:[每文件的mapping], remember, pool}。
//   maps 按 impQueue 顺序对齐；remember=用户勾了「记住这次的选择」。
async function importQueue(ctx) {
  const kind = (ctx && ctx.kind) || "auto";
  const pool = (ctx && ctx.pool) || "ledger";
  const maps = (ctx && ctx.maps) || [];
  const remember = !!(ctx && ctx.remember);
  const files = impQueue.slice();
  const rows = [];
  const sum = {okFiles: 0, failed: 0, imported: 0, updated: 0, skipped: 0, nodes: 0};
  const btn = $("#imp-submit");
  btn.disabled = true;
  try {
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      $("#imp-result").innerHTML =
        `<div class="muted">批量导入中（${i + 1}/${files.length}）：${esc(displayName(f))} → 解析表头 → 纯追加写入…</div>`;
      try {
        const b64 = bytesToB64(new Uint8Array(await f.arrayBuffer()));
        const r = await api("/api/import", {kind, pool, file_b64: b64, file_name: f.name,
          mapping: maps[i] || undefined, remember: remember});
        if (!r.ok) {
          sum.failed++;
          rows.push({name: displayName(f), ok: false, err: r.error || "导入失败"});
          continue;
        }
        sum.okFiles++;
        sum.imported += r.imported || 0;
        sum.updated += r.updated || 0;
        sum.skipped += r.skipped || 0;
        sum.nodes += r.nodes || 0;
        rows.push({name: displayName(f), ok: true, kind: r.kind, imported: r.imported || 0,
                   updated: r.updated || 0, skipped: r.skipped || 0, nodes: r.nodes || 0,
                   sheets: r.sheets, errors: r.errors, warns: r.warns, skips: r.skips});
      } catch (e) {
        sum.failed++;
        rows.push({name: displayName(f), ok: false, err: e.message});
      }
    }
    $("#imp-result").innerHTML = renderImpBatch(files, rows, sum);
    toast(`批量导入完成：成功 ${sum.okFiles} · 失败 ${sum.failed} · 新增 ${sum.imported}` +
          (sum.nodes ? ` · 建节点 ${sum.nodes}` : "") + ` · 跳过 ${sum.skipped}`,
          sum.failed ? "err" : "ok");
    clearImpQueue("");
    updateImpTip();
    loadLedger(); loadOverview();     // 导入后立即刷新台账与态势
  } finally {
    btn.disabled = false;
  }
}
/* ---------------- 导入预演确认（2026-11-20） ----------------
 * 用户口径原话：「导入前先预演（只读不写库）→ 弹对照表（你的列名｜自动识别成什么｜下拉可改）
 * → 体检条显示必备字段（编号、名称、金额、验收日）对错 → 确认后才写库 → 记住映射，
 * 下次自动套用」，以及「没事就标黄吧 —— 不管识别程度如何都必须人工逐行确认」。
 *
 * 流程：点「一键导入」→ 逐个文件 POST /api/import_preview（**只读**，一行都不写）
 *      → 确认页（每列可改）→ POST /api/import 带 mapping（+ remember）→ 结果。
 * 预演与写库是**两次上传同一份文件**，服务端不缓存任何东西：
 *   好处是绝不会出现「预览的是旧文件、导进去的是新文件」这种错位。
 */
let IMM = null;      // {kind, pool, useText, plan:[{name, err?, sheets, fields, required}]}

const immKindOf = (k) => (k === "receivables" ? "receivables" : "contracts");
const immDomId = (key, pre) => `${pre}_${String(key).replace(/[^0-9a-zA-Z_-]/g, "_")}`;

function immClose() {
  const mask = $("#immMask");
  if (mask) mask.hidden = true;
  // 2026-11-23：关闭即归档 —— 上次的文件、列映射、体检条一律清掉。
  // 原来只隐藏遮罩、留着 DOM，用户导入完再点「一键导入」看到的还是上一批内容，
  // 分不清"这是新的预演"还是"上次没关的旧界面"。
  const body = $("#immBody");
  if (body) body.innerHTML = "";
  const sub = $("#immSub");
  if (sub) sub.textContent = "";
  IMM = null;
}

function immSheetOf(key) {
  const p = String(key).split(":");
  const it = IMM && IMM.plan[Number(p[0])];
  const sh = it && (it.sheets || [])[Number(p[1])];
  return { it: it || null, sh: sh || null };
}

/* 某个选择对应的说明（val 为空 = 「正常导入」，用统一说明）。 */
function immHintOf(sh, val) {
  if (!val) return (sh && sh._rawHint) || "";
  const f = ((sh && sh._fields) || []).find(x => x.key === val);
  return (f && f.hint) || "";
}

/* 体检条 / 行状态 / 重复提示 —— 每次改下拉只重算这些，不重建表格（重建会丢焦点）。 */
function immSync(key) {
  const { it, sh } = immSheetOf(key);
  if (!it || !sh) return;
  // ⚠️ `$$` 返回的是 NodeList（只有 forEach，没有 map）—— 2026-11-20 实测：
  // 直接 .map 抛 “sels.map is not a function”，整个 immSync 中断，
  // 表现是体检条空白、行标签不更新，但页面不报错，最难查的那种。
  const sels = Array.from($$(`#immBody select[data-k="${key}"]`));
  const used = {};
  sels.forEach(s => { if (s.value) used[s.value] = (used[s.value] || 0) + 1; });
  const firstSeen = {};
  const kind = immKindOf(sh.kind);
  const req = (it.required || {})[kind] || [];
  // 2026-11-20：**不再区分「参与计算」和「仅查看」** —— 那个区分只有前端在用，
  // 后端从来没据此算过任何东西，却让用户以为字段分了等级。现在只回答三个事实：
  // 已识别 / 没认出来 / 你改成了什么。
  sels.forEach(s => {
    const tr = s.closest("tr");
    if (!tr) return;
    const v = s.value, auto = s.dataset.auto || "", src = s.dataset.src || "";
    const isDup = !!v && used[v] > 1 && firstSeen[v] !== undefined && firstSeen[v] !== s;
    if (v && firstSeen[v] === undefined) firstSeen[v] = s;
    tr.classList.toggle("dup", isDup);
    if (v) tr.classList.remove("plain");
    tr.classList.toggle("ask", !v);
    tr.classList.toggle("auto", !!v && !isDup);
    s.classList.toggle("changed", !!v && v !== auto);
    const tc = tr.querySelector(".tagcell");
    if (tc) {
      let tag;
      if (isDup) tag = '<span class="imm-tag c">重复，只有第一列生效</span>';
      else if (!v && auto) tag = '<span class="imm-tag m">已改为正常导入</span>';
      else if (!v) tag = '<span class="imm-tag g">没认出来 · 按原样导入</span>';
      else if (v === auto) {
        // 「上次记住的」和「系统自动认的」必须分开显示：前者是用户自己教过的，
        // 后者是猜的 —— 混成一个「自动」标签，用户第二次看到会以为系统越来越聪明，其实是他自己教过。
        // 2026-11-24 用户口径：标签文案用「已识别」（原「认出来了」太口语）。
        const word = src === "saved" ? "上次记住的" : "已识别";
        tag = `<span class="imm-tag a">${word}</span>`;
      } else if (auto) tag = '<span class="imm-tag m">你改的</span>';
      else tag = '<span class="imm-tag m">你指的</span>';
      if (v && req.some(f => f.key === v)) tag += ' <span class="imm-tag m">必备</span>';
      tc.innerHTML = tag;
    }
  });
  const have = new Set(sels.map(s => s.value).filter(Boolean));
  const box = document.getElementById(immDomId(key, "immChk"));
  if (box && sh.kind === "unknown") {
    // 类型都没定，说「缺合同金额」是错的 —— 直接讲清后果，别让用户以为改改就好了。
    box.innerHTML = '<span class="imm-ck bad"><i>✗</i>识别不出这是合同表还是节点表' +
      '<small>表里既没有「合同编号」也没有「节点编号」。这张表点确认后会整表跳过；' +
      '请把对应的列指认成合同/节点字段，或先在源表补一列合同编号。</small></span>';
  } else if (box) {
    // 两级：必备（缺了导进去没意义，红）／建议（缺了功能受限，黄）。
    // 都不拦人 —— 导入铁律是「表格啥样导入啥样」，用户签字才落库。
    const adv = (it.advised || {})[kind] || [];
    const one = (f, oki, cls) =>
      `<span class="imm-ck ${oki ? "ok" : cls}"><i>${oki ? "✓" : (cls === "warn" ? "!" : "✗")}</i>${esc(f.cn)}` +
      (oki ? "" : `<small>${cls === "warn" ? "缺这列，相关功能会是空的（仍可导）" : "缺这列，导进去这条记录没法用"}</small>`) +
      `</span>`;
    box.innerHTML = '<span class="lead">必备字段</span>' + req.map(f => one(f, have.has(f.key), "bad")).join("") +
      (adv.length ? '<span class="lead2">建议有</span>' + adv.map(f => one(f, have.has(f.key), "warn")).join("") : "");
  }
  const dups = Object.keys(used).filter(k => used[k] > 1);
  const dn = document.getElementById(immDomId(key, "immDup"));
  if (dn) {
    if (dups.length) {
      const names = dups.map(k => {
        const f = ((it.fields || {})[kind] || []).find(x => x.key === k);
        return f ? f.cn : k;
      });
      dn.hidden = false;
      dn.textContent = `注意：${names.join("、")} 被两列同时选中，只取第一列，后面那列按原样导入。`;
    } else {
      dn.hidden = true;
      dn.textContent = "";
    }
  }
}

function onImmChange(e) {
  const s = e.target;
  if (!s || !s.dataset || !s.dataset.k) return;
  const { sh } = immSheetOf(s.dataset.k);
  const tr = s.closest("tr");
  const why = tr && tr.querySelector(".imm-why");
  if (why && sh) why.textContent = immHintOf(sh, s.value);
  immSync(s.dataset.k);
}

function immRender() {
  const body = $("#immBody");
  if (!IMM || !body) return;
  const parts = [];
  IMM.plan.forEach((it, si) => {
    if (it.err) {
      parts.push(`<div class="imm-file"><div class="imm-file-hd">${esc(it.name)}` +
        `<span class="meta">预演失败</span></div><div class="imm-empty">${esc(it.err)}</div></div>`);
      return;
    }
    const live = (it.sheets || []).filter(s => !s.empty);
    if (!live.length) {
      parts.push(`<div class="imm-file"><div class="imm-file-hd">${esc(it.name)}` +
        `<span class="meta">没有可导入的数据（空表，或整表都是空行）</span></div></div>`);
      return;
    }
    (it.sheets || []).forEach((sh, hi) => {
      const label = (it.sheets || []).length > 1 ? ` · ${esc(sh.label || "")}` : "";
      if (sh.empty) {
        parts.push(`<div class="imm-file"><div class="imm-file-hd">${esc(it.name)}${label}` +
          `<span class="meta">空工作表，导入时自动跳过</span></div></div>`);
        return;
      }
      const kind = immKindOf(sh.kind);
      const unk = sh.kind === "unknown";
      sh._key = `${si}:${hi}`;
      // 类型认不出来时，下拉给「合同字段 + 节点字段」并集 —— 只给合同字段的话，
      // 用户看到「节点描述」无处可指，只能瞎点一个，反而更容易错。
      let fields = (it.fields || {})[kind] || [];
      if (unk) {
        const seen = new Set();
        fields = [...((it.fields || {}).contracts || []), ...((it.fields || {}).receivables || [])]
          .filter(f => (seen.has(f.key) ? false : (seen.add(f.key), true)));
      }
      // 2026-11-20 用户口径（原话：「你的前端分区后端却没分区」）：**不做任何分类**。
      // 字段清单是一份平的 28 项，全部摆出来；一张表的列也全部平铺，不折叠、不藏行。
      // 分类（参与计算 / 仅查看）是我自己在前面自作主张加的，已全部撤掉 ——
      // 用户只需要回答一件事：这一列系统认成什么、认错了没有。
      // 2026-11-23：把这张表可选的字段挂在 sh 上，下拉切换时用它查说明文案。
      sh._fields = fields;
      sh._rawHint = it.rawHint || "";
      const rows = (sh.columns || []).map((c, ci) => {
        const optOf = f => `<option value="${esc(f.key)}"${f.key === c.std ? " selected" : ""}>${esc(f.cn)}</option>`;
        const opts = ['<option value="">正常导入（原样保留，可查看与筛选）</option>']
          .concat(fields.map(optOf)).join("");
        // 说明紧跟在下拉下面：用户选完立刻知道「选它会怎样、不选会怎样」，
        // 不用去猜「序号」和「合同档案编号」差在哪（这两个选错不影响结果，但「原合同额」选错会换口径）。
        return `<tr data-k="${sh._key}" data-ci="${ci}" class="${c.std ? "auto" : "ask"}">` +
          `<td class="raw">${esc(c.raw)}<span class="tagcell"></span></td>` +
          `<td class="smp" title="${esc(c.sample || "")}">${esc(c.sample || "—")}</td>` +
          `<td class="pick"><select data-k="${sh._key}" data-ci="${ci}" data-auto="${esc(c.std || "")}" ` +
          `data-src="${esc(c.src || "")}">${opts}</select>` +
          `<div class="imm-why">${esc(immHintOf(sh, c.std))}</div></td></tr>`;
      }).join("");
      parts.push(`<div class="imm-file">
        <div class="imm-file-hd">${esc(it.name)}${label}
          <span class="meta">${sh.nrows} 行 · ${sh.ncols} 列 · 表头在第 ${sh.header_row_no} 行 · ` +
        `${unk ? '<b style="color:#dc2626">类型没认出来，这张表会被跳过；请把列指认成合同字段或节点字段</b>'
               : (kind === "receivables" ? "识别为节点表" : "识别为合同表")}` +
        `${sh.unmapped ? ` · <b style="color:#b8860b">${sh.unmapped} 列没认出来，按原样导入</b>` : ""}</span></div>
        <div class="imm-check" id="${immDomId(sh._key, "immChk")}"></div>
        <table class="imm-table"><thead><tr>
          <th style="width:40%">你这张表的列名</th>
          <th class="smp" style="width:22%">值示例</th>
          <th style="width:38%">系统认成 → 你可以改</th></tr></thead>
          <tbody class="imm-tbody">${rows}</tbody></table>
        <div class="imm-dupn" id="${immDomId(sh._key, "immDup")}" hidden></div>
      </div>`);
    });
  });
  body.innerHTML = parts.join("") || '<div class="imm-empty">没有可导入的表。</div>';
  const sub = $("#immSub");
  if (sub) sub.textContent = `${IMM.plan.length} 个文件 · 现在什么都没写，点「确认导入」才落库`;
  $$("#immBody select").forEach(s => s.addEventListener("change", onImmChange));
  IMM.plan.forEach(it => (it.sheets || []).forEach(sh => { if (sh._key) immSync(sh._key); }));
}

/* 预演：只读，不写库。失败的文件进 plan 里带 err，其余照常显示。 */
async function immPreview(kind, pool) {
  const btn = $("#imp-submit");
  const res = $("#imp-result");
  const files = impQueue.slice();
  const useText = !files.length;
  const csv = useText ? ($("#imp-text").value || "").trim() : "";
  const total = useText ? 1 : files.length;
  const out = [];
  if (btn) btn.disabled = true;
  try {
    for (let i = 0; i < total; i++) {
      const nm = useText ? "粘贴文本" : displayName(files[i]);
      if (res) {
        res.innerHTML = `<div class="muted">预演中（${i + 1}/${total}）：${esc(nm)} → ` +
          `解析表头、比对字段…（只读，不会写库${total > 1 ? "；文件多时需要一会儿" : ""}）</div>`;
      }
      let payload;
      try {
        if (useText) {
          payload = {kind, pool, csv};
        } else {
          const b64 = bytesToB64(new Uint8Array(await files[i].arrayBuffer()));
          payload = {kind, pool, file_b64: b64, file_name: files[i].name};
        }
        const r = await api("/api/import_preview", payload);
        if (!r.ok) { out.push({name: nm, err: r.error || "预演失败"}); continue; }
        out.push({name: nm, sheets: r.sheets || [], fields: r.fields || {},
                  rawHint: r.field_raw_hint || "",
                  required: r.required || {}, advised: r.advised || {}, memo: r.memo_count || 0});
      } catch (err) {
        out.push({name: nm, err: err.message || String(err)});
      }
    }
  } finally {
    if (btn) btn.disabled = false;
    if (res) res.innerHTML = "";
  }
  if (!out.length) return;
  if (out.every(x => x.err)) {
    const msg = out[0].err;
    if (res) res.innerHTML = `<div class="gate-bad">预演失败：${esc(msg)}</div>`;
    return toast(msg, "err");
  }
  IMM = {kind, pool, useText, plan: out};
  immRender();
  const mask = $("#immMask"), rem = $("#immRemember");
  if (rem) rem.checked = true;
  if (mask) mask.hidden = false;
}

/* 确认：把每张表的当前选择收成 mapping，交回导入流程。 */
function immCommit() {
  if (!IMM) return;
  const rem = $("#immRemember");
  const remember = !!(rem && rem.checked);
  const maps = IMM.plan.map(it => {
    if (it.err) return null;
    const mp = {};
    (it.sheets || []).forEach(sh => {
      if (sh.empty || !sh._key) return;
      const cols = {};
      $$(`#immBody select[data-k="${sh._key}"]`).forEach(s => {
        if (s.value) cols[s.dataset.ci] = s.value;
      });
      // 一列字段都没选的表不传 mapping（交回自动识别）：后端拿到空映射会判「表头无法识别」
      // 而整表跳过，用户看到的是"什么都没导"，与他「全部当普通列」的意图相反。
      if (Object.keys(cols).length) {
        mp[sh.label] = {header_row: sh.header_row, headers: sh.headers || [], cols};
      }
    });
    return mp;
  });
  const ctx = {kind: IMM.kind, pool: IMM.pool, useText: IMM.useText, maps, remember};
  immClose();
  if (ctx.useText) return importTextNow(ctx);
  return importQueue(ctx);
}

document.addEventListener("click", function (e) {
  const t = e.target;
  if (!t || t.isConnected === false) return;
  // 2026-11-20：折叠条的点击处理随折叠一起删除（40 行全部平铺，没有可折叠的东西）。
  if (t.closest("#immGo")) { immCommit(); return; }
  if (t.closest("#immCancel") || t.closest("#immX")) { immClose(); return; }
  if (t.id === "immMask") { immClose(); }
});
document.addEventListener("keydown", function (e) {
  if (e.key === "Escape" && IMM) immClose();
});

/* 粘贴文本导入（从 #imp-submit 里拆出来，2026-11-20）：现在要先过确认页，
 * 所以执行动作由 immCommit() 调回来，不能再写死在点击事件里。 */
async function importTextNow(ctx) {
  const kind = (ctx && ctx.kind) || "auto";
  const pool = (ctx && ctx.pool) || "ledger";
  const maps = (ctx && ctx.maps) || [];
  const remember = !!(ctx && ctx.remember);
  const csv = $("#imp-text").value.trim();
  if (!csv) return toast("请先选择文件/文件夹，或粘贴含表头的文本", "err");
  $("#imp-result").innerHTML = '<div class="muted">导入中：识别格式 → 解析表头 → 纯追加写入台账…</div>';
  try {
    const r = await api("/api/import", {kind, pool, csv,
      mapping: maps[0] || undefined, remember: remember});
    if (!r.ok) {
      $("#imp-result").innerHTML =
        `<div class="gate-bad">导入未完成：${esc(r.error || "未知错误")}</div>` + renderImportSheets(r);
      toast(r.error || "导入未完成", "err");
      return;
    }
    const kindCn = {contracts: "合同", receivables: "应收节点",
                    mixed: "合同 + 应收节点", auto: "台账"}[r.kind] || "台账";
    // 2026-11-17：粘贴导入也要分两级 —— 红=真错误，黄=导入值与源表不一致。
    // 之前这里只渲染 errors，warns（金额是文字等）整批不显示，用户以为一切正常。
    const errHtml = (r.errors || []).length
      ? `<div class="pending">校验错误（${r.errors.length} 条）：<br>${r.errors.map(e => "· " + esc(e)).join("<br>")}</div>` : "";
    const warnHtml = (r.warns || []).length
      ? `<div class="pending warn">与源表不一致（${r.warns.length} 条）：<br>${r.warns.map(e => "· " + esc(e)).join("<br>")}</div>` : "";
    const memHtml = r.remembered
      ? `<div class="muted" style="margin-top:6px">已记住 ${r.remembered} 条列映射，下次同名表头自动套用。</div>` : "";
    $("#imp-result").innerHTML =
      `<div class="gate-ok">✓ ${kindCn}导入完成：新增 ${r.imported} 条` +
      (r.nodes ? ` · 建应收节点 ${r.nodes} 个` : "") +
      ` · 跳过 ${r.skipped} 条</div>` +
      renderImportSheets(r) + impSkipHtml(r.skips, 20) + warnHtml + errHtml + memHtml;
    toast(`${kindCn}导入成功：新增 ${r.imported}` +
          (r.nodes ? `，建节点 ${r.nodes}` : "") + `，跳过 ${r.skipped}`, "ok");
    // 2026-11-23：导入成功后清空粘贴框 —— 不清的话再点「一键导入」会把同一段文本
    // 又送进预演，用户看到"界面还停在上次"，分不清是旧残留还是新预演。
    const ta = $("#imp-text");
    if (ta) ta.value = "";
    updateImpTip();
    loadLedger(); loadOverview();     // 导入后立即刷新台账与态势
  } catch (e) {
    $("#imp-result").innerHTML = `<div class="gate-bad">导入失败：${esc(e.message)}</div>`;
    toast(e.message, "err");
  }
}

$("#imp-submit").addEventListener("click", async () => {
  // 2026-10-16 用户口径：类型下拉已删，导入一律走服务端**按表头自动识别**（kind="auto"）。
  // 2026-10-20 用户口径：导入目标由「选择池」下拉决定（润达池 / 晨越池）。
  // 2026-11-20 用户口径：**先预演、人工确认字段映射，确认后才写库**（immPreview → 确认页）。
  const kind = "auto";
  // 2026-11-30：原来这里把池**硬折成** ledger/main —— 选了自建池也会静默写进润达池。
  // 改成用下拉里的真实 key；合法性由后端 `api_import` 校验（池不存在会报「池不存在：pX」）。
  const pool = ($("#imp-pool") || {}).value || "ledger";
  if (!impQueue.length && !$("#imp-text").value.trim()) {
    return toast("请先选择文件/文件夹，或粘贴含表头的文本", "err");
  }
  await immPreview(kind, pool);
});

/* ---------------- 文书工作台 ----------------
 * 起草：台账取数 → 模板原文确定性填充（_fill，纯字符串替换，不经模型）→ **直接落盘** 文书草稿/。
 * ⚠️ 2026-10-16 用户口径：verify_draft 门禁（金额对账 + 红线扫描 + 要素齐全性）已删除，
 *    生成即入库；金额与措辞由人工核对（见 使用说明.md 第 20 条）。
 * 草稿框右上角：编辑（进入可编辑态，点框外自动保存）/ 复制（复制全文）。 */
let _draft = { path: "", cid: "", tpl: "", editing: false, raw: "" };
let _delTimer = null;   // 草稿库「删除」的待确认倒计时

/* ---------------- 我方信息（文书工作台） ----------------
 * 2026-11-26 用户口径，两步定案的最终形态：
 *   ① 上午：分区模板作废 → 档位不再决定用哪套模板（模板只有一套，templates/ 根）；
 *   ② 中午：**档位干脆不要了** —— 自己手输公司全称，点头「应用」就存进下拉栏，
 *      下拉栏每行右边一个 × 能删，**按账号隔离**（每人只看自己存的）。
 * 所以这里没有 preset、没有自定义/固定档之分、没有「专属」字样：
 *   APP_INFO.companies = [{name, contact, phone, at}, …]  最近使用的排最前
 *   APP_INFO.company_name / contact / phone = 第一条（= 当前生效，= 文书落款）
 * 单一真源在服务端（runtime/config.json 的 app.companies[user_id]），前端只负责显示与回传。
 * 联系人和电话**跟着每条公司记录走**（用户明确选的），不是跟账号走的那一份。 */

let APP_INFO = { company_name: "", contact: "", phone: "", companies: [] };

async function loadAppInfo() {
  try {
    const d = await api("/api/app");
    APP_INFO = d.app || APP_INFO;
    fillAppInfo();
  } catch (e) { toast("我方信息加载失败: " + e.message, "err"); }
}

/* 全量回填（加载 / 保存后）——三个框都按服务端返回值盖写：
   界面显示的必须就是下一个草稿会用的，不能是本地另一份。 */
function fillAppInfo() {
  $("#dr-company").value = APP_INFO.company_name || "";
  $("#dr-contact").value = APP_INFO.contact || "";
  $("#dr-phone").value = APP_INFO.phone || "";
  renderCompanyMenu();
}

/* 公司下拉栏 = 我这个账号存过的公司，最近用的排最前。
   每行：公司全称（超长省略）+ 联系人·电话（灰字）+ 右边 ×（删除这条记录）。
   ⚠ 用 div 不用 button：行内还嵌了 × 按钮，button 套 button 是非法嵌套，点 × 会连带选中这家公司。 */
function renderCompanyMenu() {
  const menu = $("#dr-company-menu");
  if (!menu) return;
  const cur = String(APP_INFO.company_name || "").trim();
  const list = APP_INFO.companies || [];
  if (!list.length) {
    menu.innerHTML = `<div class="cn-empty muted">还没有存下的公司，填好点「应用」就存进来了</div>`;
    return;
  }
  menu.innerHTML = list.map(x => {
    const nm = String(x.name || "");
    const on = nm.trim() === cur ? " selected" : "";
    const sub = [x.contact, x.phone].filter(Boolean).join(" · ");
    return `<div class="menu-item cn-item${on}" data-name="${esc(nm)}" role="option" tabindex="0">`
      + `<span class="cn-name">${esc(nm)}</span>`
      + (sub ? `<span class="cn-sub">${esc(sub)}</span>` : "")
      + `<span class="cn-del" data-del="${esc(nm)}" role="button" title="从名单里删掉">×</span>`
      + `</div>`;
  }).join("");
}
function closeCombo() {
  const m = $("#dr-company-menu"), b = $("#dr-company-caret");
  if (m) m.hidden = true;
  if (b) { b.classList.remove("active"); b.setAttribute("aria-expanded", "false"); }
}
function toggleCombo() {
  const m = $("#dr-company-menu"), b = $("#dr-company-caret");
  if (!m) return;
  const open = !m.hidden;
  closeAllMenus();
  if (!open) {
    m.hidden = false;
    if (b) { b.classList.add("active"); b.setAttribute("aria-expanded", "true"); }
  }
}

/* 点名单里的一家：三个框一起换成那一组（公司 + 联系人 + 电话就这么搭着存）。
   **不调 saveAppInfo** —— 只是把内容摆进框里，用户还得点「应用」才算存；
   但生成草稿前会静默保存一次，所以摆进来就能直接生成。 */
function pickCompany(name) {
  const it = (APP_INFO.companies || []).find(x => String(x.name || "") === name);
  if (!it) return;
  APP_INFO.company_name = it.name || "";
  APP_INFO.contact = it.contact || "";
  APP_INFO.phone = it.phone || "";
  $("#dr-company").value = APP_INFO.company_name;
  $("#dr-contact").value = APP_INFO.contact;
  $("#dr-phone").value = APP_INFO.phone;
  renderCompanyMenu();
  closeCombo();
}

/* 点 × 删掉这条。只删名单记录，不动已经生成的草稿（草稿是文件，另有一套入口）。
   删掉的如果正是当前在用的，三个框里的值**故意不清** —— 用户可能正在拿它生成函件。 */
async function delCompany(name) {
  try {
    const d = await api("/api/app_company_del", { name });
    APP_INFO = d.app || APP_INFO;
    renderCompanyMenu();
    toast("已从名单删除", "ok");
  } catch (e) { toast("删除失败: " + e.message, "err"); }
}

/* 保存我方信息（「应用」按钮）：把这组三件套存进我的下拉栏并设为当前。
   quiet=true 时不弹 toast（生成草稿前的静默同步用）。成功返回 true。 */
async function saveAppInfo(quiet) {
  const body = {
    company_name: $("#dr-company").value.trim(),
    contact: $("#dr-contact").value.trim(),
    phone: $("#dr-phone").value.trim(),
  };
  try {
    const d = await api("/api/app", body);
    APP_INFO = d.app || APP_INFO;
    fillAppInfo();                 // 按服务端返回值刷新，界面显示 == 实际落款
    if (!quiet) toast(body.company_name ? "我方信息已保存" : "请先填写公司全称", body.company_name ? "ok" : "err");
    return true;
  } catch (e) { toast("我方信息保存失败: " + e.message, "err"); return false; }
}

/* 点右侧 ▾：与聊天区三个工具按钮同一套写法（toggleCombo 内部先全关，天然互斥） */
$("#dr-company-caret").addEventListener("click", e => {
  e.stopPropagation();
  toggleCombo();
});
/* 菜单：先判 ×（删除），再判整行（选中）。委托到容器上，行内结构随名单变也不影响。
   点完要 stopPropagation —— 否则冒泡到 document 的 closeAllMenus 会把菜单再关一次。 */
$("#dr-company-menu").addEventListener("click", e => {
  const del = e.target.closest("[data-del]");
  if (del) { e.stopPropagation(); delCompany(del.dataset.del); return; }
  const it = e.target.closest("[data-name]");
  if (it) { e.stopPropagation(); pickCompany(it.dataset.name); }
});
/* 在框里打字＝要新增一家：把当前选中态让开（否则下拉里那家会一直显示成已选）。
   ⚠ 这里只重画菜单，**绝不能调 fillAppInfo()** —— 它会把用户刚敲的字擦回去，还会打断输入法合成。 */
$("#dr-company").addEventListener("input", (e) => {
  if (e.isComposing) return;                       // 输入法合成中先不动，等 compositionend
  const typed = e.target.value.trim();
  if (typed === String(APP_INFO.company_name || "").trim()) return;
  APP_INFO.company_name = typed;
  renderCompanyMenu();
});
/* 同 677 行那笔：合成结束补跑一次，否则中文打完下拉里不会出现「新增这家」那行。
 * 只同步内存值 + 重画菜单，**不碰输入框**（碰了会擦掉用户刚敲的字）。 */
$("#dr-company").addEventListener("compositionend", (e) => {
  const typed = String(e.target.value || "").trim();
  if (typed === String(APP_INFO.company_name || "").trim()) return;
  APP_INFO.company_name = typed;
  renderCompanyMenu();
});
$("#dr-app-save").addEventListener("click", () => saveAppInfo(false));

async function loadDraftView() {
  try {
    const d = await api("/api/drafts");
    $("#dr-list").innerHTML = tableHtml(["合同", "草稿文件", "修改时间", "操作"],
      d.drafts.map(x => [esc(contractLabel(x.contract_id)), esc(x.name), x.mtime,
        `<span class="row-acts">` +
        `<button class="btn small" data-open="${esc(x.path)}">查看</button>` +
        `<button class="btn small danger" data-del="${esc(x.path)}">删除</button>` +
        `</span>`]));
    rowHlRestore($("#dr-list"));
    $$("#dr-list [data-open]").forEach(b => b.addEventListener("click", async () => {
      const r = await api("/api/draft?path=" + encodeURIComponent(b.dataset.open));
      if (r.ok) showDraft(r.content, "草稿库：" + b.dataset.open,
        {path: b.dataset.open, fields: r.fields || {}});
    }));
    bindDraftDelete();
  } catch (e) { toast("草稿库加载失败: " + e.message, "err"); }
}

/* 草稿库「删除」——两段式：第一下按钮变红「确认删除」，再点一下才真删。
   删除是直接从磁盘 unlink，没有回收站、不可撤销，所以不做单击即删；
   4 秒内不确认自动弹回，避免误触；同时只允许一个按钮处于待确认态。 */
function bindDraftDelete() {
  const reset = el => { el.dataset.armed = ""; el.textContent = "删除";
    el.classList.remove("danger-on"); };
  $$("#dr-list [data-del]").forEach(b => b.addEventListener("click", async () => {
    if (b.dataset.armed !== "1") {
      $$("#dr-list [data-del]").forEach(o => { if (o !== b) reset(o); });
      b.dataset.armed = "1";
      b.textContent = "确认删除";
      b.classList.add("danger-on");
      clearTimeout(_delTimer);
      _delTimer = setTimeout(() => reset(b), 4000);
      return;
    }
    clearTimeout(_delTimer);
    const path = b.dataset.del;
    b.disabled = true; b.textContent = "删除中…";
    try {
      const r = await api("/api/draft_delete", {path});
      if (!r.ok) throw new Error(r.error || "未知错误");
      toast("已删除 " + (r.name || "该草稿"), "ok");
      // 正在看的就是这一份 → 清空草稿框，免得对着一份已经没了的稿子
      if (_draft.path === path) renderDraftEmpty();
      loadDraftView();
    } catch (e) {
      toast("删除失败：" + e.message, "err");
      b.disabled = false;
      reset(b);
    }
  }));
}
$("#dr-gen").addEventListener("click", async () => {
  // 2026-11-24：合同值统一从 drValue() 取（下拉换成自定义菜单后，框里的字可能还留着筛选词，
  // 这里先对齐一次再读，避免「框里写着 A、实际生成 B」）
  const cid = drValue();
  const tpl = $("#dr-template").value;
  if (!cid) return toast("请先选择合同", "err");
  $("#dr-out").innerHTML = '<div class="muted">生成中：台账取数 → 模板填充…</div>';
  // 先把我方信息写回服务端：生成用哪套模板、落款写哪家公司，都以服务端配置为准。
  // 不这么做的话，用户改了公司档位却没点「应用」，出来的还是上一家的模板。
  await saveAppInfo(true);
  try {
    // 2026-11-25：连同 contract.id 一起传。两池同编号，只传编号时后端只能取到其中一份
    //（过去两池数据完全一样所以看不出来，任一边改过就会串合同）。编号仍传，用于草稿目录与显示。
    const _hit = DR.list.find(x => String(x.contract_id) === String(cid));
    const r = await api("/api/draft", {contract_id: cid, contract_ref: _hit ? (_hit.id || "") : "", template: tpl});
    if (!r.ok) {
      $("#dr-out").innerHTML =
        `<div class="pending">生成失败：${esc(r.error || "未知错误")}</div>` +
        draftShell('<span class="muted">尚未生成草稿。</span>', true, true);
      bindDraftTools();
      return;
    }
    // 2026-11-26：模板标签（通用模板 / 专属 / 回落提示）整套删除 —— 只有一套模板，没有可标的东西。
    // 门禁已删：生成即落盘（api_draft 恒返回 pass:true，这里不再显示通过/阻断）
    const meta = `模板确定性填充 · <span class="gate-ok">✓ 已生成并落盘</span>` +
      ` · 落款 <b>${esc(r.company_name || "（未设置）")}</b>` +
      (r.path ? ` · <span class="mono">${esc(r.path)}</span>`
              : " · 可点右上角「编辑」补全后保存入草稿库");
    showDraft(r.content, meta, {path: r.path, contract_id: cid, template: tpl,
      fields: r.fields || {}});
    loadDraftView();
  } catch (e) {
    $("#dr-out").innerHTML =
      `<div class="pending">生成失败：${esc(e.message)}</div>` +
      draftShell('<span class="muted">尚未生成草稿。</span>', true, true);
    bindDraftTools();
  }
});

/* 模板说明 —— 原独立侧栏已取消，改为草稿框右上角「模板说明」按钮的展开面板 */
const NOTE_HTML = `
  <div class="note-h">模板说明 · 占位约定</div>
  <ul class="note-list">
    <li><b>取数</b>　金额 / 日期 / 合同号一律取自台账切片，台账没存的字段一律留空位，不拿兜底文字充数。</li>
    <li><b>落盘</b>　生成即写入 文书草稿/（2026-10-16 起不再过金额对账与红线门禁，请人工核对金额与措辞）；落盘后由人工 EMS + 邮件双轨发送。</li>
    <li><b>占位</b>　＿＿＿＿ = 台账未存、需人工填写（预览里显示为蓝色空位）；[ ] = 模板自带的条件注释（如"如有代建/项目管理单位"，预览里显示为浅灰，无此情形整行删除）。<b>浅灰行是填写提示：拖选选不中，「复制」也不会带出。</b></li>
    <li><b>模板</b>　A 催款函｜B 律师委托要点包（律师出具）｜C 投诉登记清单（工信部平台 / 12345 / 12381）｜D 谈判记录｜E 分期承诺书。</li>
  </ul>`;

/* ---------------- 草稿版式：按正式函件排版 ----------------
 * 草稿框里显示的是排版后的函件，不是 Markdown 原文：
 *  · 文种名（催款函 / 分期付款承诺书…）居中加粗；
 *  · 「致：」顶格；「[如有代建…]」顶格、同字号但渲染成浅灰（它是填写条件提示，不是函件正文，
 *    没有代建/项目管理单位的场合整行删掉）；正文每段首行缩进两字，段与段只有段距、没有空行；
 *  · 「附件：」左空两字；催款单位 / 联系人 / 日期 右对齐成署名块；
 *  · 台账未存的字段渲染成蓝色空位 ＿＿＿＿，一眼看出该人工补哪里。
 * 历史草稿里的「# 模板 A · 正式催款函（手册附录 A）」元标题整行丢弃，`**` 等装饰一律去掉。
 * 行序与手册附录 A 完全一致：催款函 / 致 / [如有代建] / 关于 / 正文 5 段 / 附件 / 署名 3 行。 */
const DRAFT_TITLES = ["催款函", "律师函要点", "律师函", "委托材料清单",
                      "分期付款承诺书", "谈判记录表", "谈判记录", "投诉登记清单"];
const DRAFT_META_RE = /^(#\s*)?模板\s*[A-E]\s*[·.、\-—]/;      // 「# 模板A · …」
/* 整行「填写条件注释」= 浅灰行。2026-11-26 用户口径：**不可标记（选不中）、不会被复制**。
 * 形态放宽成「整行被方括号包住」而不只是写死「如有代建/」，这样以后模板里加
 * `[如已开票，附发票清单]` 之类注释会自动继承同一套行为，不用回来改代码。
 * 兼容老形态 `（如有代建/…）`。注意 `- [ ] 合同` 这种复选框行以 `- ` 开头，不会被误判。 */
const DRAFT_FLAT_RE = /^[\[［][^\]］]+[\]］]$|^[（(]\s*如有代建/;
const DRAFT_ROW_RE  = /^\|.*\|$/;                             // Markdown 表格行
const DRAFT_SEP_RE  = /^\|[\s:\-|]+\|$/;                      // |---|---| 表头分隔行

/* 行分类：预览 renderDraftBody() 与复制 cleanDraftText() 共用的唯一真源。
 * 两边各自抄一份规则迟早漂移 —— 本次要新增「丢弃条件行 / 补空行 / 加两字缩进」三条，
 * 若只改其中一边，预览和复制立刻对不上。判定顺序与原 renderDraftBody 完全一致，勿调整。
 * 返回 { cls, text, seenTitle }；cls === null 表示整行丢弃（空行 / 元标题 / |---| 分隔行）。
 *   title 文种名｜to 致：｜flat 条件行｜att 附件：｜sign 署名
 *   row 表格行（text 已转 Tab，另带 cells 数组供预览分栏）｜h 小标题｜li 列表｜p 正文段 */
function _draftClass(raw, seenTitle) {
  const isHeading = /^#{1,6}\s/.test(raw);                     // 必须在剥 # 之前判
  const line = raw.replace(/^\s*#{1,6}\s*/, "").replace(/\*\*/g, "").trim();
  if (!line) return { cls: null, seenTitle };                   // 空行不产生任何输出
  if (DRAFT_META_RE.test(line)) return { cls: null, seenTitle };// 模板元标题整行丢弃
  if (!seenTitle && DRAFT_TITLES.includes(line)) return { cls: "title", text: line, seenTitle: true };
  if (/^致[：:]/.test(line)) return { cls: "to", text: line, seenTitle };
  if (DRAFT_FLAT_RE.test(line)) return { cls: "flat", text: line, seenTitle };
  if (/^附件[：:]/.test(line)) return { cls: "att", text: line, seenTitle };
  // 署名行：兼容模板 E 的「承诺方（盖章或负责人签字）：…」—— 名字与冒号之间还夹了个括号
  if (/^(催款单位|承诺方|联系人|联系电话|日期|签署)(（[^）]*）)?[：:]/.test(line))
    return { cls: "sign", text: line, seenTitle };
  if (DRAFT_ROW_RE.test(line)) {
    if (DRAFT_SEP_RE.test(line)) return { cls: null, seenTitle };
    const cells = line.replace(/^\||\|$/g, "").split("|").map(c => c.trim());
    return { cls: "row", text: cells.join("\t"), cells, seenTitle };
  }
  if (isHeading) return { cls: "h", text: line, seenTitle };
  if (/^([-*]|\d+[.、])\s+/.test(line)) return { cls: "li", text: line, seenTitle };
  return { cls: "p", text: line, seenTitle };
}

/* 复制/导出用的纯文本 —— 与预览排版一一对应，粘进 Word 即为成品：
 *  · 换行用 CRLF（Windows 剪贴板的约定；纯 LF 在部分程序里会被显示成一整行）。
 *  · 剥掉 Markdown 装饰与「# 模板X · …」元标题；表格行转 Tab 分隔（粘进 Word / Excel 直接成表），
 *    |---| 表头分隔行丢弃。表格行不加缩进 —— 加了会顶掉第一个单元格，把列挤错位。
 *  · 浅灰条件行「[如有代建/项目管理单位，并列]」不复制出去：它是填写提示，没有代建单位的场合本就要整行删。
 *  · 正文段与「附件：」前置两个全角空格（＝预览里的 text-indent:2em）；文种名 / 致： / 署名 / 小标题 / 列表都不加。
 *  · 「致：」之后、「附件：」之前、「## 小标题」之前各补一个空行 —— 对应预览里
 *    .dl-to 的 margin-bottom、.dl-att 的 margin-top、.dl-h 的 margin-top。
 *    首行不加（不产生行首空行），末行不加（不产生行尾空行），连续多个「附件：」也只补一次。
 *  · 台账空缺 ＿＿＿＿ 原样保留，不转空格也不转下划线 —— 转了就看不出「此处等人填」。
 *  · 只写纯文本，不写 text/html：一旦给了 HTML，Word 会优先用 HTML 渲染、忽略纯文本，
 *    上面那条全角空格缩进就白设了。 */
/* ---------------- 草稿锁字段（2026-11-27 三次重做） ----------------
 * 用户口径：「凡是备注和标灰的都是不能编辑复制的」→ 合同编号 + 逾期附注 = **锁字段**。
 * 后端正文里只留 token（`【合同编号】` / `【逾期附注】`），真实值存文件头 JSON；
 * 这里把 token 渲染成 `span.dl-lock`：浅灰、`user-select:none`、`contenteditable=false`。
 * 编辑态是**独立 DOM 节点**（不是 textarea 里的文字），删不掉也选不中 —— 这才是「不可编辑」；
 * 前两版靠「保存时拒绝」冒充，用户一眼看穿（「可编辑不可保存」）。
 * 渲染 / 编辑 / 复制 / 保存四处都走同一套函数（drRenderLine / drMaskText / drStripLocks）。 */
const _LOCK_RE = /（合同编号：【合同编号】）|（【逾期附注】）/g;

function _drFieldName(token) {
  return token.indexOf("【合同编号】") >= 0 ? "合同编号" : "逾期附注";
}

/* 锁字段 → 界面上的灰色占位符。**界面上不显示真实编号/天数**，只留 `[合同编号]` / `[逾期附注]`：
 * 用户 11-27 11:53 口径：「灰色注释加占位符…复制的时候就不复制这个占位符」。
 * 真实值只存在草稿文件头（HTCS_FIELDS），预览/编辑/复制三处都看不到，也就无从改、无从抄。 */
function drLockLabel(token) {
  return "[" + _drFieldName(token) + "]";
}

/* token → 界面文本：**保留原句外壳**，只把中间那个 `【…】` 换成 `[名称]`。
 * 2026-11-27 11:58 用户口径（截图「怎么又修成纯文字了」+ 指着 [如有代建/项目管理单位，并列] 那行
 * 说「注释什么的放这一行里面吧，和这一行的状态一致就行」）：
 * 占位符不能把「（合同编号：…）」整段吃掉 —— 那样句子就断了（《…》[合同编号]，合同金额…）；
 * 它应当像整行方括号注释一样，**是这一行里的一段浅灰不可选文字**，而不是替换整句。 */
function drMaskText(text) {
  return String(text || "").replace(_LOCK_RE, (m) =>
    m.slice(0, m.indexOf("【")) + drLockLabel(m) + m.slice(m.lastIndexOf("】") + 1));
}

/* 供「复制」用：锁字段整段连括号一起删掉，复制出去的函件里不留占位符 */
function drStripLocks(text) {
  return String(text || "").replace(_LOCK_RE, "");
}

/* 一行正文 → HTML：锁字段出灰色占位符 span，其余文本走 _dlEsc（下划线 / 旧式灰字兜底）。
 * 外壳「（合同编号：」和「）」按普通文字渲染，只有值变成 `<span class="dl-lock">[合同编号]</span>`；
 * 视觉与 `.dl-flat` 整行注释同状态（浅灰、无边框、选不中），不再单独加虚线框。 */
function drRenderLine(line, fields) {
  let out = "", last = 0;
  String(line || "").replace(_LOCK_RE, (m, off) => {
    out += _dlEsc(String(line).slice(last, off));
    out += _dlEsc(m.slice(0, m.indexOf("【")));
    out += `<span class="dl-lock" data-token="${esc(m)}" contenteditable="false">`
         + `${esc(drLockLabel(m))}</span>`;
    out += _dlEsc(m.slice(m.lastIndexOf("】") + 1));
    last = off + m.length;
    return "";
  });
  return out + _dlEsc(String(line || "").slice(last));
}

/* 一行原始 markdown → 它在预览/编辑区里的纯文本（含锁字段真实值），用于判断这一行有没有被改过。
 * 没改过的行保存时**原样回写原始 markdown**（`#` 标题、`|` 表格这些标记不能因为过一次编辑器就丢）。 */
function drLineTextOf(rawLine) {
  const r = _draftClass(rawLine, false);
  if (!r.cls) return null;
  const t = r.cls === "row" ? r.cells.join("") : (r.text || "");
  return drMaskText(t);
}

/* 编辑区 DOM → 草稿正文（token 版）。
 * 每一行先跟 data-src（原始行）比：没改就回写原文，改了才用 DOM 文本；锁字段一律还原成 data-token。
 * 用户新敲的行没有 data-src，按纯文本追加。 */
function drSerializeBody(root) {
  const lines = [];
  Array.from(root.children).forEach(block => {
    const src = block.getAttribute && block.getAttribute("data-src");
    if (src !== null && src !== undefined) {
      const expect = drLineTextOf(src);
      const now = String(block.textContent || "").replace(/\u00a0/g, " ");
      if (expect !== null && now.trim() === String(expect).trim()) { lines.push(src); return; }
    }
    drTextLines(block).forEach(l => lines.push(l));
  });
  return lines.join("\n").replace(/\n{3,}/g, "\n\n") + "\n";
}

/* 一个块里的文字 → 若干行（锁字段节点换成 data-token） */
function drTextLines(node) {
  const parts = [];
  (function walk(n) {
    n.childNodes.forEach(c => {
      if (c.nodeType === 3) { parts.push(c.nodeValue); return; }
      if (c.nodeType !== 1) return;
      if (c.classList && c.classList.contains("dl-lock")) {
        parts.push(c.getAttribute("data-token") || "");
        return;
      }
      if (c.tagName === "BR") { parts.push("\n"); return; }
      const blk = /^(DIV|P|LI)$/.test(c.tagName);
      if (blk && parts.length && !/\n$/.test(parts[parts.length - 1])) parts.push("\n");
      walk(c);
      if (blk) parts.push("\n");
    });
  })(node);
  const out = parts.join("").replace(/\u00a0/g, " ").split("\n").map(s => s.replace(/\s+$/, ""));
  while (out.length && out[out.length - 1] === "") out.pop();
  return out;
}

/* 这次删除会不会动到锁字段：选区与锁节点相交，或光标正好贴着锁节点 */
function drTouchesLock(range, backward) {
  const root = $("#dr-body");
  if (!root) return false;
  for (const s of root.querySelectorAll(".dl-lock")) {
    try { if (range.intersectsNode(s)) return true; } catch (e) { /* 已脱离文档 */ }
  }
  if (!range.collapsed) return false;
  const c = range.startContainer, o = range.startOffset;
  let probe = null;
  if (c.nodeType === 3) {
    if (backward && o === 0) probe = c.previousSibling;
    if (!backward && o === c.nodeValue.length) probe = c.nextSibling;
  } else {
    probe = c.childNodes[backward ? o - 1 : o];
  }
  return !!(probe && probe.nodeType === 1 && probe.classList &&
            probe.classList.contains("dl-lock"));
}

function cleanDraftText(text, fields) {
  const out = [];
  let seenTitle = false;
  String(drStripLocks(text)).replace(/\r\n?/g, "\n").split("\n").forEach(raw => {
    const r = _draftClass(raw, seenTitle);
    seenTitle = r.seenTitle;
    if (!r.cls || r.cls === "flat") return;            // 空行 / 元标题 / 分隔行 / 条件行：丢掉
    out.push({ cls: r.cls, text: (r.cls === "p" || r.cls === "att") ? "　　" + r.text : r.text });
  });
  const lines = [];
  out.forEach((o, i) => {
    if (i > 0) {
      const prev = out[i - 1].cls;
      if (prev === "to" || o.cls === "h" || (o.cls === "att" && prev !== "att")) lines.push("");
    }
    lines.push(o.text);
  });
  return lines.join("\r\n");
}

/* 台账未存的人工填写位加下划线高亮；夹在正文里的「（合同编号：XXX）」渲染成浅灰，
   让内部编号与函件正文区分开（编号是系统内部标识，不是对业主的说辞）。
   灰色由 CSS .dl-cid 给色，这里只负责包一层 span —— 复制走 cleanDraftText()，
   出的是纯文本、不带任何标记，粘进 Word 不会残留灰字。
   2026-11-26：括号逾期附注「（保修金延期两年，逾期 1285 天）」同样给浅灰，但**多一层
   user-select:none**（.dl-note）：它是按竣工日 + 2 年算出来的派生值，不是给人改的字，
   拖选时选不中、也就不会被顺手改掉；服务端 api_draft_save 另有一道比对兜底。
   注意：复制按钮走 cleanDraftText() 的纯文本，附注仍会照原样复制出去（它是函件内容）。 */
function _dlEsc(s) {
  return esc(s)
    .replace(/＿{2,}/g, '<span class="dl-blank">$&</span>')
    .replace(/（合同编号：[^）]*）/g, '<span class="dl-cid">$&</span>')
    .replace(/（(?:保修金延期两年，)?(?:逾期\s*[\d,]+\s*天|逾期天数不详)）|（(?:未竣工验收|已结清|未逾期)）/g,
             '<span class="dl-note">$&</span>');
}

function renderDraftBody(text, fields) {
  // token 版正文 → 锁字段 span + 普通文本；每行带 data-src（原始 markdown），保存时未改行原样回写。
  const html = [];
  let seenTitle = false;
  String(text || "").replace(/\r\n?/g, "\n").split("\n").forEach(raw => {
    const r = _draftClass(raw, seenTitle);      // 分类规则与「复制」共用一个真源，避免两边漂移
    seenTitle = r.seenTitle;
    if (!r.cls) return;                         // 空行 / 元标题 / 表头分隔行
    const src = esc(raw);
    if (r.cls === "row") {                      // Markdown 表格 → 两栏对齐行
      html.push(`<div class="dl-row" data-src="${src}">${r.cells.map(c => `<span>${drRenderLine(c, fields)}</span>`).join("")}</div>`);
      return;
    }
    const cls = { title: "dl-title", to: "dl-to", flat: "dl-flat", att: "dl-att",
                  sign: "dl-sign", h: "dl-h", li: "dl-li" }[r.cls] || "dl-p";
    html.push(`<div class="${cls}" data-src="${src}">${drRenderLine(r.text, fields)}</div>`);
  });
  return html.join("");
}

/* 草稿框外壳：右上角工具条（模板说明 / 编辑 / 复制）钉在框内，正文/编辑区在其下方滚动 */
function draftShell(content, disabled, isHtml, fields) {
  const dis = disabled ? " disabled" : "";
  const body = isHtml ? content : renderDraftBody(content, fields);
  return `
    <div class="draft-wrap" id="dr-wrap">
      <div class="draft-tools">
        <span class="draft-save-tip" id="dr-save-tip"></span>
        <button class="btn small" id="dr-note">模板说明</button>
        <button class="btn small" id="dr-edit"${dis}>编辑</button>
        <button class="btn small" id="dr-copy"${dis}>复制</button>
      </div>
      <div class="note-pop" id="dr-note-pop" hidden>${NOTE_HTML}</div>
      <div class="draft-scroll">
        <div class="draft-body${isHtml ? " muted" : ""}" id="dr-body" spellcheck="false">${body}</div>
        <textarea class="draft-editor" id="dr-editor" spellcheck="false" style="display:none"></textarea>
      </div>
    </div>`;
}

function bindDraftTools() {
  const note = $("#dr-note"), pop = $("#dr-note-pop");
  note.addEventListener("click", (ev) => { ev.stopPropagation(); pop.hidden = !pop.hidden; });
  pop.addEventListener("click", ev => ev.stopPropagation());
  const edit = $("#dr-edit");
  if (edit && !edit.disabled) edit.addEventListener("click", () => {
    if (_draft.editing) exitDraftEdit(true); else enterDraftEdit();
  });
  const copy = $("#dr-copy");
  if (copy && !copy.disabled) copy.addEventListener("click", copyDraft);
  const body = $("#dr-body");
  if (body && !body.dataset.lockBound) {
    body.dataset.lockBound = "1";
    // 删除类操作：只要动到锁字段（选区相交 / 光标紧贴）就拦住 —— 不是「存的时候拒绝」，
    // 是这一下按键就不生效，字原地不动。用户看到的才是「删不掉」。
    body.addEventListener("beforeinput", (e) => {
      const t = e.inputType || "";
      if (!_draft.editing || !/^delete/.test(t)) return;
      const sel = window.getSelection();
      if (!sel || !sel.rangeCount) return;
      if (drTouchesLock(sel.getRangeAt(0), t === "deleteContentBackward")) {
        e.preventDefault();
        toast("灰色的「合同编号」「逾期附注」由系统按合同填，不能删；要更新请重新生成草稿", "err");
      }
    });
    // 粘贴只收纯文本：外部网页/Word 的标签一旦插进来，段落结构和 data-src 就全乱了
    body.addEventListener("paste", (e) => {
      if (!_draft.editing) return;
      e.preventDefault();
      const txt = (e.clipboardData || window.clipboardData).getData("text/plain") || "";
      document.execCommand("insertText", false, txt);
    });
  }
  // 编辑区固定高度、内部滚动，不做自动撑高：一旦按内容改高度，浏览器会在
  // 「高度塌陷成 auto」的瞬间把光标行滚到框底（用户实测的"输入后这一行跳到最下面"）。
}

/* 空态：未生成草稿时也把框和右上角按钮摆出来，「模板说明」随时可查 */
function renderDraftEmpty() {
  _draft = {path: "", cid: "", tpl: "", editing: false, raw: "", fields: {}};
  $("#dr-out").innerHTML = draftShell(
    '<span class="muted">尚未生成草稿：选择合同与文书模板后点「生成草稿」。</span>', true, true, {});
  bindDraftTools();
}

/* 点击草稿框以外任意处 → 收起说明面板 */
document.addEventListener("click", () => {
  const pop = $("#dr-note-pop");
  if (pop) pop.hidden = true;
});

function showDraft(text, meta, ctx) {
  ctx = ctx || {};
  // `raw` 是 token 版正文；`fields` 是锁字段真实值（只在渲染/复制时注入，保存时只认盘上原稿）。
  _draft = {path: ctx.path || "", cid: ctx.contract_id || "", tpl: ctx.template || "",
            editing: false, raw: text || "", fields: ctx.fields || {}};
  $("#dr-out").innerHTML = `
    <div class="row" style="margin-bottom:8px"><span class="muted">${meta}</span></div>
    ${draftShell(_draft.raw, false, false, _draft.fields)}`;
  bindDraftTools();
}

function enterDraftEdit() {
  // 编辑的是**预览 DOM 本身**（contenteditable），锁字段是 contenteditable=false 的独立节点，
  // 不在任何可编辑文本里 —— 选中不了、退格删不掉。textarea 已废弃（它没法局部只读）。
  const body = $("#dr-body"), ta = $("#dr-editor");
  ta.style.display = "none";
  body.style.display = "block";
  body.setAttribute("contenteditable", "true");
  body.classList.add("dr-edit-on");
  body.querySelectorAll(".dl-lock").forEach(s => s.setAttribute("contenteditable", "false"));
  try {
    const r = document.createRange();
    r.selectNodeContents(body); r.collapse(true);
    const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
  } catch (e) { /* 光标摆不上不影响编辑 */ }
  body.focus();
  _draft.editing = true;
  $("#dr-wrap").classList.add("editing");
  const b = $("#dr-edit");
  b.textContent = "编辑中"; b.classList.add("primary");
  // 不再有「编辑框里看不到」这种说法：锁字段就在正文里显示，只是删不掉、选不中。
  $("#dr-save-tip").textContent = "灰色的合同编号/逾期附注由系统生成，不可编辑；点框外保存";
}

/* 退出编辑态；save=true 时把改动写回草稿库（失败则保持编辑态，不丢内容） */
async function exitDraftEdit(save) {
  const body = $("#dr-body"), ta = $("#dr-editor"), tip = $("#dr-save-tip");
  // 编辑区 DOM → token 正文。锁字段节点序列化回 `【合同编号】`/`【逾期附注】`，
  // 后端再按 token 序列校验一遍（前端被改也写不进盘）。
  const val = _draft.editing ? drSerializeBody(body) : _draft.raw;
  if (save && val !== _draft.raw) {
    tip.textContent = "保存中…"; tip.style.color = "";
    let r;
    try {
      r = await api("/api/draft_save", {path: _draft.path, content: val,
        contract_id: _draft.cid, template: _draft.tpl, fields: _draft.fields});
    } catch (e) { r = {ok: false, error: e.message}; }
    if (!r.ok) {
      tip.textContent = "保存失败，仍在编辑：" + (r.error || "未知错误");
      tip.style.color = "var(--danger)";
      toast("保存失败：" + (r.error || "未知错误"), "err");
      return;                                  // 保持编辑态，用户可重试/复制
    }
    _draft.raw = val;
    _draft.path = r.path;
    if (r.fields && typeof r.fields === "object") _draft.fields = r.fields;
    body.innerHTML = renderDraftBody(val, _draft.fields);
    body.classList.remove("muted");
    tip.textContent = r.created ? "已另存到草稿库" : "已保存到草稿库";
    tip.style.color = "var(--ok)";
    loadDraftView();
  } else {
    tip.textContent = "";
  }
  _draft.editing = false;
  ta.style.display = "none";
  body.style.display = "block";
  body.removeAttribute("contenteditable");
  body.classList.remove("dr-edit-on");
  $("#dr-wrap").classList.remove("editing");
  const b = $("#dr-edit");
  b.textContent = "编辑"; b.classList.remove("primary");
}

async function copyDraft() {
  // 「复制」按钮给的是**完整函件**（含合同编号、逾期附注）—— 这是发出去要用的正文。
  // 界面上选不中锁字段是另一件事：那是防止误改，不是要把函件内容删掉。
  const src = _draft.editing ? drSerializeBody($("#dr-body")) : _draft.raw;
  const text = cleanDraftText(src, _draft.fields);
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const t = document.createElement("textarea");
      t.value = text; t.style.position = "fixed"; t.style.opacity = "0";
      document.body.appendChild(t); t.select();
      document.execCommand("copy"); document.body.removeChild(t);
    }
    toast("已复制全文", "ok");
  } catch (e) { toast("复制失败：" + e.message, "err"); }
}

/* 编辑态下点击草稿框以外的任何位置 → 自动保存并退出编辑 */
document.addEventListener("mousedown", (e) => {
  if (!_draft.editing) return;
  const wrap = $("#dr-wrap");
  if (!wrap || wrap.contains(e.target)) return;
  exitDraftEdit(true);
});
function tableHtml(head, rows) {
  return `<thead><tr>${head.map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>` +
    (rows.length ? rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join("")}</tr>`).join("") :
      '<tr><td colspan="99" class="muted">暂无数据</td></tr>') + "</tbody>";
}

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

/* ---------------- 启动 ----------------
 * 初始欢迎语 → 加载运行态势 → 探测模型通道健康。 */
addMsg("assistant", "你好，我是合同管理与催收助手。\n\n我可以：① 解读巡检结果与催收策略；② 解答四层催收 SOP 与谈判话术；"
  + "③ 到「文书工作台」起草催款函等文书（模板原文确定性填充，不经云端模型，生成即入草稿库）。\n\n提示：先点「立即巡检」刷新今日预警。");
loadOverview();
refreshProviders();
renderKbMenu();         // 初始化片段检索菜单
renderProviderMenu();   // 初始化模型通道菜单（2026-11-13 起「上下文」菜单已删除）
renderModeMenu();       // 初始化「回答方式」菜单（默认 AI回答，2026-10-19 第三十二轮）
renderScopeMenu();      // 初始化「统计口径」菜单（默认合算，2026-10-20 双池）
// 池名来自 /api/pools（不是写死的）：首屏渲染时池列表通常还没到，拿到后必须重刷一次菜单，
// 否则按钮上会短暂显示 pool key（ledger/main）。2026-11-27 改。
loadPools().then(function () {
  renderScopeMenu();
  lgFillScope();          // 「当前池」选择项（2026-11-30）
  lgApplyScope();         // 默认只展示第一个池
}).catch(function () {});
applyChatModeHint();    // 按当前回答方式设定输入框占位符（默认智能体）

/* 从智能体独立页（/agent）点合同编号过来：/?open=编号&ref=内部id&name=项目名
 * 直接定位到台账那一行并闪亮。地址栏立刻清干净，免得刷新又跳一次。 */
(function openFromQuery() {
  let q;
  try { q = new URLSearchParams(location.search); } catch (e) { return; }
  const cid = q.get("open");
  if (!cid) return;
  const ref = q.get("ref") || "";
  const name = q.get("name") || "";
  try { history.replaceState(null, "", location.pathname); } catch (e) {}
  // 等首屏数据落地（CONTRACTS 为空时定位不到）
  let tries = 0;
  const go = () => {
    if (typeof gotoLedgerContract !== "function") return;
    if ((typeof CONTRACTS === "undefined" || !CONTRACTS.length) && tries++ < 30) {
      setTimeout(go, 200); return;
    }
    gotoLedgerContract(cid, ref, name);
  };
  setTimeout(go, 300);
})();

/* 对话历史：恢复上次的对话 + 加一个「清空」（2026-12-09 P1）
 * 历史存在 localStorage，按账号分键；这里等 /api/me 拿到 MY_UID 之后再画，
 * 否则会用 anon 的键读到别人的对话。*/
(function initChatHistory() {
  const send = document.getElementById("chat-send");
  if (send && !document.getElementById("chat-clear")) {
    const b = document.createElement("button");
    b.className = "btn";
    b.id = "chat-clear";
    b.type = "button";
    b.textContent = "清空";
    b.title = "清空当前对话（含本地保存的历史）";
    b.style.marginRight = "6px";
    b.addEventListener("click", () => {
      if (!window.confirm("清空当前对话？本地保存的历史也会一起删掉。")) return;
      chatHistClear();
      CHAT_HISTORY = [];
      const log = document.getElementById("chat-log");
      if (log) log.innerHTML = "";
      toast("对话已清空");
    });
    send.parentNode.insertBefore(b, send);
  }
  // MY_UID 由 /api/me 异步设置；轮询几次等它就位后再恢复历史
  let n = 0;
  const tick = () => {
    if (window.MY_UID || n++ > 20) { renderChatHistory(); return; }
    setTimeout(tick, 150);
  };
  tick();
})();
renderDraftEmpty();     // 文书起草：先摆出草稿框外壳与右上角「模板说明」按钮
ctBoot();               // 「新增合同登记」卡：按导入表全量表头渲染（2026-10-17）

/* ---------------- 催收作战台三块卡的「选择池」切换（2026-10-22 第52轮） ----------------
 * 用户口径：「催收队列、动作留痕、动作日志都加上选池栏」。
 *   · 催收队列：切池 → 重载队列（润达池=源表快照；晨越池=合同数据实时投影）；
 *     「按源表重建」在晨越池下不可用（无快照文件），置灰并提示。
 *   · 动作留痕：切池 → 合同下拉按池重填；登记时写入该池。
 *   · 动作日志：切池 → 重载该池动作流水。
 * ⚠️ 顶层绑定一律带元素存在守卫（缺守卫会在脚本加载时抛错、整页交互全废）。 */
(function () {
  const cq = $("#cq-pool");
  if (cq) cq.addEventListener("change", () => {
    syncCqRebuildBtn();
    loadCollectionQueue();
  });
  const ac = $("#ac-pool");
  if (ac) ac.addEventListener("change", () => {
    AC_PDFS = [];                                    // 切池清空待上传附件（避免挂到另一池的动作上）
    const nm = $("#ac-pdf-name"); if (nm) nm.textContent = "";
    renderAcContractOptions();
    const tip = $("#ac-pool-tip");
    if (tip) tip.textContent = acPoolNow() === "main"
      ? `登记的动作写入${poolName("main")}，并在下方「动作日志」按${poolName("main")}查看`
      : `登记的动作写入${poolName("ledger")}，并在下方「动作日志」按${poolName("ledger")}查看`;
  });
  const alc = $("#alc-pool");
  // 在删除模式时退出（setAlDelMode(false) 内部会重载）；否则直接重载 —— 保证恰好刷新一次
  if (alc) alc.addEventListener("change", () => {
    if (AL_DEL_MODE) setAlDelMode(false); else loadActionsTable();
  });
  syncCqRebuildBtn();     // 首屏按当前池设定「按源表重建」可用性
})();

/* 「按源表重建」在主表池下无意义（该池队列是实时投影，没有快照文件）→ 置灰并改提示。 */
function syncCqRebuildBtn() {
  const b = $("#cq-rebuild");
  if (!b) return;
  const main = cqPoolNow() === "main";
  b.disabled = main;
  b.title = main ? `${poolName("main")}队列取自${poolName("main")}合同数据（实时投影），无需按源表重建`
                 : `按「项目收款分析（主表）.xlsx」重建${poolName("ledger")}快照`;
}


/* ==========================================================================
   站内通知 + 权限分配（2026-10-23）
   顶栏小喇叭全站唯一（在 .topbar 里，5 个页面共用）；权限分配在设置页。
   ⚠️ 所有 DOM 访问都带守卫 —— 元素缺失时不能让整页脚本挂掉。
   ========================================================================== */

let BELL_ITEMS = [];
let BELL_OPEN = false;

async function bellLoad() {
  await bellLoadReqs();
  const btn = $("#bell-btn");
  if (!btn) return;
  try {
    const d = await api("/api/notices");
    BELL_ITEMS = Array.isArray(d.items) ? d.items : [];
    const n = Number(d.unread || 0);
    const badge = $("#bell-badge");
    if (badge) {
      badge.hidden = n <= 0;
      badge.textContent = n > 99 ? "99+" : String(n);
    }
    btn.classList.toggle("has-unread", n > 0);
    btn.title = n > 0 ? n + " 条未读消息" : "消息";
    if (BELL_OPEN) bellRender();
  } catch (e) { /* 通知拿不到不影响主流程 */ }
}

/* ---------------- 删企业申请（2026-11-10） ----------------
 * ⚠️ 2026-11-21：节点审核分支已随 11-19 后端删除一并清理 —— 这里原来还加载
 * /api/node_requests（节点审核，恒空死代码），现已移除，只保留删企业申请。 */
let CO_REQ_MAP = {};   // 删企业申请：超管在铃铛里点「确认删除」才真删

async function bellLoadReqs() {
  try {
    const c = await api("/api/company_requests");
    CO_REQ_MAP = {};
    (c.requests || []).forEach(function (r) { CO_REQ_MAP[r.request_id] = r; });
  } catch (e) { CO_REQ_MAP = {}; }
}

// 删企业：铃铛里的「确认删除 / 取消」
async function bellCoReview(rid, approve, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await api("/api/company_del_review", { request_id: rid, approve: approve });
    if (!r.ok) { toast(r.error || "操作失败", "err"); if (btn) btn.disabled = false; return; }
    await bellLoadReqs();
    await bellLoad();
    if (typeof usrLoad === "function") await usrLoad();   // 企业列表立刻跟上
    toast(approve ? "企业已删除" : "已取消删除", approve ? "ok" : "err");
  } catch (err) { toast(err.message, "err"); if (btn) btn.disabled = false; }
}

/* 2026-11-28 用户口径（1.2.176）：**只有项目类通知才跳转**，而且直接落到那份合同。
 * 权限/系统类通知一律不跳 —— 没有系统设置权限的账号点过去只会跳空，用户原话「这个不用，删掉」。
 * `link` 仍是唯一路由字段：`contract:<合同编号>`；`target{pool,ref,cid,name}` 由后端补，
 * 老数据/文件模式解析不到 target 时退回「台账 + 搜索词」，不硬造目标。 */
function noticeTarget(it) {
  const link = String((it && it.link) || "").trim();
  if (link.indexOf("contract:") !== 0) return null;
  const cid = link.slice(9).trim();
  const tg = (it && it.target) || null;
  if (tg && tg.ref) return {view: "ledger", pool: tg.pool || "",
                            ref: String(tg.ref), cid: tg.cid || cid, name: tg.name || ""};
  return {view: "ledger", q: cid};
}

/* 跳到对应项目：切到台账视图 → 直接打开那份合同的节点抽屉。
 * openNodePop 只认 btn.dataset（nodePool/nodeCid/nodeRef），数据不在缓存里时它自己补拉，
 * 所以不必等表格把那一行渲染出来，也别在这里再造一套「取合同」逻辑。 */
function noticeOpenProject(t) {
  const nav = document.querySelector('.nav-item[data-view="ledger"]');
  if (nav) nav.click();
  if (!t || !t.ref) {                       // 只有编号：退回台账搜索，至少落到那份合同附近
    const box = $("#lg-q");
    if (box) box.value = (t && t.q) || "";
    LG_Q = String((t && t.q) || "").trim().toLowerCase();
    if (typeof loadLedger === "function") loadLedger();
    return true;
  }
  const btn = document.createElement("button");
  btn.type = "button";
  btn.dataset.nodePool = t.pool || "ledger";
  btn.dataset.nodeCid = t.cid || "";
  btn.dataset.nodeRef = t.ref;
  // 视图切换后表格会重绘一帧，抽屉等一帧再开，避免刚开就被下一次渲染盖掉
  setTimeout(function () { if (typeof openNodePop === "function") openNodePop(btn); }, 90);
  return true;
}

async function noticeOpen(id, markOnly) {
  const it = BELL_ITEMS.find(function (x) { return String(x.notice_id) === String(id); });
  if (!it) return;
  try { await api("/api/notices_read", {notice_id: id}); } catch (err) {}
  bellToggle(false);
  let navigated = false;
  if (!markOnly) {
    const t = noticeTarget(it);
    if (t && t.view === "ledger") navigated = noticeOpenProject(t);
    // 没有关联项目（权限/历史老通知）：不跳，但要说清"点了发生什么"，否则像点了没反应
    else toast("这条消息没有关联项目，已标记已读");
  }
  await bellLoad();
  return navigated;
}

function noticeIcon(it) {
  if (it.kind === "co_del_req" || it.kind === "co_del_res") return {text: "企", cls: "co"};
  if (it.kind === "perm") return {text: "权", cls: "perm"};
  if (it.kind === "feedback") return {text: "反", cls: "biz"};
  if (String(it.kind || "").indexOf("node") === 0) return {text: "审", cls: "node"};
  return {text: "款", cls: "biz"};
}

function bellRender() {
  const pop = $("#bell-pop");
  if (!pop) return;
  const unread = BELL_ITEMS.filter(x => !x.read_at).length;
  const head = '<div class="bell-head">共 ' + BELL_ITEMS.length + ' 条 · ' + unread + ' 条未读'
    + '<span class="spacer"></span>'
    + (unread ? '<a href="#" data-bell-read-all>全部已读</a>' : "")
    + '</div>';
  const body = BELL_ITEMS.length
    ? BELL_ITEMS.map(function (it) {
        const isCo = it.kind === "co_del_req";
        const isCoRes = it.kind === "co_del_res";
        const k = isCo ? "删企业" : isCoRes ? "删企业结果"
          : it.kind === "feedback" ? "反馈"
          : it.kind === "perm" ? "权限"
          : String(it.kind || "").indexOf("node") === 0 ? "节点" : "业务";
        const cls = it.kind === "perm" ? "" : " biz";
        const ico = noticeIcon(it);
        // 删企业通知：二次输入在前、通知确认在后 —— 这里就是"最后一下"
        let act = "";
        if (isCo) {
          const rid2 = String(it.link || "").replace(/^coreq:/, "");
          const q = CO_REQ_MAP[rid2];
          if (!q) act = '<div class="bell-meta">申请状态：读取中…</div>';
          else if (q.status === "PENDING")
            act = '<div class="bell-act" data-coreq="' + esc(rid2) + '">'
              + '<button class="bell-action danger" data-cr="1" type="button">确认删除</button>'
              + '<button class="bell-action" data-cr="0" type="button">取消</button></div>';
          else if (q.status === "APPROVED")
            act = '<div class="bell-meta ok">已删除 · ' + esc(q.reviewer_name || "") + '</div>';
          else
            act = '<div class="bell-meta">已取消 · ' + esc(q.reviewer_name || "") + '</div>';
        }
        return '<div class="bell-card' + (it.read_at ? "" : " unread") + '" data-notice="' + esc(it.notice_id) + '">'
          + '<div class="bell-ico ' + ico.cls + '">' + ico.text + '</div>'
          + '<div class="bell-main">'
          +   '<div class="bell-title"><span class="kind-tag' + cls + '">' + esc(k) + '</span>'
          +     esc(it.title || "") + (it.read_at ? "" : '<i class="bell-dot" aria-label="未读"></i>') + '</div>'
          +   '<div class="bell-meta">' + esc(String(it.created_at || "").replace("T", " ")) + '</div>'
          +   (it.body ? '<div class="bell-body">' + esc(it.body).replace(/\\n/g, "<br>") + '</div>' : "")
          +   act
          +   '<div class="bell-actions" hidden>'
          +     (noticeTarget(it) ? '<button class="bell-action" type="button" data-bell-act="open">查看对应项目</button>' : "")
          +     '<button class="bell-action" type="button" data-bell-act="read">标记已读</button>'
          +   '</div>'
          + '</div>'
          + '<button class="bell-more" type="button" data-bell-menu="1" aria-label="更多">···</button>'
          + '</div>';
      }).join("")
    : '<div class="bell-empty">暂无消息</div>';
  pop.innerHTML = head + body;
  // 删企业按钮：直接绑 + 阻止冒泡（不让通知条的「查看/已读」抢掉）
  pop.querySelectorAll("[data-cr]").forEach(function (b) {
    b.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      const wrap = b.closest(".bell-act");
      if (wrap && wrap.dataset.coreq) bellCoReview(wrap.dataset.coreq, b.dataset.cr === "1", b);
    });
  });
}

function bellToggle(force) {
  const pop = $("#bell-pop");
  const btn = $("#bell-btn");
  if (!pop || !btn) return;
  BELL_OPEN = (force == null) ? pop.hidden : !!force;
  pop.hidden = !BELL_OPEN;
  btn.setAttribute("aria-expanded", String(BELL_OPEN));
  if (BELL_OPEN) bellRender();
}

(function bellBind() {
  const btn = $("#bell-btn");
  const pop = $("#bell-pop");
  if (btn) btn.addEventListener("click", function (e) { e.stopPropagation(); bellToggle(); });
  if (pop) {
    pop.addEventListener("click", async function (e) {
      e.stopPropagation();
      const all = e.target.closest("[data-bell-read-all]");
      if (all) {
        e.preventDefault();
        try { await api("/api/notices_read", {}); } catch (err) {}
        await bellLoad();
        return;
      }
      if (e.target.closest("[data-cr]") || e.target.closest("[data-coreq]")) return;
      const menuBtn = e.target.closest("[data-bell-menu]");
      if (menuBtn) {
        e.preventDefault();
        const card = menuBtn.closest("[data-notice]");
        const menu = card && card.querySelector(".bell-actions");
        if (menu) menu.hidden = !menu.hidden;
        return;
      }
      const act = e.target.closest("[data-bell-act]");
      if (act) {
        e.preventDefault();
        const card = act.closest("[data-notice]");
        if (card) await noticeOpen(card.dataset.notice, act.dataset.bellAct === "read");
        return;
      }
      const card = e.target.closest("[data-notice]");
      if (card) await noticeOpen(card.dataset.notice, false);
    });
  }
  document.addEventListener("click", function () { if (BELL_OPEN) bellToggle(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && BELL_OPEN) bellToggle(false); });
  if (btn) { bellLoad(); setInterval(bellLoad, 60000); }
})();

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

/* ------------------------------ 当前登录人 / 退出 ------------------------------ */
/* 前端要求的接口契约版本（与 server.CAPS_VERSION 对应）。
 * 2026-10-23 事故：前端更新、后端没重启 → /api/me 没有 can_system →
 * 旧写法 `if (!d.can_system)` 把字段缺失当成"没权限"，**超级管理员也被砍掉「系统与设置」**。
 * 现在的铁律：
 *   ① 只在后端**显式**返回 false 时才隐藏东西；字段缺失一律保持完整（宁可多露，不可少露）。
 *   ② 契约版本对不上就在页面顶部挂红条，让"后端没重启"当场可见，而不是静默降级。 */
const FE_CAPS_VERSION = 3;

function backendStaleBanner(msg) {
  if (document.getElementById("be-stale")) return;
  const bar = document.createElement("div");
  bar.id = "be-stale";
  bar.style.cssText = "position:fixed;left:0;right:0;top:0;z-index:9999;background:#dc2626;color:#fff;"
    + "font-size:13px;padding:8px 14px;text-align:center;box-shadow:0 2px 8px rgba(0,0,0,.2)";
  bar.textContent = "后端未重启或版本不一致：" + (msg || "") + "。请重启服务（关掉 server.py 再启动）后刷新本页。";
  document.body.appendChild(bar);
  document.body.style.paddingTop = "36px";
}

(function whoamiBind() {
  const chip = $("#whoami");
  const out = $("#logout-btn");
  if (chip) {
    api("/api/me").then(function (d) {
      const u = d.user || {};
      chip.textContent = (u.name || u.owner_key || "已登录") + " · " + (d.role_cn || u.role || "");
      // 2026-11-13：当前角色存成全局，发通知弹窗据此决定「超级管理员」这一项显不显示
      // （只有企管 / 公司领导能向超管发，经营部及以下不给勾）。
      window.MY_ROLE = u.role || "";
      // 2026-12-09：对话历史按账号分开存（localStorage），所以要知道当前是谁。
      window.MY_UID = u.user_id || u.account || "";
      // 2026-11-13 方案 B：只读白名单以后端下发的为准（单一真相源），
      // 前端只保留登录/退出这两个必须始终放行的。
      if (d.caps && Array.isArray(d.caps.readonly_allow)) {
        _RO_ALLOW = d.caps.readonly_allow.slice();
        ["/api/login", "/api/logout"].forEach(function (p) {
          if (_RO_ALLOW.indexOf(p) < 0) _RO_ALLOW.push(p);
        });
      }

      // 2026-11-06 用户口径：标题里的版本号别再写死（上次升到 1.2.0 页面还写着 1.1.1）。
      // 以 /api/me 的 api_version 为准，服务端升级后标题自动跟着变。
      if (d.api_version) {
        document.title = `合同催收管理系统 ${d.api_version}`;
        const fv = document.getElementById("foot-version");
        if (fv) fv.textContent = "v" + d.api_version;   // 侧边栏那行也跟着接口走
      }
      const caps = d.caps || null;
      if (!caps) {
        // 后端是旧进程：字段根本不认识 → 什么都不隐藏，并明确报出来
        backendStaleBanner("接口没有 caps 字段（旧版服务）");
      } else if (Number(d.caps_version || 0) !== FE_CAPS_VERSION) {
        backendStaleBanner("接口版本 v" + (d.caps_version || 0) + " ≠ 前端 v" + FE_CAPS_VERSION);
      }

      // 只有**显式 false** 才隐藏；undefined / 缺失 一律视为有权限
      const canSystem = caps ? (caps.system !== false) : true;
      const canLedger = caps ? (caps.ledger !== false) : true;
      // 导入 Excel（2026-11-10 从 canLedger 里拆出来）：润达池全员可看，但导入仍只给管理侧
      const canImport = caps ? (caps.import !== false) : true;
      // 2026-11-04：领导＝只读。write 为 false 时整页进入只读模式：
      // 隐藏「导入 / 新增合同 / 新增节点 / 编辑」等写入口；导出按钮保留。
      const canWrite = caps ? (caps.write !== false) : true;
      // 2026-11-16：这三项以前是前端自己看 role 判断，现在全部由后端下发（单一真相源）。
      // 仍然只认**显式 false** —— 后端旧进程没有这些字段时，界面保持完整。
      const canSuperOnly = caps ? (caps.super_only !== false) : true;   // 超管专属：凭证卡/巡检/队列重建
      const canDrafts = caps ? (caps.drafts !== false) : true;          // 文书工作台
      const canNoticeSuper = caps ? (caps.notice_super !== false) : true; // 发通知勾"超级管理员"
      window.CAPS = caps || {};
      /* 2026-12-10 用户口径：从 agent 页返回 SaaS 时，左侧「系统与设置」会先冒出来半秒再消失。
       * 原因：菜单是 HTML 里写死的，caps（权限）要等 /api/me 回来才移除 super-only 元素。
       * 现在改成 CSS 默认藏（body:not(.caps-ready) .super-only），拿到 caps 才解锁 ——
       * 超管是"稍晚出现"，普通用户是"从头到尾看不见"，都不会闪。 */
      document.body.classList.add("caps-ready");
      /* 2026-12-10：所有"按权限才可见"的块，caps 到达前由 CSS 一律藏住
       * （data-caps 标记 + body 类解锁），避免刷新后半秒内闪出来。
       * 3 秒兜底只加 caps-ready —— 万一 /api/me 挂了，设置页/文书/写入口仍然藏住，
       * 宁可超管临时点不到，也不能让普通用户摸进账号管理或改数据。 */
      if (canSystem) document.body.classList.add("caps-sys");
      if (canDrafts) document.body.classList.add("caps-drafts");
      if (canImport) document.body.classList.add("caps-import");
      if (canWrite) document.body.classList.add("caps-write");
      // 2026-11-10：巡检是系统级动作（全库输出），只给超管 —— 其他人连按钮都不显示，
      // 免得点了弹「只对超级管理员开放」。
      if (!canSuperOnly) {
        const pb = $("#quick-patrol");
        if (pb) pb.remove();
        const pt = $("#patrol-tip");
        if (pt) pt.textContent = "";
        // 队列重建会按全局源表覆盖快照，同样只给超管（2026-11-10）
        const rb = $("#cq-rebuild");
        if (rb) rb.remove();
      }
      window.CAN_WRITE = canWrite;
      document.body.classList.toggle("no-write", !canWrite);
      if (!canWrite) {
        // 2026-12-10：删除合同也属于写入口（原来漏了，只读身份能看到按钮，点了才 403）
        ["#imp-card", "#ed-card", "#ct-card",
         "#lg-open-imp", "#lg-open-ct", "#lg-open-ed", "#lg-open-del"].forEach(function (sel) {
          const el = document.querySelector(sel);
          if (el) el.remove();
        });
        // 新增合同登记那张卡没有 id：按内容定位（含 #ct-submit 的 .card）
        const ctBtn = $("#ct-submit");
        const ctCard = ctBtn && ctBtn.closest(".card");
        if (ctCard) ctCard.remove();
        const edBtn = $("#ed-save");
        const edCard = edBtn && edBtn.closest(".card");
        if (edCard) edCard.remove();
      }
      /* 2026-12-10 修：这段原来**嵌在 `if (!canWrite)` 里面** —— 只有"只读身份"才会走到。
       * 万一以后出现"能写但不能看文书"的角色，文书工作台就永远收不掉。现在独立判断。 */
      if (!canDrafts) {
        const dnav = document.querySelector('.nav-item[data-view="drafts"]');
        if (dnav) dnav.remove();
        const dview = $("#view-drafts");
        if (dview) dview.remove();
        const curNav = document.querySelector(".nav-item.active");
        if (!curNav || curNav.dataset.view === "drafts") {
          const chat = document.querySelector('.nav-item[data-view="chat"]');
          if (chat) chat.click();
        }
      }

      if (!canSystem) {
        // 2026-11-28：设置页父项已包进 .nav-group，整组删 —— 只删 nav-item 会留下一个空壳箭头
        const nav = document.querySelector('.nav-group[data-group="settings"]');
        if (nav) nav.remove();
        const view = $("#view-settings");
        if (view) view.remove();
        const cur = document.querySelector(".nav-item.active");
        if (!cur || cur.dataset.view === "settings") {
          const chat = document.querySelector('.nav-item[data-view="chat"]');
          if (chat) chat.click();
        }
      }
      // 2026-11-10：企业管理员能进设置页（管本企业账号），但云端模型/ima/WorkBuddy
      // 这些凭证页是超管的，别让企管看到也点不到（接口本来就 403）。
      // 2026-11-16：判据改为 caps.super_only（后端下发），不再前端自己比 role。
      if (!canSuperOnly) {
        document.querySelectorAll("#view-settings .super-only").forEach(function (el) { el.remove(); });
        // 凭证页被删了，二级菜单里对应的子项也得跟着收 —— 否则点下去切不到页
        document.querySelectorAll(".nav-sub-item.super-only").forEach(function (el) { el.remove(); });
        // 当前页可能正好是被删的凭证页，回落到权限分配
        if (typeof showSettingsPage === "function"
            && !document.querySelector('#view-settings .settings-panel[data-settings-panel="' + SETTINGS_PAGE + '"]')) {
          showSettingsPage("perm", {refresh: false});
        }
      }
      // 2026-11-10 用户口径：润达池对**所有身份**开放（数据靠片区行过滤挡），
      // 所以这里不再因为 canLedger 去删池卡片/池下拉。真正要收的是「一键导入 Excel」。
      if (!canImport) {
        // 一键导入只对经营部/企业管理员/领导/超管开放（后端 /api/import 同一判据 SEE_ALL_ROLES）。
        const impCard = $("#imp-card");
        if (impCard) impCard.remove();
        const impBtn = $("#lg-open-imp");
        if (impBtn) impBtn.remove();       // 入口按钮跟着一起收
      }
    }).catch(function (e) { /* 401 已被 api() 跳走 */ });
  }
  if (out) out.addEventListener("click", async function () {
    // 2026-11-13：这里**不走 api()** —— 那层有"只读身份禁写"的拦截，退出会被误拦。
    // 直接 fetch，任何身份都一定能注销会话；失败也照样跳登录页，不留悬念。
    try {
      await fetch("/api/logout", {method: "POST",
        headers: {"Content-Type": "application/json"}, body: "{}"});
    } catch (e) { /* 网络断了也跳登录页 */ }
    // 2026-11-19：退出时把内存里的合同数据、ETag 一起清掉（共用电脑，不留上一个人的数据）
    try { apiCacheReset(); } catch (e) {}
    location.replace("/login");
  });
})();


/* ============================ 库概念已下线（2026-11-27） ============================
 * 历史：2026-10-24 曾在一个池下再分「库」（＝导入时的一张工作表），池后面挂一个库下拉，
 * 选库 = 只看那张表。实际一直是一池一库（线上 lib 表只有 2 行），这一层只增加
 * 一次 JOIN、一堆空目录依赖和「跨库同名列串号」的事故（2026-11-24 未收款写错列）。
 *
 * 2026-11-19 前端先把库下拉撤了，`libNow()` 恒返回空串；
 * 2026-11-27 后端把 `lib` 表和三处 `lib_id` 一起删掉，作用域改成 (企业, 池)。
 * 现在这里连 `libNow()` 都不需要了 —— 所有调用点已改为不传 `lib` 参数。
 * ================================================================================ */

/* ---------------- 单元格「看全文」浮层（2026-10-27） ----------------
 * 用户口径：「每一个区块鼠标移过去高亮灰色，点击以后二级菜单显示完整信息」。
 * 起因：润达池 38 列，单元格内容被 ellipsis 截断，看不全。
 * 做法：所有带 data-tf 的表格单元格可点 → 弹出只读浮层，标题=列名，正文=完整文本。
 * 注意：不能抢掉单元格里的既有控件（链接/按钮/下拉/勾选框/备注按钮/节点按钮）。
 */
/* ============ 合同详情（2026-12-10 用户口径）============
 * 台账**双击一行** → 打开这份合同的完整详情，样式同「台账修改」，但**全部只读**。
 * 单击仍然是"选中这一行"（行高亮），不弹任何浮层。
 * 数据：`/api/edit_field_set`（只读调用，不改任何东西） 拿全部栏位 + 合同 brief 里的节点。
 * 同一份数据也是给 agent 用的接口（GET /api/contract_detail），前端这里只是先消费它。
 */
async function openContractDetail(pool, cid, ref) {
  const card = $("#cd-card");
  if (!card || !cid) return;
  lgModalOpen("#cd-card", "合同详情（只读）");
  $("#cd-cid").textContent = "读取中…";
  $("#cd-name").textContent = "";
  $("#cd-body").innerHTML = '<div class="muted" style="padding:8px 0">正在读取…</div>';
  try {
    const p = String(pool || "ledger");
    const d = await api((p === "main" ? "/api/rm_edit_field_set" : "/api/edit_field_set"),
                        {contract_id: cid});
    if (!d.ok) throw new Error(d.error || "读取失败");
    const fields = (d.all_fields && d.all_fields.length) ? d.all_fields : [];
    const vals = d.values || {};
    const labels = d.labels || {};
    $("#cd-cid").textContent = contractLabel(d.contract_id || cid);
    $("#cd-name").textContent = String(vals.name || "");
    const _c = (function () { try { return contractOf(p, ref || "", cid) || {}; } catch (e) { return {}; } })();
    const rows = fields.map(function (f) {
      // 2026-12-10：「所属片区」不再露出（片区已并入区），详情里也一致
      if (f.key === "zone") return "";
      const lab = f.label || labels[f.key] || f.key;
      let raw = vals[f.key];
      // 「区」这一栏在源表里是动态列（x8），很多行为空 —— 用合同主档的 district 兜底，
      // 否则详情里「区」是「—」而「所属片区」却有值，两个口径打架。
      if (String(lab).trim() === "区" && (raw == null || raw === "")) raw = _c.district;
      if (raw == null || raw === "") {
        return '<div class="cd-row"><span class="k">' + esc(lab) + '</span>'
          + '<span class="v muted">—</span></div>';
      }
      // 金额列按「¥123,273.00」显示（与台账同一套 fmtY），别在这里吐裸数字
      const isMoney = LG_MONEY_KEYS.has(f.key);
      const v = isMoney ? fmtY(raw) : String(raw);
      return '<div class="cd-row"><span class="k">' + esc(lab) + '</span>'
        + '<span class="v">' + esc(v) + "</span></div>";
    }).join("");
    // 节点（只读列表）
    let nodesHtml = "";
    try {
      const c = contractOf(p, ref || "", cid);
      const ns = visibleNodes((c || {}).nodes || []);
      nodesHtml = ns.length
        ? '<div class="cd-sec">应收节点（' + ns.length + "）</div>"
          + '<table class="cd-nodes"><thead><tr><th>节点</th><th>金额</th><th>已收</th><th>应付日</th><th>状态</th></tr></thead><tbody>'
          + ns.map(function (n) {
              return "<tr><td>" + esc(dispNodeId(n.node_id) + " · " + (n.desc || "")) + "</td>"
                + "<td>" + fmtY(n.amount) + "</td><td>" + fmtY(n.paid_amount) + "</td>"
                + "<td>" + esc(n.due_date || "—") + "</td><td>" + esc(n.status || "—") + "</td></tr>";
            }).join("") + "</tbody></table>"
        : '<div class="cd-sec">应收节点</div><div class="muted">（该合同还没有明细节点）</div>';
    } catch (e) {}
    /* 2026-12-10 用户口径：详情里要能看到逾期状态，而且和单击浮层一样给出完整说明
     * （「逾期 1290 天（保修期 2 年，已扣除）· 判定原因」），不能只写"逾期"两个字。 */
    let ovdHtml = "";
    try {
      const _st = _c.overdue_status, _d = _c.overdue_days_new;
      if (_st) {
        const pair = ovdCellCompact(_st, _d, _c.overdue_reason, _c.overdue_days_basis);
        const tmp = document.createElement("div");
        tmp.innerHTML = pair[1] || "";
        const bd = tmp.querySelector("[data-ovd-full]");
        const full = bd ? String(bd.getAttribute("data-ovd-full") || "") : String(pair[0] || "");
        ovdHtml = '<div class="cd-ovd"><span class="k">逾期状态</span>'
          + '<span class="v">' + (pair[1] || "—")
          + (full && full !== pair[0] ? ' <span class="cd-ovd-full">' + esc(full) + "</span>" : "")
          + "</span></div>";
      }
    } catch (e) {}
    $("#cd-body").innerHTML = ovdHtml + '<div class="cd-grid">' + rows + "</div>" + nodesHtml;
  } catch (e) {
    $("#cd-cid").textContent = cid;
    $("#cd-body").innerHTML = '<div class="muted">读取失败：' + esc(e.message || e) + "</div>";
  }
}
/* 催收队列的行只有源表列（没有档案编号），靠「项目名称」反查当前池的合同。
 * 快照里可能留着已删除的历史项目 —— 对不上就明确提示，不静默失败。 */
function cqRowContract(tr) {
  const cols = (F_CQ && F_CQ.cols) || [];
  const i = cols.indexOf("项目名称");
  if (i < 0) return null;
  const td = tr.children[i];
  const nm = td ? String(td.textContent || "").trim() : "";
  if (!nm) return null;
  const pool = cqPoolNow();
  const list = pool === "main" ? POOL_CONTRACTS : CONTRACTS;
  return (list || []).find(function (x) { return String(x.name || "").trim() === nm; }) || null;
}
/* 双击行 → 详情（2026-12-10 用户口径：催收队列与台账保持同一个交互）。
 * 单击由全局 click 委托负责选中（rowHlMark），两者互不干扰。 */
document.addEventListener("dblclick", function (e) {
  if (e.target.closest("button,a,input,select,label,textarea")) return;   // 控件上的双击不算
  const cqtr = e.target.closest && e.target.closest("#cq-table tbody tr");
  if (cqtr) {
    const c = cqRowContract(cqtr);
    if (!c) { toast("队列里这条对不上台账合同（快照里可能留着已删除的项目）", "err"); return; }
    openContractDetail(cqPoolNow(), c.contract_id, c.id);
    return;
  }
  const tr = e.target.closest && e.target.closest("#lg-contracts tbody tr, #rm-contracts tbody tr");
  if (!tr) return;
  const b = tr.querySelector("[data-node-cid]");
  if (!b) return;
  const pool = tr.closest("#rm-contracts") ? "main" : "ledger";
  openContractDetail(pool, b.getAttribute("data-node-cid"),
                     b.getAttribute("data-node-ref") || "");
});

/* 单击弹「看全文」浮层的总开关（2026-12-10 关闭，见下方委托里的说明） */
const CELL_POP_ENABLED = false;

const cellPopEl = () => $("#cell-pop");
function closeCellPop() {
  const p = cellPopEl();
  if (p) { p.hidden = true; p.innerHTML = ""; }
}
function placeCellPop(td) {
  const p = cellPopEl();
  if (!p || !td) return;
  const r = td.getBoundingClientRect();
  const w = p.offsetWidth || 320, h = p.offsetHeight || 140;
  const left = Math.min(Math.max(8, Math.round(r.left)), Math.max(8, window.innerWidth - w - 8));
  let top = Math.round(r.bottom + 6);
  if (top + h > window.innerHeight - 8) {
    const above = Math.round(r.top - h - 6);
    top = above >= 8 ? above : Math.max(8, window.innerHeight - h - 8);
  }
  p.style.top = top + "px";
  p.style.left = left + "px";
}
document.addEventListener("click", function (e) {
  // 点浮层外面 → 关掉
  const pop = cellPopEl();
  if (pop && !pop.hidden && !e.target.closest("#cell-pop")) closeCellPop();
  if (e.target.closest("[data-cell-close]")) { closeCellPop(); return; }

  const td = e.target.closest("td");
  if (!td) return;
  /* 2026-12-10 用户口径：「把单击跳出白色框的功能关了」。
   * 所有表格单击都不再弹「看全文」小浮层 —— 完整信息改由**双击行**打开「合同详情」查看
   * （台账/催收队列都支持，且详情里含逾期天数与判定原因，信息比浮层全）。
   * 保留下面整套实现与 closeCellPop，将来要恢复把开关改回 true 即可。 */
  if (!CELL_POP_ENABLED) return;
  // 2026-12-01：空表提示行只是背景文字，点了不该弹「看全文」
  if (td.classList.contains("tf-empty")) return;
  const table = td.closest("table[data-tf]");
  if (!table) return;

  // 2026-12-01 用户口径：智能工作台点「合同编号 / 合同」**直接跳到台账**那一行，
  // 不再弹一个只写着编号的小浮层。
  const go = e.target.closest("[data-goto-cid]");
  if (go) {
    gotoLedgerContract(go.getAttribute("data-goto-cid") || "",
                       go.getAttribute("data-goto-ref") || "",
                       go.getAttribute("data-goto-name") || "");
    return;
  }

  // 单元格里有可交互控件时，交给控件自己处理
  if (e.target.closest("button,a,input,select,label,textarea," +
      ".node-btn,.al-note-btn,.cid-link,.cq-hlabel,[data-cid],[data-node-attup],[data-node-pay]")) return;

  /* 2026-12-01 用户口径：「整个智能工作台部分所有点击具体列的某一项都别弹出小菜单了
   * （除了逾期那一栏）」。首页合同概况与今日待办都按这条走 —— 只有表头含「逾期」的列
   * 保留浮层（那里要看「逾期 1290 天（保修期 2 年，已扣除）」的完整文案）。 */
  /* 2026-12-10 用户口径：台账两池单击**不再弹「看全文」小浮层** —— 单击＝选中这一行（行高亮），
   * 双击才打开完整详情（见 bindLedgerRowDblClick）。这里直接放行，避免"点一下冒个框"打断操作。 */
  if (table.id === "lg-contracts" || table.id === "rm-contracts") return;

  const _isHomeTable = (table.id === "wb-contracts" || table.id === "dash-alerts");
  if (_isHomeTable) {
    const _hr = table.querySelector("thead tr");
    const _i = Array.prototype.indexOf.call(td.parentElement.children, td);
    const _th = _hr && _hr.children[_i];
    const _ht = _th ? String(_th.textContent || "").replace(/[▾⋮]/g, "").trim() : "";
    if (_ht.indexOf("逾期") < 0) return;
  }

  // 2026-12-01：台账逾期列只画状态胶囊，完整天数与口径挂在 data-ovd-full 上 ——
  // 点开「看全文」必须显示完整那句（「逾期 1290 天（保修期 2 年，已扣除）」），
  // 而不是只看得到「逾期」两个字。
  const ovdFull = td.querySelector("[data-ovd-full]");
  const text = ovdFull
    ? String(ovdFull.getAttribute("data-ovd-full") || "").trim()
    : (td.innerText || "").trim();
  if (!text) return;
  const idx = Array.prototype.indexOf.call(td.parentElement.children, td);
  const headRow = table.querySelector("thead tr");
  const th = headRow && headRow.children[idx];
  const title = th ? String(th.textContent || "").replace(/[▾⋮]/g, "").trim() : "";
  const p = cellPopEl();
  if (!p) return;
  p.hidden = false;
  p.innerHTML = '<div class="cq-pop-head"><span class="cq-pop-title">' + esc(title || "内容") + '</span>'
    + '<button type="button" class="cq-pop-x" data-cell-close aria-label="关闭">×</button></div>'
    + '<div class="cell-pop-body">' + esc(text) + '</div>';
  placeCellPop(td);
});
// 页面滚动/表格滚动时收起（位置会失真）
window.addEventListener("scroll", function () { closeCellPop(); }, true);
window.addEventListener("resize", function () { closeCellPop(); });


/* ==========================================================================
   发通知（2026-11-10 用户口径）
   顶栏铃铛右边的「发通知」→ 选项目（可搜索，只搜得到自己的）→ 填内容 → 发送；
   发送人、发送时间由服务端自动带上。
   ========================================================================== */
(function sendBind() {
  const btn = $("#send-btn"), pop = $("#send-pop"), closeBtn = $("#send-close");
  if (!btn || !pop) return;
  const inp = $("#send-proj"), sug = $("#send-sug"), txt = $("#send-text");
  const go = $("#send-go"), tip = $("#send-tip"), searchBtn = $("#send-proj-search");
  let SEND_CID = "";

  function openSend() {
    pop.hidden = false;
    inp.value = ""; txt.value = ""; tip.textContent = ""; SEND_CID = "";
    if (sug) sug.hidden = true;
    // 2026-11-13：接收部门默认勾 经营部/公司领导/企业管理员；
    // 「超级管理员」整项按角色显示 —— 只有企管、公司领导（和超管自己）看得到，且默认不勾。
    const supRow = $("#send-dept-super");
    if (supRow) {
      // 2026-11-16：改为后端下发的 caps.notice_super（原来前端硬编码一份角色名单）。
      // 仍按"显式 false 才隐藏"：字段缺失（后端旧进程）时保持显示。
      const canSuper = (window.CAPS && window.CAPS.notice_super !== undefined)
        ? (window.CAPS.notice_super !== false)
        : (["ent_admin", "leader", "super"].indexOf(window.MY_ROLE || "") >= 0);
      supRow.hidden = !canSuper;
      const cb = supRow.querySelector("input");
      if (cb) cb.checked = false;
    }
    document.querySelectorAll("#send-depts input[type=checkbox]").forEach(function (cb) {
      if (cb.value !== "super") cb.checked = true;
    });
    inp.focus();
  }
  function closeSend() { pop.hidden = true; if (sug) sug.hidden = true; }

  btn.addEventListener("click", function (e) { e.stopPropagation(); pop.hidden ? openSend() : closeSend(); });
  if (closeBtn) closeBtn.addEventListener("click", closeSend);
  document.addEventListener("click", function (e) {
    if (pop.hidden) return;
    if (pop.contains(e.target) || btn.contains(e.target)) return;
    closeSend();
  });

  async function doSearch() {
    const q = (inp.value || "").trim();
    tip.textContent = "搜索中…";
    try {
      const d = await api("/api/contract_search?q=" + encodeURIComponent(q));
      const items = d.items || [];
      if (!items.length) {
        sug.innerHTML = '<div style="padding:10px" class="muted">没有找到你能看到的项目</div>';
        tip.textContent = "没有匹配的项目";
      } else {
        sug.innerHTML = items.map(function (it) {
          return '<button type="button" data-cid="' + esc(it.contract_id) + '"'
            + ' data-name="' + esc(it.name) + '">'
            + esc(it.label || it.contract_id) + ' · ' + esc(it.name)
            + '<span class="sug-sub">' + esc(it.zone || "无片区") + ' · ' + esc(it.contract_id)
            + '</span></button>';
        }).join("");
        tip.textContent = "";
      }
      sug.hidden = false;
    } catch (e) { tip.textContent = "搜索失败：" + e.message; }
  }

  if (searchBtn) searchBtn.addEventListener("click", function (e) { e.stopPropagation(); doSearch(); });
  inp.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); doSearch(); } });
  inp.addEventListener("input", function () { SEND_CID = ""; });
  sug.addEventListener("click", function (e) {
    const b = e.target.closest("[data-cid]");
    if (!b) return;
    e.stopPropagation();
    SEND_CID = b.dataset.cid;
    inp.value = (b.dataset.name || "") + "（" + SEND_CID + "）";
    sug.hidden = true;
    tip.textContent = "";
  });

  go.addEventListener("click", async function () {
    if (!SEND_CID) { tip.textContent = "请点放大镜搜索并选中一个项目"; return; }
    if (!txt.value.trim()) { tip.textContent = "请填写通知内容"; return; }
    // 2026-11-13：把勾选的接收部门一起发过去（服务端还会再校验一次角色，不信前端）
    const depts = Array.prototype.slice.call(
      document.querySelectorAll("#send-depts input[type=checkbox]"))
      .filter(function (cb) { return cb.checked; })
      .map(function (cb) { return cb.value; });
    if (!depts.length) { tip.textContent = "请至少选择一个接收部门"; return; }
    go.disabled = true;
    try {
      const r = await api("/api/notice_send",
                          { contract_id: SEND_CID, text: txt.value.trim(), depts: depts });
      if (!r.ok) { tip.textContent = r.error || "发送失败"; go.disabled = false; return; }
      toast(r.message || "已发送", "ok");
      closeSend();
      if (typeof bellLoad === "function") bellLoad();
    } catch (e) { tip.textContent = e.message; }
    go.disabled = false;
  });
})();


/* ==========================================================================
   操作日志（2026-11-10 用户口径）
   企管只看本企业；超管可按公司切换（默认只显示一家）。
   数据来自分发器统一记录，不依赖各接口埋点。
   ========================================================================== */
// 2026-11-28：筛选搬到表头，状态存这里（重渲染后按它回填表头按钮上的当前值）
const AUDIT_STATE = { company: "", role: "", result: "",
                      action: "", target_type: "", user_id: "", days: "" };
// 最近一次查询结果（导出 CSV 用，不再打一次接口）
let AUDIT_LAST = { events: [], total: 0 };
// 表头筛选的可选值，由 /api/audit_events 的 facets 回填
const AUDIT_FACETS = { actions: [], roles: [], targets: [], users: [] };
const AE_ROLE_CN = { super: "超级管理员", ent_admin: "企业管理员", hq: "经营部",
                     leader: "领导", zone: "片区经理", clerk: "项目负责人" };
const AE_TARGET_CN = { contract: "合同", node: "节点", action: "催收动作", user: "账号",
                       company: "企业", pool: "池", draft: "文书", notice: "通知",
                       settings: "设置", system: "系统", node_request: "节点申请" };

async function loadAuditEvents() {
  const tip = $("#audit-tip"), t = $("#audit-table");
  if (!tip || !t) return;
  tip.textContent = "加载中…";
  try {
    const p = new URLSearchParams();
    if (AUDIT_STATE.company) p.set("company", AUDIT_STATE.company);
    const q = (($("#audit-q") || {}).value || "").trim();
    if (q) p.set("q", q);
    // 2026-11-12：只看我自己（超管勾选时跨全部企业看，企管仍限本企业）
    const mineEl = $("#audit-mine");
    if (mineEl && mineEl.checked) p.set("mine", "1");
    // 2026-11-28 用户口径：筛选只要粗粒度 —— 结果 = 成功 / 失败，不做「成功-某某操作」细分。
    // 控件在表头（见 renderAuditTable），这里只读状态。
    if (AUDIT_STATE.result) p.set("result", AUDIT_STATE.result);
    if (AUDIT_STATE.role) p.set("role", AUDIT_STATE.role);
    if (AUDIT_STATE.action) p.set("action", AUDIT_STATE.action);
    if (AUDIT_STATE.target_type) p.set("target_type", AUDIT_STATE.target_type);
    if (AUDIT_STATE.user_id) p.set("user_id", AUDIT_STATE.user_id);
    if (AUDIT_STATE.days) p.set("days", AUDIT_STATE.days);
    p.set("limit", "200");
    const d = await api("/api/audit_events?" + p.toString());
    if (!d.ok) {
      tip.textContent = d.error || "无权查看";
      t.innerHTML = "";
      return;
    }
    const wrap = $("#audit-company-wrap"), sel = $("#audit-company");
    if (sel && wrap) {
      if (d.can_switch) {
        wrap.style.display = "";
        sel.innerHTML = (d.companies || []).map(function (c) {
          return '<option value="' + esc(c.id) + '">' + esc(c.name) + "（" + (c.count || 0) + "）</option>";
        }).join("");
        if (d.company_id) sel.value = d.company_id;
        // 勾了「只看我自己」= 跨企业看，企业下拉就不该再让人选
        sel.disabled = !!d.mine;
        sel.title = d.mine ? "已勾选「只看我自己」，此处跨全部企业" : "";
      } else {
        wrap.style.display = "none";       // 企管：锁定本企业，不给切
      }
    }
    AUDIT_STATE.company = d.company_id || "";
    AUDIT_LAST = { events: d.events || [], total: Number(d.total || 0) };
    if (d.facets) {
      AUDIT_FACETS.actions = d.facets.actions || [];
      AUDIT_FACETS.roles = d.facets.roles || [];
      AUDIT_FACETS.targets = d.facets.targets || [];
      AUDIT_FACETS.users = d.facets.users || [];
    }
    renderAuditTable(d.events || []);
    const shown = (d.events || []).length;
    // 2026-11-28：有筛选时 d.total 仍是「全企业总数」，说「共 485 条」会让人以为筛错了 —
    // 改成说筛选后多少条；到 200 上限时提示再缩小范围。
    const filtering = !!(q || AUDIT_STATE.role || AUDIT_STATE.result || AUDIT_STATE.action
      || AUDIT_STATE.target_type || AUDIT_STATE.user_id || AUDIT_STATE.days
      || (mineEl && mineEl.checked));
    if (!shown) {
      tip.textContent = filtering ? "当前筛选条件下 0 条" : "暂无操作记录";
    } else if (filtering) {
      tip.textContent = "筛选后 " + shown + " 条"
        + (shown >= 200 ? "（已达 200 条上限，请再缩小范围）" : "");
    } else {
      tip.textContent = "共 " + (d.total || shown) + " 条，显示最近 " + shown + " 条";
    }
  } catch (e) {
    tip.textContent = "加载失败：" + e.message;
  }
}

// 失败原因在 detail 尾部（"… | 失败：xxx"），拆出来单独显示（2026-11-12）
function auditFailReason(detail) {
  const s = String(detail || "");
  const i = s.indexOf("| 失败：");
  if (i >= 0) return s.slice(i + 4).trim();
  if (s.startsWith("失败：")) return s.slice(3).trim();
  return "";
}

// 详情里常见字段的中文名（后端新日志已经是中文，这里主要兜历史记录）
const AUDIT_KEY_CN = {
  contract_id: "合同编号", contract_name: "合同名称", node_id: "节点编号",
  file_name: "文件名", pool: "池", lib: "库", name: "名称", key: "池标识",
  company_id: "企业", request_id: "申请号", user_id: "账号ID", account: "账号",
  role: "身份", zones: "片区", path: "文件", amount: "金额", due_date: "到账日",
  paid_amount: "已收金额", invoice_no: "发票号", changes: "改动", text: "内容",
  status: "状态", q: "关键词", limit: "条数",
};

function auditDetailCn(raw) {
  const t = String(raw || "").trim();
  if (!t) return "";
  if (t.charAt(0) !== "{") return t;          // 已经是后端生成的中文摘要
  try {
    const o = JSON.parse(t);
    return Object.keys(o).map(function (k) {
      const v = (o[k] && typeof o[k] === "object") ? JSON.stringify(o[k]) : String(o[k]);
      return (AUDIT_KEY_CN[k] || k) + "=" + v;
    }).join("；");
  } catch (e) {
    // 解析不了就退化成键名替换，至少别再显示一串英文键
    return t.replace(/"([a-zA-Z_]+)"\s*:/g, function (m, k) {
      return (AUDIT_KEY_CN[k] || k) + "=";
    }).replace(/[{}\[\]"]/g, "");
  }
}

/* 2026-11-28 用户口径：表头名字右边加个**三角**就行，不要一下拉框把表头撑成两行。
 * 点三角弹菜单（挂 body，position:fixed，不会被 .scroll 裁掉）。 */
function aeFilterBtn(kind, label, cur, curText) {
  return '<button type="button" class="ae-fbtn' + (cur ? " on" : "") + '"'
    + ' data-ae-f="' + kind + '" aria-haspopup="true">'
    + '<span>' + esc(label) + (curText ? ' · ' + esc(curText) : "") + "</span>"
    + '<i class="ae-caret"></i></button>';
}

/* 2026-11-28：导出当前筛选结果（用户「这个页面太少了多一些元素」）。
 * 用已渲染的那批数据，不再打一次接口；BOM 保证 Excel 中文不乱码。 */
function aeExportCsv() {
  const rows = (AUDIT_LAST && AUDIT_LAST.events) || [];
  if (!rows.length) { toast("当前没有可导出的记录"); return; }
  const q = function (v) { return '"' + String(v == null ? "" : v).replace(/"/g, '""') + '"'; };
  const lines = [["时间", "操作人", "IP", "身份", "操作", "对象", "详情", "结果"].map(q).join(",")];
  rows.forEach(function (r) {
    lines.push([
      r.ts, r.user_name, r.ip,
      AE_ROLE_CN[r.role] || r.role || "",
      r.action,
      r.target_name || r.target_id || "",
      String(r.detail || "").replace(/\s+/g, " ").slice(0, 800),
      r.result === "FAILED" ? "失败" : "成功",
    ].map(q).join(","));
  });
  const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "操作日志_" + new Date().toISOString().slice(0, 10) + ".csv";
  document.body.appendChild(a);
  a.click();
  setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 600);
  toast("已导出 " + rows.length + " 条");
}

function aeCloseMenu() {
  const m = document.getElementById("ae-menu");
  if (m) m.remove();
}

function aeOpenMenu(btn) {
  aeCloseMenu();
  const kind = String(btn.dataset.aeF || "");
  const cur = String(AUDIT_STATE[kind] || "");
  let items = [];
  if (kind === "days") {
    items = [{ v: "1", t: "今天" }, { v: "7", t: "近 7 天" }, { v: "30", t: "近 30 天" }];
  } else if (kind === "result") {
    items = [{ v: "ok", t: "成功" }, { v: "fail", t: "失败" }];
  } else if (kind === "role") {
    items = (AUDIT_FACETS.roles || []).map(function (o) {
      return { v: o.v, t: AE_ROLE_CN[o.v] || o.v, n: o.n };
    });
  } else if (kind === "action") {
    items = (AUDIT_FACETS.actions || []).map(function (o) { return { v: o.v, t: o.v, n: o.n }; });
  } else if (kind === "target_type") {
    items = (AUDIT_FACETS.targets || []).map(function (o) {
      return { v: o.v, t: AE_TARGET_CN[o.v] || o.v, n: o.n };
    });
  } else if (kind === "user_id") {
    items = (AUDIT_FACETS.users || []).map(function (o) {
      return { v: o.v, t: o.name || o.v, n: o.n };
    });
  }
  if (!items.length) {
    // 没有可选值（例如这一列在这个企业下全空）就别弹一个空菜单
    toast("这一列没有可筛选的值");
    return;
  }
  const m = document.createElement("div");
  m.className = "ae-menu";
  m.id = "ae-menu";
  m.innerHTML = '<button type="button" class="ae-mi' + (cur ? "" : " on") + '" data-v="">全部</button>'
    + items.map(function (o) {
        return '<button type="button" class="ae-mi' + (String(o.v) === cur ? " on" : "") + '"'
          + ' data-v="' + esc(String(o.v)) + '">'
          + '<span>' + esc(o.t) + "</span>"
          + (o.n != null ? '<em>' + o.n + "</em>" : "") + "</button>";
      }).join("");
  document.body.appendChild(m);
  const r = btn.getBoundingClientRect();
  const w = Math.max(180, Math.min(260, m.offsetWidth || 200));
  m.style.width = w + "px";
  m.style.left = Math.max(8, Math.min(r.left, window.innerWidth - w - 12)) + "px";
  m.style.top = Math.min(r.bottom + 4, window.innerHeight - 80) + "px";
  m.addEventListener("click", function (e) {
    const b = e.target.closest(".ae-mi");
    if (!b) return;
    e.preventDefault();
    e.stopPropagation();
    AUDIT_STATE[kind] = String(b.dataset.v || "");
    aeCloseMenu();
    loadAuditEvents();
  });
}

function renderAuditTable(rows) {
  const t = $("#audit-table");
  if (!t) return;
  // 2026-11-28：能筛的列都挂三角（时间/详情是自由文本，先不加）
  const roleTxt = AUDIT_STATE.role ? (AE_ROLE_CN[AUDIT_STATE.role] || AUDIT_STATE.role) : "";
  const resTxt = AUDIT_STATE.result === "ok" ? "成功" : (AUDIT_STATE.result === "fail" ? "失败" : "");
  const tgtTxt = AUDIT_STATE.target_type ? (AE_TARGET_CN[AUDIT_STATE.target_type] || AUDIT_STATE.target_type) : "";
  const userTxt = AUDIT_STATE.user_id
    ? ((AUDIT_FACETS.users || []).filter(function (u) { return u.v === AUDIT_STATE.user_id; })[0] || {}).name
      || AUDIT_STATE.user_id
    : "";
  const daysTxt = AUDIT_STATE.days === "1" ? "今天"
    : (AUDIT_STATE.days === "7" ? "近 7 天" : (AUDIT_STATE.days === "30" ? "近 30 天" : ""));
  const head = "<thead><tr>"
             + "<th>" + aeFilterBtn("days", "时间", AUDIT_STATE.days, daysTxt) + "</th>"
             + "<th>" + aeFilterBtn("user_id", "操作人", AUDIT_STATE.user_id, userTxt) + "</th>"
             + "<th>" + aeFilterBtn("role", "身份", AUDIT_STATE.role, roleTxt) + "</th>"
             + "<th>" + aeFilterBtn("action", "操作", AUDIT_STATE.action, AUDIT_STATE.action) + "</th>"
             + "<th>" + aeFilterBtn("target_type", "对象", AUDIT_STATE.target_type, tgtTxt) + "</th>"
             + "<th>详情</th>"
             + "<th>" + aeFilterBtn("result", "结果", AUDIT_STATE.result, resTxt) + "</th>"
             + "</tr></thead>";
  if (!rows.length) {
    t.innerHTML = head + '<tbody><tr><td colspan="7" class="muted">'
      + (AUDIT_STATE.role || AUDIT_STATE.result ? "当前筛选条件下没有记录" : "暂无操作记录")
      + '</td></tr></tbody>';
    aeBindFilters(t);
    return;
  }
  const body = rows.map(function (r) {
    const who = esc(r.user_name || "—")
      + (r.ip ? '<span class="ae-ip">' + esc(r.ip) + "</span>" : "");
    // 2026-11-12：target_name 为空时不要把 id 显示两遍（主行一次、副行又一次）
    const obj = r.target_id
      ? esc(r.target_name || r.target_id)
        + '<div class="muted" style="font-size:11px">'
        + esc(AE_TARGET_CN[r.target_type] || r.target_type || "")
        + (r.target_name ? " · " + esc(r.target_id) : "")
        + "</div>"
      : '<span class="muted">—</span>';
    // 2026-11-28 用户口径：结果列只要「成功 / 失败」两个字，失败原因不再堆在单元格里
    // （原来在窄列里折成三行、把整行撑高）。原因放 title，鼠标停上去看。
    const failWhy = r.result === "FAILED" ? auditFailReason(r.detail) : "";
    const res = r.result === "FAILED"
      ? '<span class="ae-fail"' + (failWhy ? ' title="' + esc(failWhy) + '"' : "") + ">失败</span>"
      : '<span class="ae-ok">成功</span>';
    // 详情只保留业务摘要，失败原因已经在「结果」列单独显示，不重复占地方
    const detailOnly = auditDetailCn(
      String(r.detail || "").replace(/\s*\|\s*失败：[\s\S]*$/, ""));
    return "<tr><td class=\"ae-time\">" + esc(r.ts) + "</td>"
      + "<td>" + who + "</td>"
      + "<td>" + esc(AE_ROLE_CN[r.role] || r.role || "") + "</td>"
      + '<td title="' + esc(r.action || "") + '">' + esc(r.action || "") + "</td>"
      + "<td>" + obj + "</td>"
      + '<td class="ae-detail" title="' + esc(detailOnly) + '">'
      + '<div class="ae-dt">' + esc(detailOnly.slice(0, 220)) + "</div></td>"
      + "<td>" + res + "</td></tr>";
  }).join("");
  t.innerHTML = head + "<tbody>" + body + "</tbody>";
  aeBindFilters(t);
}

/* 表头下拉每次渲染都会重建，所以绑在这里；改完就重查，不用再点「查询」 */
function aeBindFilters(t) {
  t.querySelectorAll(".ae-fbtn").forEach(function (b) {
    b.addEventListener("click", function (e) {
      e.preventDefault();
      e.stopPropagation();
      aeOpenMenu(b);
    });
  });
}

document.addEventListener("click", function (e) {
  if (!e.target.closest || !e.target.closest("#ae-menu, .ae-fbtn")) aeCloseMenu();
});
document.addEventListener("keydown", function (e) {
  if (e.key === "Escape") aeCloseMenu();
});

(function auditBind() {
  const sel = $("#audit-company");
  if (sel) sel.addEventListener("change", function () {
    AUDIT_STATE.company = sel.value;
    loadAuditEvents();
  });
  const btn = $("#audit-search");
  if (btn) btn.addEventListener("click", loadAuditEvents);
  const kt = $("#kb-try-btn");
  if (kt) kt.addEventListener("click", kbTrySearch);
  const kc = $("#kb-check-btn");
  if (kc) kc.addEventListener("click", kbSelfCheck);
  const kq = $("#kb-try-q");
  if (kq) kq.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); kbTrySearch(); }
  });
  const ex = $("#audit-export");
  if (ex) ex.addEventListener("click", aeExportCsv);
  const rf = $("#audit-refresh");
  if (rf) rf.addEventListener("click", function () {
    const q = $("#audit-q");
    if (q) q.value = "";
    loadAuditEvents();
  });
  const qi = $("#audit-q");
  if (qi) qi.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); loadAuditEvents(); }
  });
  const mi = $("#audit-mine");
  if (mi) mi.addEventListener("change", function () { loadAuditEvents(); });
})();

/* ---------------- 列设置面板（2026-11-19） ---------------- */
function colPrefRender() {
  const box = document.getElementById("colPrefList");
  if (!box) return;
  const pool = colPrefPool();
  const show = colPrefLabels(pool);
  box.innerHTML = lgSrcColsOf(pool).filter(function (c) {
    return LG_HIDDEN_SRC.indexOf(c.label) < 0;   // 「序号」不进列设置（2026-11-30）
  }).map(function (c) {
    const on = show.indexOf(c.label) >= 0;
    return '<label class="cp-item"><input type="checkbox" data-col-label="' + esc(c.label) + '"'
      + (on ? " checked" : "") + '><span>' + esc(c.label) + "</span></label>";
  }).join("") || '<div class="muted">这张表还没有源表列，先导入数据。</div>';
}
function colPrefOpen(pool) {
  const el = document.getElementById("colPref");
  if (!el) return;
  COL_PANEL_POOL = String(pool || "ledger");
  colPrefRender();
  el.hidden = false;
}
function colPrefClose() {
  const el = document.getElementById("colPref");
  if (el) el.hidden = true;
}
async function colPrefApply() {
  await loadLedger();
  try { await loadMainPool(); } catch (e) {}
}

document.addEventListener("click", function (e) {
  const btn = e.target.closest && e.target.closest("[data-col-pref]");
  if (btn) { e.preventDefault(); colPrefOpen(btn.dataset.colPref); return; }
  if (e.target.closest && e.target.closest("#colPrefX")) { colPrefClose(); return; }
  if (e.target.closest && e.target.closest("#colPrefAll")) {
    colPrefSet(lgSrcColsOf(colPrefPool()).map(function (c) { return c.label; }));
    colPrefRender(); colPrefApply(); return;
  }
  if (e.target.closest && e.target.closest("#colPrefDefault")) {
    colPrefSet(colPrefDefaultLabels(colPrefPool()));
    colPrefRender(); colPrefApply(); return;
  }
  // 2026-12-01 用户口径：「清除全部」= 一个都不勾 → 表格真空 + 提示去勾选
  if (e.target.closest && e.target.closest("#colPrefNone")) {
    colPrefSet([]);
    colPrefRender(); colPrefApply(); return;
  }
  const cb = e.target.closest && e.target.closest("[data-col-label]");
  if (cb) {
    const cur = colPrefLabels().slice();
    const label = cb.dataset.colLabel;
    const i = cur.indexOf(label);
    if (cb.checked && i < 0) cur.push(label);
    if (!cb.checked && i >= 0) cur.splice(i, 1);
    colPrefSet(cur);
    colPrefApply();
    return;
  }
  const panel = document.getElementById("colPref");
  if (panel && !panel.hidden && !e.target.closest("#colPref")) colPrefClose();
});

/* ---------------- 导入 / 登记 弹窗（2026-11-19） ----------------
 * 两张卡原来常驻在台账页底部，占了半屏；现在按需打开。
 * 做法是**把 card 节点整体搬进弹窗**（不是复制一份），这样原来的 id 与事件绑定全部保留，
 * 关掉时搬回原位 —— 不需要重新绑定、也不会出现两份表单打架。 */
const _CARD_HOME = new Map();
function lgModalOpen(cardId, title) {
  const card = document.querySelector(cardId);
  const body = document.getElementById("lg-modal-body");
  const modal = document.getElementById("lg-modal");
  const mask = document.getElementById("lg-modal-mask");
  if (!card || !body || !modal) return;
  if (!_CARD_HOME.has(cardId)) {
    _CARD_HOME.set(cardId, { parent: card.parentElement, next: card.nextSibling });
  }
  body.innerHTML = "";
  card.style.display = "block";     // 必须用 inline 值：卡片默认被 CSS 藏起来，置空等于又藏回去
  body.appendChild(card);
  const t = document.getElementById("lg-modal-title");
  if (t) t.textContent = title;
  modal.hidden = false; mask.hidden = false;
  document.body.classList.add("lg-modal-on");
}
function lgModalClose() {
  const body = document.getElementById("lg-modal-body");
  const modal = document.getElementById("lg-modal");
  const mask = document.getElementById("lg-modal-mask");
  if (body) {
    Array.prototype.slice.call(body.children).forEach(function (card) {
      const home = _CARD_HOME.get("#" + card.id);
      if (home && home.parent) {
        home.parent.insertBefore(card, home.next || null);
        card.style.display = "none";
      } else {
        card.remove();
      }
    });
  }
  if (modal) modal.hidden = true;
  if (mask) mask.hidden = true;
  document.body.classList.remove("lg-modal-on");
}
document.addEventListener("click", function (e) {
  const t = e.target;
  if (!t || t.isConnected === false) return;
  // 2026-11-30：三个弹窗的池＝台账页「当前池」，打开前对齐一次（用户不用再选池）
  if (t.closest("#lg-open-imp")) { lgSyncModalPool("#imp-pool"); lgModalOpen("#imp-card", "导入数据"); return; }
  if (t.closest("#lg-open-ct")) { lgSyncModalPool("#ct-pool"); lgModalOpen("#ct-card", "新增合同登记"); return; }
  // 删除合同（2026-12-09）：入口在台账工具栏，权限与「新增」同档
  if (t.closest("#lg-open-del")) {
    if (window.CAN_WRITE === false) { toast("当前身份没有删除权限", "err"); return; }
    delOpen();
    return;
  }
  // 2026-11-23：台账修改从"页面上常驻的卡片"改成按钮+弹窗，与「新增登记」「导入数据」一致。
  if (t.closest("#lg-open-ed")) {
    lgSyncModalPool("#ed-pool"); lgModalOpen("#ed-card", "台账修改");
    edPrefillFromActiveRow();          // 2026-12-04：带出台账里选中的那一行
    return;
  }
  if (t.closest("#lg-modal-x") || t.closest("#lg-modal-mask")) { lgModalClose(); return; }
});
document.addEventListener("keydown", function (e) {
  const modal = document.getElementById("lg-modal");
  if (e.key === "Escape" && modal && !modal.hidden) lgModalClose();
});

/* ---------------- 窄屏导航（2026-11-20） ----------------
 * ≤900px 时侧栏是抽屉：☰ 唤出、点遮罩或点导航项收起。
 * 桌面不动（按钮与遮罩都被 CSS 藏起来，body 上有 class 也没有副作用）。 */
(function () {
  const btn = document.getElementById("nav-toggle");
  const scrim = document.getElementById("nav-scrim");
  if (!btn || !scrim) return;
  const close = function () {
    document.body.classList.remove("nav-open");
    scrim.setAttribute("hidden", "");
  };
  const open = function () {
    document.body.classList.add("nav-open");
    scrim.removeAttribute("hidden");
  };
  btn.addEventListener("click", function () {
    if (document.body.classList.contains("nav-open")) close(); else open();
  });
  scrim.addEventListener("click", close);
  document.addEventListener("click", function (e) {
    if (!e.target.closest) return;
    if (e.target.closest(".nav-item") && window.innerWidth <= 900) close();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") close();
  });
})();

/* caps 兜底：/api/me 超时或失败时，3 秒后无条件解锁菜单（宁可多显示，也不能永久空白）。 */
setTimeout(function () { document.body.classList.add("caps-ready"); }, 3000);
