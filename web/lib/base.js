/* 合同催收系统 · 基础工具层（2026-12-14 从 app.js 抽出）
 * 只放"到处都要用、且不依赖任何业务"的东西：选择器、金额格式、HTML 转义。
 * 加载顺序：base.js → overdue.js → format.js → app.js（后者依赖前三者）。*/
"use strict";
const $ = (s) => document.querySelector(s);          // 单元素选择器
const $$ = (s) => document.querySelectorAll(s);      // 多元素选择器
// 金额格式化：千分位 + 两位小数 + ¥ 前缀（与台账 Decimal 口径一致展示）
const fmtY = (v) => "¥" + Number(v || 0).toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
// HTML 转义：所有服务端文本插入 DOM 前必须经过，防注入
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// 未付金额：>0 时标红强调（数值为服务端 Decimal 计算所得，仅格式化后拼 HTML，无注入面）
const fmtUnpaid = (v) => Number(v || 0) > 0 ? `<span class="amt-unpaid">${fmtY(v)}</span>` : fmtY(v);
// 取值归一（空 → 空串）：列字典与筛选引擎都依赖它，放最底层避免循环
const cqStr = (v) => String(v == null ? "" : v).trim();
