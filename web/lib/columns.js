/* 合同催收系统 · 列字典（2026-12-14 从 app.js 抽出）
 * 源表列名 → 类型/取值/渲染的唯一登记处；三张表的筛选面板都靠 colKindOf()。
 * 依赖 base.js（esc / cqStr）、format.js（statuteText）；srcCellHtml 是运行时调用，加载顺序无关。*/
"use strict";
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
