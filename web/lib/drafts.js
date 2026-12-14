/* 合同催收系统 · 文书工作台（2026-12-14 从 app.js 抽出，阶段二第二个视图）
 * 起草（模板填充 + 落盘）、草稿库列表、草稿编辑/复制/删除、我方信息（落款公司）。
 * 依赖 base.js（$ / esc）、format.js（contractLabel）；api/toast 是运行时调用。
 * 本文件含多处顶层事件绑定（dr-company / dr-gen 等），加载时执行 ——
 * index.html 里放在 app.js 之前、body 末尾。*/
"use strict";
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

