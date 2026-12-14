/* 合同催收系统 · 显示格式层（2026-12-14 从 app.js 抽出）
 * 编号显示（CY-0001 → 001）、项目名兜底、进度标签、时效文案。
 * 只做"值 → 文本/HTML"，不碰 DOM、不发请求。依赖 base.js。*/
"use strict";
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
