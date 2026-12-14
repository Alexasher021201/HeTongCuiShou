/* 合同催收系统 · 筛选引擎（2026-12-14 从 app.js 抽出）
 * 纯函数：给定行与规则 → 是否命中。不碰 DOM、不发请求，三张表共用。
 * 依赖 columns.js（colKindOf / colKindCq）、format.js（progDot）、base.js（esc）。*/
"use strict";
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

