/* 合同催收系统 · 逾期状态机（2026-12-14 从 app.js 抽出）
 * 五态判定与渲染的唯一实现：工作台/两池台账/催收队列全部调这里的 ovdCell()。
 * 依赖 base.js 的 esc()。*/
"use strict";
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
