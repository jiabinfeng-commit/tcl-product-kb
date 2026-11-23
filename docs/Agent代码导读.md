# P10 · Agent 代码导读（架构说明 + 阅读路线）

> 本文解决两个问题：
> ① 这套 Agent 到底长什么样（节点、工具、状态、流程、约束）；
> ② 想快速结合本文去看代码，**先看哪几段、哪些可以直接跳**。
>
> 设计动机与踩坑记录见 `31-P10-Agent改造设计.md`；实跑数据见 `33-P10-夜间执行报告.md`。
> 本文只做「导航」，不重复那两份文档的决策过程。

---

## 一、一分钟版本

| 维度 | 数字 |
|---|---|
| 编排框架 | LangGraph `StateGraph` + `ToolNode` + `interrupt()` |
| 工具 | **15 个**（4 个复用 `shop/toolkit`，11 个 Agent 专属） |
| 图节点 | **14 个**业务节点（加 START/END 共 16），**29 条边** |
| 业务域 | **4 个**：`guide` / `service` / `order` / `chat` |
| 状态字段 | **19 个** |
| SSE 事件 | **10 种** |
| 每轮模型调用 | 通常 1–2 次：router 在沿用上一轮域时跳过；plan 事实足够时直接作答，不再调 compose。红线与多意图澄清 0 次 |
| 预算 | 6 步工具 / 20 秒软超时 / 递归上限 20 / 上下文 12 条 |
| 持久化 | `PostgresSaver`（`checkpoint_*` 4 张表） |
| 评测 | 20 条剧本 / 25 轮；离线成功率 100%、无依据陈述率 0% |

一句话：**模型只负责「决策」和「表达」，事实与写权限全部由代码兜底**——
不是让模型更聪明，而是让模型没有说话的机会。

---

## 二、代码地图

| 文件 | 行数 | 一句话职责 | 重要度 |
|---|---|---|---|
| `src/tclkb/agent/state.py` | 108 | 图状态 + 每轮初始化 | ★★★ |
| `src/tclkb/agent/graph.py` | 526 | 全部节点、边、条件路由 | ★★★★★ |
| `src/tclkb/agent/tools.py` | 1060 | 15 个工具、信封、分域、参数归一 | ★★★★★ |
| `src/tclkb/agent/actions.py` | 408 | 订单/设备只读 + 两阶段写操作 | ★★★ |
| `src/tclkb/agent/verify.py` | 164 | 证据闭包校验 | ★★★★★ |
| `src/tclkb/agent/prompts.py` | 105 | router / plan / compose 三段提示词 | ★★★ |
| `src/tclkb/agent/runtime.py` | 788 | 会话、图外守卫、SSE、投影 | ★★★★ |
| `src/tclkb/agent/events.py` | 51 | SSE 事件协议 | ★★ |
| `src/tclkb/agent/models.py` | 47 | 模型工厂 | ★ |
| `src/tclkb/serve/agent_api.py` | 111 | 3 个 HTTP 接口 | ★★ |
| `frontend/src/agentChat.js` | 225 | SSE 消费与气泡状态机 | ★★★ |
| `frontend/src/components/AgentPanel.vue` | 478 | 时间线、依据卡片、确认按钮 | ★★ |

总代码量约 3,100 行（后端 Agent）+ 940 行（前端入口）。

---

## 三、图结构：14 个节点、29 条边

完整拓扑（含 `__start__` / `__end__` 两个虚拟节点，共 16 个）：

![Agent 总控与四域流程图](assets/agent-flows.svg)

- 源图：`docs/assets/agent-flows.svg`，位图：`docs/assets/agent-flows.png`（由 `scripts/render_agent_flows.py` 生成）
- 节点与边已用 `build_graph().get_graph()` 的导出结果逐条核对（16 个节点 / 29 条边），不是手抄
- 边按语义分色：域判定（蓝）、工具循环（绿）、写操作/收尾（橙）、重写/降级（红虚线）、主链（灰）

### 3.1 节点清单

| 节点 | 类型 | 调模型 | 职责 | 代码位置 |
|---|---|---|---|---|
| `router` | 模型 | ✅ | 判域 guide/service/order/chat | `graph.py:165` |
| `plan_guide` | 模型 | ✅ | 导购域决策 | `graph.py:192` |
| `plan_service` | 模型 | ✅ | 售后域决策 | 同上 |
| `plan_order` | 模型 | ✅ | 订单域决策 | 同上 |
| `plan_chat` | 模型 | ✅ | 闲聊域决策（不绑工具） | 同上 |
| `tools_guide` | ToolNode | ❌ | 执行导购域 7 个工具 | `graph.py:241` |
| `tools_service` | ToolNode | ❌ | 执行售后域 7 个工具 | 同上 |
| `tools_order` | ToolNode | ❌ | 执行订单域 5 个工具 | 同上 |
| `confirm` | 代码+interrupt | ❌ | 写操作确认闸门，图在此暂停 | `graph.py:334` |
| `commit` | 代码 | ❌ | 用户确认后真正写库 | `graph.py:351` |
| `compose` | 模型 | ✅ | 只做表达，把事实改写成正文 | `graph.py:381` |
| `verify` | 代码 | ❌ | 证据闭包校验，模型不能跳过 | `graph.py:408` |
| `fallback` | 代码 | ❌ | 降级到确定性管线 | `graph.py:425` |
| `direct` | 代码 | ❌ | 固定模板收尾（追问/转人工） | `graph.py:316` |

> 转人工没有独立节点：红线在图外 `runtime._guard()` 拦下（连 router 都不跑），
> 用户主动要求人工走 `escalate_to_human` 工具 → `direct` 收尾。

装配代码集中在 `graph.py:476-526`，**一张图 60 行就能读完**。

### 3.2 一轮请求的完整时序

```
用户消息
  │
  ├─ runtime._guard()  图外红线（拆机/电路/制冷剂/燃气）命中 → 固定话术，0 次模型
  │
  ▼
START → router ──(域判定)──→ plan_<域>
                                 │
              ┌──────────────────┴──────────────────┐
              │ 无 tool_calls                        │ 有 tool_calls
              ▼                                      ▼
           compose                             tools_<域>
              │                                      │
              │                    ┌─────────────────┼──────────────┐
              │                    │ pending_action   │ ask_user /   │ 普通结果
              │                    ▼                  │ escalate     ▼
              │                 confirm               ▼           回到 plan（≤6 步）
              │                    │              direct→END
              │                    ▼
              │                 commit → compose
              ▼
           verify ──通过──→ END
              │
              ├─ 第一次失败 → 带失败原因回 compose 重写（仅 1 次）
              └─ 第二次失败 → fallback（确定性模板）→ END
```

plan 在事实足够时直接产出面向用户的回答进 `verify`；图上的 `compose` 是回答过短或
校验失败时的重写路径，正常轮次不会调用。

上面只覆盖图内部。接入层、入口守卫、确认闸门、证据校验、输出投影这些图外环节，
看 §四的防御措施清单；按域展开的节点与工具图见 `docs/00-架构总览.md` §2.2。

### 3.3 四条关键设计（面试重点）

1. **`verify` 是节点不是工具**：工具是「模型可以选择调用的」，节点是「图结构保证一定执行的」。
   做成节点，模型就没有权限跳过校验——「模型只表达、系统定真假」靠的是结构，不是提示词自觉。
2. **`confirm` 是节点、`commit` 不是工具**：写操作必须 `interrupt()` 暂停等用户确认；
   `commit` 根本没注册进工具清单，模型看不到、调不到。
3. **同图多域，不拆子图**：15 个工具超过设计阈值（12）但没用子图。子图有独立 state schema，
   `observations` 要显式映射进出，`interrupt` 恢复语义和父图交错，调试成本高。
   代价是节点数从 6 变成 6 + 2×域数。
4. **`chat` 域不注册 tools 节点**：部分模型供应商对空工具清单会报错，所以 `plan_chat` 直接进 `verify`（太短才补 `compose`）。

---

## 四、State：19 个字段

定义在 `state.py:24`，初始化在 `state.py:84`。

| 分组 | 字段 | 用途 |
|---|---|---|
| 对话 | `messages` | `add_messages` 按 id 去重合并 |
| 证据 | `observations` | 本轮工具返回信封，**只追加不修改**，本期证据域 |
| 指代 | `last_candidates` / `last_devices` | 跨轮保留最近一次商品候选 / 同型号设备候选 |
| 写操作 | `pending_action` / `confirmation` / `committed` / `confirm_request` | 草稿+令牌 / 确认结果 / 已提交令牌（幂等） / 给前端的卡片 |
| 控制 | `step_count` / `domain` / `summary` / `verify_note` / `verify_retry` / `degraded` | 预算 / 域 / 摘要 / 失败原因 / 重写次数 / 是否降级 |
| 身份 | `user_id` / `turn_id` / `cart_token` | **只有服务端能写** |
| 输出 | `answer` / `direct_answer` | 最终正文 / 是否模板答复 |

三条不变量：
1. `observations` 只追加不修改，并集 = 本轮证据域；
2. 任何写操作必须先有 `pending_action` 并经 `confirm`；
3. `user_id` 不出现在任何工具参数 schema 里，防模型越权。

---

## 五、工具层：15 个工具

### 5.1 清单与分域

| # | 工具 | 域 | 读/写 | 说明 | 代码位置 |
|---|---|---|---|---|---|
| 1 | `search_products` | guide | 读 | 品类+预算+尺寸/容量/制冷量+能效 | `tools.py:382` |
| 2 | `get_product` | guide | 读 | 详情（价格/库存/参数/页码），支持按型号 | `tools.py:427` |
| 3 | `compare_products` | guide | 读 | 2–4 款逐项对比 | `tools.py:450` |
| 4 | `search_docs` | guide+service | 读 | 说明书 RAG | `tools.py:473` |
| 5 | `select_candidate` | guide | 读 | 「第二个」→ product_id | `tools.py:513` |
| 6 | `ask_user` | 全域 | 交互 | 信息不足时追问并结束本轮 | `tools.py:485` |
| 7 | `get_orders` | order | 读 | 最近订单 | `tools.py:553` |
| 8 | `get_order` | order | 读 | 单笔详情 | `tools.py:572` |
| 9 | `get_delivery_estimate` | order | 读 | 配送时效（mock） | `tools.py:589` |
| 10 | `get_devices` | service | 读 | 名下设备 | `tools.py:607` |
| 11 | `check_warranty` | service | 读 | 保修剩余天数；同型号多台只返回候选 | `tools.py:624` |
| 12 | `select_device` | service | 读 | 「第一台」→ device_id，再查保修 | `tools.py:694` |
| 13 | `prepare_add_to_cart` | guide | 写·第一段 | 只校验、只出草稿 | `tools.py:721` |
| 14 | `prepare_ticket` | service | 写·第一段 | 只校验、只出草稿 | `tools.py:736` |
| 15 | `escalate_to_human` | service+order | 动作 | 固定话术转人工 | `tools.py:750` |

**域可见性**（`tools.py:779` 的 `DOMAIN_TOOL_NAMES`）：
guide 7 个 / service 7 个 / order 5 个 / chat 0 个。

分组目的：缩短模型看到的工具清单，降低「该查订单还是查说明书」的选择难度；
同时让提示词里的「当前域」与工具集保持一致。

### 5.2 统一返回信封（`tools.py:65`）

```json
{"ok": true, "data": {...}, "evidence": [...], "error": null,
 "meta": {"tool": "search_products", "ms": 42, "is_mock": true}}
```

- 错误**不抛异常**，返回 `ok=false` + 错误码：`not_found` / `invalid_args` /
  `not_allowed` / `unavailable`；
- 抛异常会让 LangGraph 直接中断整轮，模型也就失去「看到参数错 → 改参数重试」的机会。

### 5.3 参数设计三条硬规则

1. **枚举优先 + 别名归一**：模型实测会把品类填成中文「电视」，wrapper 先按
   `CATEGORY_ALIASES` 归一，再交给 toolkit 严格校验（`tools.py:33`、`tools.py:43`）。
2. **模型不传身份与时间**：`user_id` / `cart_token` 由 `InjectedState` 注入。
3. **对外用型号、对内才用 id**：`select_candidate` 是唯一的「序号 → product_id」换算点。

### 5.4 两个真实踩过的坑（写在这，省得再踩）

- **零参数工具不能传 `args_schema`**：给 `get_devices` 传零字段 BaseModel，
  LangChain 的注入会整个跳过，state 拿到 `None` → `AttributeError`。
  现在不传 schema，由函数签名推导（`tools.py:562`）。
- **`ToolNode.invoke()` 注入的就是你传进去的那个 dict**：只传 `{"messages": ...}` 时，
  所有按身份过滤的工具都「查无此人」。必须传 `dict(state)`（`graph.py:254`）。

---

## 六、证据闭包：verify 到底查什么

代码在 `verify.py:100`，规则复用 `shop/narrative.py`。

| 规则 | 说明 |
|---|---|
| 型号 | 正文里的型号必须出现在工具输出里 |
| 数字 | 必须可溯源；**0–10 的叙述性小数字放行** |
| 页码 | 必须真实存在于证据 |
| 承诺词 | 「保证/绝对/百分百/终身包修」直接拒 |
| 售后危险词 | service 域出现拆机/电路/制冷剂/燃气 → 拒，必须转人工 |
| 泄漏检测 | 整段 JSON、代码围栏、`tool_call` 痕迹 → 拒 |
| 长度 | 最短 8 字；上限由 `narrative.MAX_REPLY_CHARS` 管 |

失败处理：
- **第一次失败**：把具体片段反馈给 compose 重写一次
  （例如「数字「15」在本轮工具输出里没有出现过」）；
- **第二次失败**：降级 `fallback`，`degraded=true` 随事件下发。

例外：`ask_user` / `escalate_to_human` / 红线话术都是固定模板，走 `direct` 直接 END，不进校验。

---

## 七、写操作：两阶段 + interrupt + 幂等

```
prepare_add_to_cart / prepare_ticket   → 只校验，返回 pending_action（含一次性 token）
        ↓
confirm 节点 interrupt()               → 本轮结束，状态留在 checkpointer
        ↓ 用户下一句「确认」/「取消」
commit 节点                            → 真正写库；token 记账，重复确认只执行一次
```

- **令牌只在服务端 state 里**，前端拿不到，无法伪造 commit（`actions.py:34`）；
- 工单幂等：token 写进 `svc_order.address` 的 JSONB，重复确认返回同一张单
  （`actions.py:279`）；
- 确认词判定是**整句归一化后**判断，不是子串匹配：`MAX_CONFIRM_LEN = 6`，
  先判取消再判确认（`runtime.py:191`）。这是为了防「你好」被当成「好」、
  「算了，先说说保修」被当成确认；
- 长句里夹新问题 → **静默取消旧动作 + 按新问题跑一轮**，
  两件事都做，否则用户会觉得问题被吃了（`runtime.py:445`）；
- 刷新页面恢复卡片：`GET /sessions/{id}` 返回 `pending`，直接从 checkpointer 读，
  不额外存一份投影（`runtime.py:347`）。

---

## 八、持久化：图状态是唯一真相

```
checkpointer（thread_id） ──单向派生──▶ conv_session / conv_message
        ↑ 只读写这里                          ↑ UI 只读这里
```

- `thread_id = session_id`，一一对应；
- 投影以 `payload->>'turn_id'` 做幂等键，重放不会产生重复回复（`runtime.py:691`）；
- `pending_action`、`summary` 复用 `conv_session.state` 这个已有 JSONB，不新增列；
- checkpointer 用 `PostgresSaver`，启动时 `setup()` 建 `checkpoint_*` 四张表，
  并自动补表/列注释（失败只告警，不影响续跑，`runtime.py:125`）；
- Postgres 不可用时**退回内存 checkpointer**：演示环境里「会话不能续跑」
  比「服务起不来」好（`runtime.py:269`）。

---

## 九、SSE 协议与前端

10 种事件（`events.py:17-27`）：

| 事件 | 用途 |
|---|---|
| `ping` | 首字节保活，防代理重试 |
| `turn.start` / `turn.end` | 建气泡 / 停止计时 |
| `phase` | thinking / tool / composing 状态条 |
| `tool.call` / `tool.result` | 前端时间线的「查询过程」 |
| `answer.delta` | 假流式，每 18 字一段（`events.py:44`） |
| `answer.final` | 正文 + 证据卡片 + 是否降级 + 确认卡片 + 购物车令牌 |
| `confirm.request` | 渲染「确认 / 取消」 |
| `error` | 可重试错误 |

**为什么是假流式**：verify 要求「校验失败的那一版不发给用户」，
所以必须先完整生成 → 过校验 → 再切片推送。真 token 流和这条约束互斥。

前端用 `fetch + ReadableStream` 而不是 `EventSource`（后者只能 GET，发消息要 POST）。
`commit` 产生的结果没有配对的 `tool.call`，前端按 tool 名补一行
（`agentChat.js:179`），否则用户点完确认看不到反馈。

---

## 十、评测体系

| 层 | 脚本 | 用例数 | 是否进全量回归 |
|---|---|---|---|
| 工具/校验单测 + 图回归 | `agent_check_graph.py` | 15 | ✅ |
| 断点恢复 / 确认闸门 | `agent_check_resume.py` | 14 | ✅ |
| 指标（20 条剧本） | `agent_metrics.py` | 20 剧本 / 25 轮 | ✅ |
| trajectory 录制回放 | `agent_replay.py selfcheck` | 全量 | ✅ |
| MCP 一致性 | `agent_mcp_demo.py` | 进程内 vs stdio | 独立脚本 |
| 真实模型连通性 | `agent_check_model.py` | 3 项 | ❌（需网络） |

**离线指标**（假模型，确定性）：成功率 100%、工具选择准确率 100%、
无依据陈述率 0%、平均步数 0.96、降级率 4%、P95 ≈ 1.2 s（不含模型）。

**真实模型实跑**（20 剧本/25 轮）：成功率 100%、域判定 100%、闸门判定 100%、
无依据陈述率 0%、工具覆盖 89.5–94.7%、平均步数 1.16–1.2、降级率 0%、P95 11.6–15.0 s（两次实测）。

**模型选型**：`deepseek-flash` vs `deepseek-v4-pro` 精度打平（9/10、4/5），
pro 延迟高 57%，结论是暂不换；换模型的硬门槛写死为「工具选错率 > 10%」。

---

## 十一、已知问题

1. **延迟瓶颈在模型不在图**：每轮 2 次模型调用，P95 两次实测 11.6–15.0 s，未达 8 s 目标。
   现在 `agent.model_decision` / `agent.model_compose` 已真正接到模型工厂，
   可以只给表达层换快模型；是否达标需要 `agent_metrics.py --live --max-p95-ms 8000` 实测。
2. **checkpoint 保留期由会话清理驱动**：会话按保留期删除后，超过保留期的
   检查点在每日 03:00 一并清除（`shop/cleanup.py:cleanup_checkpoints`）。
   会话还在时不会删，避免破坏断点恢复。
3. **MCP 客户端只能隔离环境运行**：项目锁 `mcp==2.3.0`，
   适配器要求 `<2.0.0`，同一环境装不下；客户端跑 `.venv-mcp-demo`。
   服务端已支持 `--http`（streamable-http）+ Bearer 鉴权 + 每 IP 限流，
   远程客户端不必再依赖 stdio。

---

# 第二部分：结合本文看代码的路线

## 十二、三种读法，按时间选

### 12.1 15 分钟速览（面试前/交接用）

只看四处，就能讲清 80%：

1. `graph.py:142-160` —— `build_graph()` 的签名和注释：**参数就是全部可调项**；
2. `graph.py:476-526` —— 装配段：节点名、边、条件路由，**60 行看清整张图**；
3. `state.py:24-82` —— 19 个字段，每个字段一行注释；
4. `tools.py:779-800` —— `DOMAIN_TOOL_NAMES` + `group_by_domain`：
   **哪 15 个工具、怎么分到 4 个域**。

其余全部跳过。

### 12.2 1 小时精读（要能改代码）

按这个顺序读，每一步都有明确产出：

| 顺序 | 读什么 | 时长 | 读的时候只回答一个问题 |
|---|---|---|---|
| 1 | `state.py` 全文 | 5 min | 一轮对话有哪些状态？ |
| 2 | `tools.py:65-237`（信封 + `_call` + `_evidence_for`） | 10 min | 工具怎么统一成信封、证据从哪抽？ |
| 3 | `tools.py:779-973`（分组 + `build_tools`） | 10 min | 15 个工具怎么注册、分到哪个域？ |
| 4 | `graph.py:165-240`（router + plan） | 10 min | 模型在哪决策、预算/死循环在哪拦？ |
| 5 | `graph.py:241-380`（tools + direct + confirm + commit） | 10 min | 工具结果怎么进 `observations`、写操作怎么暂停？ |
| 6 | `graph.py:381-473`（compose + verify + fallback + 路由） | 10 min | 校验失败怎么回到 compose、怎么降级？ |
| 7 | `verify.py` 全文 | 5 min | 正文到底被哪几条规则卡住？ |
| 8 | `runtime.py:377-584`（`iter_turn` + `_run`） | 10 min | HTTP 一轮怎么驱动图、事件怎么切？ |

读完这 8 段，改功能不会迷路。

### 12.3 按问题查（改 bug 时）

| 现象 | 先看 |
|---|---|
| 回答里出现编造的数字/型号 | `verify.py:34` + `narrative.py` 的相关正则 |
| 模型选错工具 / 不调工具 | `prompts.py:28` + 对应 `tools.py` 的 `description` |
| 工具查不到身份（订单/设备为空） | `graph.py:254`（是否传了 `dict(state)`）+ `tools.py:562` |
| 前端时间线少一行 | `runtime.py:618` 的 `_translate` + `agentChat.js:171` |
| 「确认」没写库 / 重复写库 | `runtime.py:191` 的整句判定 + `graph.py:351` 的 `committed` |
| 刷新后按钮没了 | `runtime.py:347` 的 `pending_action` + `agentChat.js` 的 `restore` |
| 会话续不上 | `runtime.py:269` 的 checkpointer 构建 + `checkpoint_*` 表 |
| 单轮太慢 | `settings.yaml` 的 `agent.*` + `runtime.py:534` 的软超时 |

---

## 十三、哪些**必须看**，哪些**可以直接跳**

### 13.1 必看（理解链路绕不开）

| 位置 | 为什么必看 |
|---|---|
| `graph.py` 的 `build_graph` 装配段 | 全部节点与边都在这里，图 = 这个函数 |
| `graph.py` 的 `make_plan_node` / `make_tools_node` | 预算、死循环、`observations`、`pending_action` 都在这里落地 |
| `graph.py` 的 `verify_node` + `route_after_verify` | 重写一次 / 降级的分支逻辑 |
| `state.py` 全文 | 100 行，字段语义全在这 |
| `tools.py` 的 `envelope` / `_call` / `_evidence_for` | 工具契约的三根柱子 |
| `tools.py` 的 `DOMAIN_TOOL_NAMES` / `build_tools` | 工具注册表 |
| `verify.py` 的 `verify_answer` | 可靠性核心 |
| `runtime.py` 的 `iter_turn` / `_run` / `_guard` | 一轮请求的真正入口 |
| `actions.py` 的 `prepare_*` / `commit` | 写操作两阶段与幂等 |

### 13.2 可以跳（需要时再看）

| 位置 | 跳过的理由 | 什么时候再回来看 |
|---|---|---|
| `tools.py:238-345` 各种 `*Args` 入参模型 | 只是参数校验，扫一眼字段名即可 | 要加新工具/改参数时 |
| `tools.py:352-470` 各工具实现体 | 都是「归一参数 → `_call`」的重复结构 | 要改某个工具行为时 |
| `tools.py:855-959` `TOOL_LABELS` / `summarize_*` | 纯展示文案，不影响逻辑 | 前端时间线文案要改时 |
| `runtime.py:38-190` 配置与注释表 | 读配置项名字即可 | 换模型/改预算/加注释时 |
| `runtime.py:586-673` 观测计数与事件翻译细节 | 调试 SSE 时才需要 | 前端事件异常时 |
| `runtime.py:691-788` 投影与线程桥接 | 只是落库和跨线程 | 会话恢复/投影失败时 |
| `prompts.py` 全文 | 只是文本，10 秒扫完 | 调提示词效果时 |
| `events.py` | 51 行，常量表 | 改协议时 |
| `models.py` | 只是一个 `ChatOpenAI` 构造 | 换模型/换供应商时 |
| `frontend/src/components/AgentPanel.vue` | 纯渲染 | 改交互/样式时 |

### 13.3 完全不用看（和 Agent 主链路无关）

| 位置 | 说明 |
|---|---|
| `src/tclkb/ingest/`、`src/tclkb/retrieve/`、`src/tclkb/extract/`、`src/tclkb/normalize/` | 知识库入库与检索，Agent 只是调用 `search_docs` |
| `src/tclkb/storage/`（除 `pg.py` 的连接方式） | 建表与 DDL，Agent 不关心表结构 |
| `src/tclkb/shop/store.py` / `order_write.py` / `crm.py` / `aftersales.py` 的实现体 | 工具背后的业务查询；只需要知道返回结构 |
| `src/tclkb/shop/toolkit.py:1-380` | 只读 `run_tool` 的契约：查表 + Pydantic 校验 + 调实现 |
| `scripts/agent_mcp_demo.py`、`run_agent_mcp_demo.sh` | MCP 演示，属于旁支能力 |
| `scripts/agent_check_model.py` | 联网自检，需 API key |
| `frontend/src/pages/` 其他页面 | 与 Agent 无关 |
| `docs/design-md/` | 未跟踪的草稿目录，不参与项目 |

---

## 十四、三条主线走读（照着点进去看）

### 主线 A：一次普通问答（「三千到四千的电视」）

```
AgentPanel 发 POST /api/shop/agent/sessions/{id}/messages
  → agent_api.py:79  send_agent_message
  → runtime.py:377   iter_turn
      ├─ runtime.py:674  _guard          （红线不命中）
      ├─ runtime.py:496  _run
      │    └─ graph.stream(initial_state)
      │         ├─ router        → 域 = guide
      │         ├─ plan_guide    → 模型返回 tool_calls=[search_products]
      │         ├─ tools_guide   → 执行工具，写 observations
      │         ├─ plan_guide    → 模型不再调工具，给出结论要点
      │         ├─ compose       → 改写正文
      │         └─ verify        → 通过
      ├─ runtime.py:618  _translate   → 翻译成 tool.call / tool.result / phase
      └─ runtime.py:691  _project     → 写 conv_message
  → events.py:30 encode → SSE
  → agentChat.js:171 按事件更新气泡
```

### 主线 B：一次写操作（「把 55T8E-PRO 加到购物车」→「确认」）

```
第一轮
  plan_guide → tools_guide → prepare_add_to_cart
      └─ actions.py:190 只校验，返回 pending_action（含 token）
  graph.py:291  tools_node 把 pending_action 抬到 state
  graph.py:454  route_after_tools → confirm
  graph.py:348  interrupt() → 本轮结束，状态留在 checkpointer
  runtime.py:551 从 snapshot 读 interrupt，发 confirm.request

第二轮（用户点确认/输入「确认」）
  runtime.py:423  confirmation_decision → "confirm"
  runtime.py:496  _run(resume="confirm")
  graph.py:351    commit
      └─ actions.py:320 真正写库；token 记账
  → compose → verify → END
```

### 主线 C：一次降级（模型编了价格）

```
compose 生成正文（含证据里没有的价格）
  → verify_node（graph.py:408）不通过，返回 verify_note
  → route_after_verify → compose（带失败原因重写一次）
  → 仍不通过 → degraded=True
  → route_after_verify → fallback（graph.py:425）
      └─ 调 guide.guide() 走确定性模板
  → answer.final 里 degraded=true、compose="fallback"
```

---

## 十五、动手验证（不花 API 费用）

```bash
# 只看图结构：节点、边、工具数（不需要数据库）
PYTHONPATH=src python3 - <<'PY'
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from tclkb.agent.graph import build_graph
from tclkb.agent.tools import build_tools
tools = build_tools()
g = build_graph(decide_model=FakeListChatModel(responses=['{}']*5),
                compose_model=FakeListChatModel(responses=['好的']*5),
                tools=tools)
print(len(tools), len(g.get_graph().nodes), len(g.get_graph().edges))
print(sorted(g.get_graph().nodes))
PY

# 图与校验单测（假模型，15 个用例）
PYTHONPATH=src python3 scripts/agent_check_graph.py

# 断点恢复与确认闸门（14 个用例，需要数据库）
PYTHONPATH=src python3 scripts/agent_check_resume.py

# 20 条剧本的离线指标
PYTHONPATH=src python3 scripts/agent_metrics.py

# trajectory 录制→回放
PYTHONPATH=src python3 scripts/agent_replay.py selfcheck
```

跑 `agent_metrics.py` 会打印每条剧本的 `✔/✘`、工具序列、步数、降级标记，
**对着剧本文件 `agent_scenarios.py` 看，比读代码更快理解整条链路**。

---

## 十六、面试常见追问速查

| 问题 | 一句话答案 | 代码证据 |
|---|---|---|
| 为什么用 LangGraph | interrupt 暂停恢复、checkpointer 快照、节点级流式，自己写成本高 | `graph.py:334`、`runtime.py:269` |
| 怎么防模型胡说 | 四层：提示词、verify 节点、溯源规则、降级兜底 | `verify.py:100` |
| 模型能替用户下单吗 | 不能，commit 没注册成工具，中间必须 interrupt | `actions.py:320`、`tools.py:802` |
| 怎么防越权 | user_id 不进工具参数，InjectedState 注入 | `state.py:71`、`graph.py:254` |
| 6 步预算怎么定 | 实测平均 1 步，6 步留一倍余量 | `settings.yaml:64` |
| 怎么防死循环 | 同工具同参数两次 + recursion_limit + 软超时 | `graph.py:223`、`runtime.py:534` |
| 上下文太长怎么办 | 12 条上限，在 HumanMessage 边界切，确定性摘要 | `graph.py:92` |
| 怎么评测 | 固定剧本 + 六项指标 + 录制回放，同一数据源 | `agent_scenarios.py`、`agent_metrics.py` |
| 延迟多少 | 离线 P95 1.2s；真实模型 P95 11.6–15.0s，瓶颈在模型 | `docs/02` §11.3 |
