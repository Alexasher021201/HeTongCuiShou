# 合同催收管理系统 · A2A 接入说明（给 HR 助手平台）

> 版本 1.0 ｜ 2026-12-15 ｜ 对接方：HR 助手平台的 agent

本合同系统提供一个 **A2A（Agent-to-Agent）** 接口：HR 的 agent 只要发一句话，  
合同侧的 agent 会自己规划、查台账、统计、导出、改字段，把结果作为任务交回。  
你不需要理解合同系统的数据口径，也不用手动拼工具调用。

---

## 1. 入口与鉴权

| 项                    | 值                                                            |
| -------------------- | ------------------------------------------------------------ |
| Agent Card（免登录）      | `GET https://htcs.szjzsz.com.cn/.well-known/agent-card.json` |
| A2A 接口（JSON-RPC 2.0） | `POST https://htcs.szjzsz.com.cn/api/a2a`                    |
| 鉴权                   | 请求头 `X-HTCS-Agent-Token: htcs_ag_xxx`                        |
| 内容类型                 | `Content-Type: application/json`                             |
| 流式（可选）               | `Accept: text/event-stream`                                  |

**令牌怎么来的**：由合同系统签发，**不需要你传账号密码**。一个令牌对应合同系统里的一个账号，  
权限完全按那个账号算（角色 + 片区）。**等级怎么对应由双方约定、后续可调**，只影响发哪种令牌，  
不需要改接口或改代码。例如：

| 令牌（示例叫法，非固定） | 绑定账号类型                     | 能做什么                                                  |
| ------------ | -------------------------- | ----------------------------------------------------- |
| 可写令牌         | 有写权限的角色（如超管 / 企业管理员 / 经营部） | 查、统计、导出、**改**（政策见 §4）                                 |
| 只读令牌         | 只读角色（如领导 / 片区经理 / 项目负责人）   | 查、统计、导出；**不能改**——要改的任务会以 `completed` 返回一段"只能查、改不了"的说明 |

> 具体"HR 的哪个等级 → 合同系统哪个角色"是配置项：由我们签发对应账号的令牌即可，  
> 随时可以改成别的角色或撤销重发，**对方的接入代码不用动**（只是换 token 字符串）。  
> 权限由**令牌绑定的账号**决定，请求里写什么都没用（不支持自报角色）。  
> 每个令牌请放环境变量，**不要**写进代码库或聊天记录；泄露后立刻找我们撤销。

---

## 2. 调用方式

### 2.1 同步：`message/send`

```bash
curl -X POST https://htcs.szjzsz.com.cn/api/a2a \
  -H 'Content-Type: application/json' \
  -H 'X-HTCS-Agent-Token: htcs_ag_xxx' \
  -d '{
    "jsonrpc": "2.0", "id": 1, "method": "message/send",
    "params": {
      "message": {"role": "user",
                  "messageId": "m-001",
                  "parts": [{"type": "text", "text": "润达池龙岗区有多少份逾期合同？"}]},
      "metadata": {"operator_id": "hr-emp-1024", "caller": "hr-assistant"}
    }
  }'
```

返回（完成）：

```json
{"jsonrpc":"2.0","id":1,"result":{"task":{
  "id":"t-3f9c1a0b2d4e5f60",
  "contextId":"ctx-9a1b2c",
  "status":{"state":"completed"},
  "artifacts":[
    {"artifactId":"t-...-text","parts":[{"type":"text","text":"润达池龙岗区：逾期 6 份（共 115 份合同）…"}]}
  ]
}}}
```

如果任务查出了清单，还会多一个 **data 类型的 artifact**：  
`{"type":"data","data":{"rows":[{...}],"total":115}}`（行结构与台账接口一致）。

**metadata 说明**

- `operator_id`：HR 那边的员工 id，**必填建议**（合同系统会把它写进任务记录和审计，出问题能追到人）；
- `caller`：调用方系统名，可选。

### 2.2 流式：`message/stream`（SSE）

把 `method` 换成 `message/stream`，请求头加 `Accept: text/event-stream`。  
每行 `data: {...}` 是一条 JSON-RPC 响应，`result` 为事件：

```
data: {"jsonrpc":"2.0","id":7,"result":{"type":"status","taskId":"t-...","contextId":"ctx-...","status":{"state":"working","message":{"role":"agent","parts":[{"type":"text","text":"正在处理你的请求…"}]}},"final":false}}

data: {"jsonrpc":"2.0","id":7,"result":{"type":"status","taskId":"t-...","contextId":"ctx-...","status":{"state":"working","message":{"role":"agent","parts":[{"type":"text","text":"调用「zone_stats」…"}]}},"final":false}}

data: {"jsonrpc":"2.0","id":7,"result":{"type":"artifact","taskId":"t-...","contextId":"ctx-...","artifact":{"artifactId":"t-...-text","parts":[{"type":"text","text":"润达池龙岗区：逾期 6 份…"}]},"append":false,"lastChunk":true}}

data: {"jsonrpc":"2.0","id":7,"result":{"type":"status","taskId":"t-...","contextId":"ctx-...","status":{"state":"completed"},"final":true}}
```

- 空闲时每 15 秒会有一行注释 `: ping`（保活，忽略即可）；
- 单次任务 **240 秒**上限，超时以 `state:"failed"` 收尾。

### 2.3 查状态 / 取消

```json
{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"id":"t-3f9c1a0b2d4e5f60"}}
{"jsonrpc":"2.0","id":3,"method":"tasks/cancel","params":{"id":"t-3f9c1a0b2d4e5f60"}}
```

`tasks/get` 返回的任务结构同上（含 `artifacts`）。任务记录保留在合同系统  
`a2a_task` 表（含 operator_id、caller、状态、结果）。

---

## 3. 任务状态

| state            | 含义                                             | 你要怎么做                                                     |
| ---------------- | ---------------------------------------------- | --------------------------------------------------------- |
| `completed`      | 做完了，看 `artifacts`                              | 展示结果                                                      |
| `input-required` | **需要人工确认 / 需要补充信息**                            | 展示 `status.message` 与 `metadata.pending`，人点确认后发"确认"（见 §4） |
| `failed`         | 没做成（原因见 `artifacts[].text` 或 `status.message`） | 把原因给人看，可重试                                                |
| `working`        | 处理中（只在流式里出现）                                   | 继续等                                                       |
| `canceled`       | 被取消                                            | —                                                         |

---

## 4. 改合同的规则（重要）

**能自动做的**：只改「非金额、不动口径」的字段——  
`progress`（项目进度）、`proj_type`（项目类型）、`cp_type`（业主类型）、`name`（项目名称）、  
`counterparty`（甲方）、`amount_type`（金额性质）。这类任务直接执行并**回读核对**，返回 `completed`。

**必须人工确认的**：

- 改金额类字段（实际合同额、已回款、未收、开票未收、签订/验收日期等）→ 返回 `input-required`；
- 删除合同、改节点、删凭证 → **永远** `input-required`，不会自动执行。

**确认流程**（`input-required` 后）：

```json
// 1) 你收到的
{"task":{"id":"t-abc","contextId":"ctx-9a1b2c",
  "status":{"state":"input-required",
            "message":{"role":"agent","parts":[{"type":"text","text":"改合同 CY-JL-2019-001：amount → 2000。需要人工确认。"}]}},
  "metadata":{"need":"human_confirm",
              "pending":{"tool":"contract_edit","args":{...},"summary":"改合同 CY-JL-2019-001：amount → 2000。需要人工确认。"}}}}

// 2) 人在 HR 界面点了确认后，你发（带 taskId 或同一个 contextId）
{"jsonrpc":"2.0","id":9,"method":"message/send",
 "params":{"message":{"role":"user","messageId":"m-002","taskId":"t-abc",
                      "parts":[{"type":"text","text":"确认"}]},
           "metadata":{"operator_id":"hr-emp-1024"}}}
// 3) 返回 completed，表示已执行并回读核对
```

> 票据 5 分钟内有效；**请把 `metadata.pending` 原样展示给人看**，不要自己替他点确认。  
> 说"确认"/"同意"/"yes"/"ok" 才算确认；说别的话会被当成新任务。

---

## 5. 限流与错误

| 项  | 规则                                                                                |
| -- | --------------------------------------------------------------------------------- |
| 短时 | 按**账号**令牌桶：瞬时突发 20，每秒补 0.5（约 30 次/分钟）                                             |
| 每日 | 3000 次 / 自然日                                                                      |
| 超限 | HTTP 429，响应带 `Retry-After`（秒）和 `{"ok":false,"error":"请求太频繁，已限流","retry_after":N}` |

常见错误：

| HTTP                 | 情况                                                                             |
| -------------------- | ------------------------------------------------------------------------------ |
| 401                  | 没带令牌 / 令牌无效 / 已撤销                                                              |
| 403                  | 调用了当前身份无权访问的接口（A2A 写操作**不会**返回 403：只读令牌要改合同时是任务正文说明"只能查、改不了"，状态仍是 `completed`） |
| 429                  | 触发限流，按 `Retry-After` 重试                                                        |
| 200 + JSON-RPC error | `-32004` 任务不存在；`-32601` 方法不支持；`-32602` message 缺文本；`-32001` 无令牌                |

**JSON-RPC 错误示例**：`{"jsonrpc":"2.0","id":1,"error":{"code":-32004,"message":"任务不存在：t-xxx"}}`

---

## 6. 写请求怎么问才准

- 合同编号尽量用**完整编号**（如 `CY-JL-2019-001`）。短写 `001` 会同时命中十几份，任务会返回  
  `input-required` 让你说清哪一份——这是正常行为；
- 两个池（润达池 / 晨越池）编号会重号，**指定编号时请带上池名**（"润达池的 CY-JL-2019-001"），  
  否则也会反问；
- 一次任务只说一件事，别把"改 A 再改 B"塞进一句话（拆成两个请求更稳）。

---

## 7. 对接自查清单

1. `GET /.well-known/agent-card.json` 能拿到 `name: htcs-contracts` 和 2 个 skill；
2. 用可写令牌发一条 `message/send` 查询 → `completed`；
3. 用流式 `message/stream` 再问一次 → 能看到 `working → artifact → completed`；
4. 用只读令牌查一次 → `completed`；尝试让只读令牌改字段 → 状态 `completed` 但正文明确"只能查、改不了"（只读身份没有写工具）；
5. 发一条改 `progress` 的任务 → 自动完成；
6. 发一条改金额的任务 → `input-required`，把 `pending.summary` 展示给人，人确认后回"确认" → `completed`；
7. 用 `tasks/get` 查回刚才那条任务，确认 `operator_id` 是你传的 HR 员工 id。

---

## 8. 联系与变更

- Agent Card 的 `version` 字段变化表示能力有变；**新增字段向后兼容**，删除会提前通知；
- 需要新令牌、换等级、撤销，或发现结果异常（给个 `taskId`）→ 联系合同系统管理员。
- 合同系统的智能体同时支持 MCP（`/api/agent/mcp`），但推荐 A2A（整件事委托、不用懂口径）。
