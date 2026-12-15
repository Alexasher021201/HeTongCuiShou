-- 合同催收管理系统 —— MySQL 8 建表脚本
-- 2026-10-29 初版 / 2026-11-27 去掉「库」概念
--
-- 设计要点：
--   1. **没有「库」这一层**。一个池（pool）就是一个数据容器，作用域 = (company_id, pool_key)。
--      2026-11-27 之前有 lib 表 + lib_id 列（CSV 时代的「工作表」），一池一库后它只剩一次
--      JOIN 的开销，已彻底删除（见 sql/03_pool_key.py 加列、sql/04_drop_legacy.py 删旧列）。
--   2. 合同 30 个固定字段独立成列（可索引、可比较大小）
--   3. 源表的 30 个动态列（x1..x30）进 extra JSON，显示名仍走 header_map
--   4. 金额一律 DECIMAL(18,2)，日期 DATE（精度不足的存原文本，见 due_date_raw）
--
-- ⚠️ 存量库升级不要跑本文件（都是 IF NOT EXISTS，跑不出错但也不会补列），
--    按顺序跑 sql/03_pool_key.py → sql/04_drop_legacy.py。本文件是**全新部署**用的最终形态。

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

-- ---------------------------------------------------------------- 企业（多公司隔离，2026-11-10）
CREATE TABLE IF NOT EXISTS company (
  id          VARCHAR(32)  NOT NULL PRIMARY KEY,
  name        VARCHAR(128) NOT NULL,
  status      VARCHAR(16)  NOT NULL DEFAULT 'active',
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_company_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 合同
-- 2026-11-27：原 `lib_id INT NOT NULL` + `fk_contract_lib`（CASCADE）已删除。
-- 池归属直接用 pool_key，配合 ORDER BY 靠 idx_pool_cid 走覆盖索引。
CREATE TABLE IF NOT EXISTS contract (
  id                  BIGINT AUTO_INCREMENT PRIMARY KEY,
  pool_key            VARCHAR(32)  NOT NULL COMMENT '池 key（企业内唯一）',
  contract_id         VARCHAR(64)  NOT NULL COMMENT '内部唯一键（重复编号会自动加后缀，仅内部用）',
  -- 2026-11-12：表里原本的编号，**界面一律显示这个**。源表两条同号时，
  -- contract_id 会加后缀保证唯一，但用户看到的仍是原编号（"表什么样导入什么样"）。
  contract_no         VARCHAR(64)  DEFAULT NULL COMMENT '原始编号（显示用，允许重复）',
  name                VARCHAR(255) DEFAULT NULL,
  counterparty        VARCHAR(255) DEFAULT NULL,
  cp_type             VARCHAR(64)  DEFAULT NULL,
  amount              DECIMAL(18,2) DEFAULT NULL,
  -- 2026-11-21：原文列。一格里可能填「待定」「按实际结算」这类文字，数值列只放能解析的
  -- 值、原文另存一列保真；计算一律只读数值列。（此前只写进 migrate 脚本、漏了本文件 →
  -- 全新部署建出的表缺这些列，读合同直接 1054，2026-11-23 验收发现）
  amount_raw          VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '合同金额原文：可填「待定」等文字；数值列只存解析结果',
  amount_orig         DECIMAL(18,2) DEFAULT NULL COMMENT '原合同额（源表「合同额（元）」）；仅展示与排序，不参与未收/回款率计算',
  amount_orig_raw     VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '原合同额原文',
  sign_date           DATE         DEFAULT NULL,
  delivery_date       DATE         DEFAULT NULL,
  delivery_date_raw   VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '交付日期原文（「待定」等）',
  acceptance_date     DATE         DEFAULT NULL,
  pay_term_days       INT          DEFAULT NULL,
  pay_term_days_raw   VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '约定付款期限原文',
  interest_clause     TEXT,
  dispute_clause      TEXT,
  arbitrator          VARCHAR(128) DEFAULT NULL,
  status              VARCHAR(32)  DEFAULT NULL,
  -- 2026-11-13：原 VARCHAR(32)。这列语义是「固定/暂定」，但金额解析失败时会把
  -- **金额原文**写进这里（11-12「原文不能丢」）。源表有「中标下浮率：25 %」「(1)单项工程的，
  -- 下浮率为30%(2)小散工程的，下浮率为15%」这类值，最长 33 字 → 溢出 → 整批导入 500。
  amount_type         VARCHAR(255) DEFAULT NULL,
  progress            VARCHAR(32)  DEFAULT NULL,
  source              VARCHAR(64)  DEFAULT NULL,
  seq                 VARCHAR(32)  DEFAULT NULL,
  proj_type           VARCHAR(64)  DEFAULT NULL,
  amount_all          DECIMAL(18,2) DEFAULT NULL,
  amount_all_raw      VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '合同总额原文',
  amount_cy           DECIMAL(18,2) DEFAULT NULL,
  amount_cy_raw       VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '本年合同额原文',
  paid_amount         DECIMAL(18,2) DEFAULT NULL,
  paid_amount_raw     VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '已回款金额原文',
  invoice_unpaid      DECIMAL(18,2) DEFAULT NULL,
  unpaid_by_contract  DECIMAL(18,2) DEFAULT NULL,
  unpaid_by_invest    DECIMAL(18,2) DEFAULT NULL,
  collect_rate        DECIMAL(9,4)  DEFAULT NULL,
  collect_rate_actual DECIMAL(9,4)  DEFAULT NULL,
  invoice_count       INT          DEFAULT NULL COMMENT '源表「总开票次数」原值；界面显示=本值+手工新增节点数（现算，不落库）',
  last_invoice_date   DATE         DEFAULT NULL COMMENT '最后一次开票时间（源表原样；无字段时为 extra 动态列）',
  last_invoice_date_raw VARCHAR(32) NOT NULL DEFAULT '' COMMENT '最后一次开票时间原文',
  zone                VARCHAR(32)  DEFAULT NULL,
  province            VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '省',
  city                VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '市',
  district            VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '区',
  -- 2026-11-16：owner 列删除。负责人（owner）功能 11-10 已整体下掉，
  -- 只剩这一列没人读，留着会让后来人以为还有"归属人"这回事。
  sign_date_raw       VARCHAR(16)  DEFAULT NULL COMMENT '原始「2021-09」这种残缺日期',
  acceptance_date_raw VARCHAR(16)  DEFAULT NULL,
  extra               JSON         DEFAULT NULL COMMENT '源表动态列 x1..xN',
  company_id          VARCHAR(32)  DEFAULT NULL COMMENT '企业归属（多企业隔离）',
  created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  -- 2026-11-12 用户死律「表什么样导入就什么样」：编号允许重复（源表就有重复），
  -- 唯一性由自增主键 id 保证。这里只留普通索引供查询。
  KEY idx_pool_cid (company_id, pool_key, contract_id),
  KEY idx_pool_scope (company_id, pool_key),
  KEY idx_zone (zone),
  KEY idx_progress (progress),
  KEY idx_acceptance (acceptance_date),
  KEY idx_unpaid (unpaid_by_invest),
  KEY idx_contract_company (company_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 收款节点
CREATE TABLE IF NOT EXISTS node (
  id              BIGINT AUTO_INCREMENT PRIMARY KEY,
  contract_ref    BIGINT NOT NULL COMMENT 'contract.id',
  node_id         VARCHAR(64) NOT NULL,
  desc_text       VARCHAR(255) DEFAULT NULL,
  amount          DECIMAL(18,2) DEFAULT NULL,
  due_date        DATE         DEFAULT NULL,
  due_date_raw    VARCHAR(16)  DEFAULT NULL,
  invoice_no      VARCHAR(128) DEFAULT NULL,
  request_date    DATE         DEFAULT NULL,
  status          VARCHAR(32)  DEFAULT NULL,
  paid_amount     DECIMAL(18,2) DEFAULT NULL,
  paid_attachment VARCHAR(1024) DEFAULT NULL COMMENT '多个文件名用 ; 分隔',
  source          VARCHAR(16)  DEFAULT NULL COMMENT 'import=导入生成, manual=界面新增',
  is_retention    TINYINT NOT NULL DEFAULT 0,
  extra           JSON         DEFAULT NULL,
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_contract_node (contract_ref, node_id),
  KEY idx_due (due_date),
  KEY idx_status (status),
  KEY idx_paid (paid_amount),
  CONSTRAINT fk_node_contract FOREIGN KEY (contract_ref) REFERENCES contract(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 动作记录
CREATE TABLE IF NOT EXISTS action (
  id               BIGINT AUTO_INCREMENT PRIMARY KEY,
  action_id        VARCHAR(64) NOT NULL,
  contract_ref     BIGINT DEFAULT NULL,
  contract_id      VARCHAR(64) DEFAULT NULL COMMENT '冗余保留，便于按业务键查',
  node_id          VARCHAR(64) DEFAULT NULL,
  action_type      VARCHAR(48) DEFAULT NULL,
  plan_date        DATE        DEFAULT NULL,
  done_date        DATE        DEFAULT NULL,
  executor         VARCHAR(32) DEFAULT NULL,
  statute_interrupt TINYINT    NOT NULL DEFAULT 0,
  confirmed_by     VARCHAR(64) DEFAULT NULL,
  note             TEXT,
  attachment       VARCHAR(1024) DEFAULT NULL,
  extra            JSON        DEFAULT NULL,
  created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_action (action_id),
  KEY idx_contract (contract_id),
  KEY idx_type_date (action_type, done_date),
  CONSTRAINT fk_action_contract FOREIGN KEY (contract_ref) REFERENCES contract(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 账号
CREATE TABLE IF NOT EXISTS app_user (
  user_id    VARCHAR(32) PRIMARY KEY,
  name       VARCHAR(64)  NOT NULL,
  account    VARCHAR(64)  NOT NULL,
  phone      VARCHAR(32)  DEFAULT NULL,
  email      VARCHAR(128) DEFAULT NULL,
  pass_hash  VARCHAR(128) NOT NULL,
  salt       VARCHAR(64)  DEFAULT NULL,
  role       VARCHAR(16)  NOT NULL COMMENT 'super/ent_admin/hq/leader/zone/clerk',
  zones      VARCHAR(255) DEFAULT NULL,
  owner_key  VARCHAR(64)  DEFAULT NULL,
  status     VARCHAR(16)  NOT NULL DEFAULT 'active',
  company_id VARCHAR(32)  DEFAULT NULL COMMENT '企业归属（超管为空＝跨企业）',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_account (account),
  KEY idx_user_company (company_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 表头映射（表头字典）
-- 2026-11-14：这份字典是「源表哪一列 = 系统哪个字段、排第几」的唯一依据。
-- 以前只存在 `_header_map.json` 里，文件丢了几片界面就静默变空 → 搬进库。
-- 一行 = 源表一列：idx 列序 / raw 原名 / std 标准列（动态列为 NULL）/
-- field 动态列 key（x1..xN；标准列 NULL）。x 的编号 = std 为空的次序。
CREATE TABLE IF NOT EXISTS header_map (
  id     BIGINT NOT NULL AUTO_INCREMENT,
  company_id VARCHAR(32) NOT NULL COMMENT '企业归属（2026-11-27 起进唯一键）',
  pool_key   VARCHAR(32) NOT NULL COMMENT '池 key',
  idx    INT NOT NULL DEFAULT 0 COMMENT '源表列序（0 起）',
  raw    VARCHAR(255) NOT NULL COMMENT '源表原始表头',
  std    VARCHAR(64) NULL COMMENT '标准列名；动态列为 NULL',
  field  VARCHAR(64) NULL COMMENT '动态列 key x1..xN；标准列为 NULL',
  PRIMARY KEY (id),
  UNIQUE KEY uk_hm_pool_raw (company_id, pool_key, raw),
  KEY idx_hm_raw (raw)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 动态列注册表（2026-11-14 入库）
-- 以前是 `_ext_cols.json`。只增不减：已写入的值不能被历史导入冲掉。
CREATE TABLE IF NOT EXISTS ext_col (
  id        BIGINT NOT NULL AUTO_INCREMENT,
  company_id VARCHAR(32) NOT NULL COMMENT '企业归属（2026-11-27 起进唯一键）',
  pool_key   VARCHAR(32) NOT NULL COMMENT '池 key',
  tbl       VARCHAR(16) NOT NULL COMMENT 'contracts | receivables',
  col_key   VARCHAR(32) NOT NULL COMMENT 'x1..xN（台账列名）',
  label     VARCHAR(255) NULL COMMENT '源表头原文',
  col_index INT NULL COMMENT '源表列序',
  PRIMARY KEY (id),
  UNIQUE KEY uk_ext_pool_tbl_key (company_id, pool_key, tbl, col_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 节点审核申请
-- 列名与 core/node_requests.py 的 COLS 一一对应（字段不改，改代码只改实现）
CREATE TABLE IF NOT EXISTS node_payment (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  contract_ref BIGINT       NOT NULL COMMENT 'contract.id',
  node_id      VARCHAR(64)  NOT NULL COMMENT 'node.node_id（一个节点可多条）',
  amount       DECIMAL(18,2) NOT NULL COMMENT '本次到账金额，允许负数（红冲/退款）',
  paid_date    DATE         DEFAULT NULL COMMENT '到账日期',
  note         VARCHAR(255) DEFAULT NULL,
  created_by   VARCHAR(64)  DEFAULT NULL COMMENT '操作人姓名快照',
  created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_np_node (contract_ref, node_id),
  KEY idx_np_date (paid_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
  COMMENT='节点收款明细（2026-11-12）：node.paid_amount 是这些记录的合计';

CREATE TABLE IF NOT EXISTS node_request (
  request_id     VARCHAR(64) PRIMARY KEY,
  pool           VARCHAR(16)  DEFAULT NULL,
  lib            VARCHAR(64)  DEFAULT NULL COMMENT '【已废弃 2026-11-27】库名历史快照，新记录恒空，仅为兼容旧数据保留',
  contract_id    VARCHAR(64)  DEFAULT NULL,
  contract_name  VARCHAR(255) DEFAULT NULL,
  nodes_json     LONGTEXT     DEFAULT NULL COMMENT '本次改动的节点快照（JSON 字符串）',
  company_id     VARCHAR(32)  DEFAULT NULL COMMENT '归属企业（2026-11-10：通知/审核按它隔离）',
  status         VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
  requester_id   VARCHAR(64)  DEFAULT NULL,
  requester_name VARCHAR(64)  DEFAULT NULL,
  created_at     VARCHAR(32)  DEFAULT NULL,
  reviewer_id    VARCHAR(64)  DEFAULT NULL,
  reviewer_name  VARCHAR(64)  DEFAULT NULL,
  reviewed_at    VARCHAR(32)  DEFAULT NULL,
  note           TEXT,
  KEY idx_status (status),
  KEY idx_contract (contract_id),
  KEY idx_req_company (company_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 站内通知
-- 列名与 core/notices.py 的 NOTICE_COLS 一一对应
CREATE TABLE IF NOT EXISTS notice (
  notice_id  VARCHAR(64) PRIMARY KEY,
  to_user    VARCHAR(64)  NOT NULL,
  kind       VARCHAR(16)  DEFAULT NULL,
  title      VARCHAR(255) DEFAULT NULL,
  body       TEXT,
  link       VARCHAR(512) DEFAULT NULL,
  created_at VARCHAR(32)  DEFAULT NULL,
  read_at    VARCHAR(32)  DEFAULT NULL,
  KEY idx_to_user (to_user, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 池（2026-11-10）
-- 每个企业自己的一套池：默认两条（ledger=池1 / main=池2），可改名、可新增。
-- key 是**数据分区键**，写死在数据里，永不随名字变；名字只影响显示。
CREATE TABLE IF NOT EXISTS pool (
  pool_key   VARCHAR(32)  NOT NULL,
  company_id VARCHAR(32)  NOT NULL,
  name       VARCHAR(64)  NOT NULL,
  sort_no    INT          NOT NULL DEFAULT 0,
  status     VARCHAR(16)  NOT NULL DEFAULT 'active',
  created_at VARCHAR(32)  DEFAULT NULL,
  PRIMARY KEY (company_id, pool_key),
  UNIQUE KEY uk_pool_name (company_id, name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 企业删除申请（2026-11-10）
-- 列名与 core/company_requests.py 的 COLS 一一对应
-- 超管二次输入企业名发起 → 铃铛里点确认才真删；requester/reviewer 就是留痕。
CREATE TABLE IF NOT EXISTS company_request (
  request_id     VARCHAR(64)  PRIMARY KEY,
  company_id     VARCHAR(32)  NOT NULL,
  company_name   VARCHAR(255) DEFAULT NULL,
  confirm_text   VARCHAR(255) DEFAULT NULL COMMENT '发起时手动输入的企业名（二次输入留痕）',
  snapshot       VARCHAR(255) DEFAULT NULL COMMENT '发起时的数据量快照，如 0 合同 / 0 账号 / 0 库',
  status         VARCHAR(16)  NOT NULL DEFAULT 'PENDING',
  requester_id   VARCHAR(64)  DEFAULT NULL,
  requester_name VARCHAR(64)  DEFAULT NULL,
  created_at     VARCHAR(32)  DEFAULT NULL,
  reviewer_id    VARCHAR(64)  DEFAULT NULL,
  reviewer_name  VARCHAR(64)  DEFAULT NULL,
  reviewed_at    VARCHAR(32)  DEFAULT NULL,
  note           TEXT,
  KEY idx_co_status (status, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 迁移台账（记录每次导入，便于回滚与对账）
CREATE TABLE IF NOT EXISTS migration_log (
  id         BIGINT AUTO_INCREMENT PRIMARY KEY,
  source     VARCHAR(255) NOT NULL,
  rows_in    INT NOT NULL DEFAULT 0,
  rows_out   INT NOT NULL DEFAULT 0,
  checksum   VARCHAR(64) DEFAULT NULL,
  note       TEXT,
  ran_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

SET FOREIGN_KEY_CHECKS = 1;


-- ---------------------------------------------------------------- 操作日志（2026-11-10）
-- 只在分发器统一记录（POST 且改数据的动作），不依赖各接口自己埋点。
-- 按企业分组：企管看本企业、超管看全部；detail 已脱敏+截断。
CREATE TABLE IF NOT EXISTS audit_event (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  ts           VARCHAR(32)  NOT NULL COMMENT '本地时间 YYYY-MM-DD HH:MM:SS',
  company_id   VARCHAR(32)  DEFAULT NULL COMMENT '归属企业（按目标企业记）',
  company_name VARCHAR(64)  DEFAULT NULL COMMENT '企业名快照（企业被删后日志仍可读）',
  -- 2026-11-12：操作人所属企业快照。企管只看「本公司的人」的日志时按它过滤 ——
  -- 超管对本企业的操作 company_id 记本企业，但人不是本企业的，企管不该看到。
  user_company_id VARCHAR(32) DEFAULT NULL COMMENT '操作人所属企业快照',
  user_id      VARCHAR(64)  DEFAULT NULL,
  user_name    VARCHAR(64)  DEFAULT NULL,
  role         VARCHAR(32)  DEFAULT NULL,
  action       VARCHAR(64)  NOT NULL COMMENT '动作名（新增合同/修改字段…）',
  target_type  VARCHAR(32)  DEFAULT NULL COMMENT 'contract/node/user/company…',
  target_id    VARCHAR(128) DEFAULT NULL,
  target_name  VARCHAR(200) DEFAULT NULL,
  detail       TEXT         COMMENT '请求体摘要（已脱敏、截断 800 字）',
  result       VARCHAR(16)  DEFAULT 'OK' COMMENT 'OK / FAILED',
  ip           VARCHAR(64)  DEFAULT NULL,
  PRIMARY KEY (id),
  KEY idx_ae_company_ts (company_id, ts),
  KEY idx_ae_user (user_id),
  KEY idx_ae_action (action)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ---------------------------------------------------------------- 智能体令牌（2026-12-07）
-- 为什么单独一张表：Cookie 会话活在进程内存里、12 小时过期、重启即失，那是给人用浏览器的。
-- 智能体是「长期在线的第二张脸」—— 用户把它配进 WorkBuddy / 外部系统，下次开口可能是一周后。
-- 所以令牌必须落库、可撤销、能审计。
-- 库里只存 sha256(明文)，明文只在生成时返回一次。解析出来的会话结构与 Cookie 会话**完全相同**，
-- 下游 _visible_cids / _scope_of / 所有 api.* 一行都不用改（见 core/agent_tokens.py）。
CREATE TABLE IF NOT EXISTS agent_token (
  id           VARCHAR(32)  PRIMARY KEY,
  user_id      VARCHAR(32)  NOT NULL COMMENT '归属账号（= agent 执行写操作时的身份）',
  label        VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '用途备注（设备/系统名）',
  token_hash   CHAR(64)     NOT NULL COMMENT 'sha256(明文)；明文不可恢复',
  scopes       VARCHAR(128) DEFAULT NULL COMMENT '预留：限制该令牌可用的工具域，空=不限',
  created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_used_at DATETIME     DEFAULT NULL COMMENT '最后一次使用（节流写，5 分钟一次）',
  revoked_at   DATETIME     DEFAULT NULL COMMENT '撤销时间；非空即失效',
  UNIQUE KEY uk_agent_token_hash (token_hash),
  KEY idx_agent_token_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 2026-12-15 A2A 任务表：HR 助手平台的 agent 通过 A2A 委托任务时的留痕与状态。
-- 为什么落库：A2A 的 tasks/get 要能查历史；input-required（等人确认）后要能按 task 续跑；
-- 别人问"这条谁调的、改了没"必须查得到（服务账号 + operator_id）。
CREATE TABLE IF NOT EXISTS a2a_task (
  id            VARCHAR(40)  NOT NULL COMMENT '任务 id（t-xxxxx）',
  context_id    VARCHAR(60)  DEFAULT NULL COMMENT '会话上下文（多轮用）',
  caller        VARCHAR(80)  DEFAULT NULL COMMENT '调用方标识（令牌 label / 系统名）',
  operator_id   VARCHAR(80)  DEFAULT NULL COMMENT '调用方操作人（HR 员工 id），审计用',
  state         VARCHAR(20)  NOT NULL COMMENT 'completed / input-required / failed / canceled',
  message       TEXT         COMMENT '用户原话',
  result_text   MEDIUMTEXT   COMMENT '最终回答文本',
  result_json  MEDIUMTEXT    COMMENT '附加结果（rows / detail / file）',
  confirm_token VARCHAR(80)  DEFAULT NULL COMMENT 'input-required 时待确认的票据',
  pending_json MEDIUMTEXT    COMMENT '待确认的改动内容（给 HR 界面展示）',
  created_at    DATETIME     DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME     DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_a2a_ctx (context_id),
  KEY idx_a2a_state (state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
