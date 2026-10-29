# 电商 P3-B · 工具层、LLM 抽取与 MCP 适配

> 完成日期：2026-10-29 ｜ 对应计划：`docs/16` Phase 3 的 P3-B
> 前置：P3-A（`docs/19`）｜ 下一步：P3-C 多轮澄清

## 一、这一版要证明什么

P3-A 证明了「推荐有依据」，但只有一条从自然语言直通结果的路径。P3-B 把中间层拆出来：

1. **同一份筛选逻辑**既能被 HTTP 导购调用，也能被结构化工具调用 —— 页面和 Agent 不会各写一套；
2. **LLM 只负责听懂**，把一句话解析成 JSON 草稿；事实、排序、拒答仍由数据库和确定性代码决定；
3. 模型失败、超时、返回坏 JSON 时**自动回退规则抽取**，用户无感；
4. 工具能原样暴露成 **MCP Server**，Claude Desktop / Claude Code 可直接查询这座知识库；
5. 每个工具调用都留下 **trace**（入参、结果摘要、耗时），前端可展开核对。

仍然沿用三条铁律：**查不到 ≠ 不支持；必须带出处；检索不到就拒答**。

## 二、为什么不用 LangChain / LangGraph

这一版刻意不引入编排框架：

- 只有 4 个只读工具，手写一张注册表（`TOOLS`）就能完成路由、schema 导出和参数校验；
- 抽取失败必须能逐字段解释，Pydantic 的报错比框架的异常栈更直接；
- 不用框架就没有隐藏的 prompt、隐藏的重试和隐藏的状态；
- MCP 是**适配器**：它把同一批工具暴露给外部客户端，不承担线上主路径，也不引入第二套实现。

框架要解决的问题（多 Agent、长状态机、复杂分支）目前还不存在；等 P3-C 多轮会话真正需要
状态机时再评估，而不是先背一个依赖。

## 三、架构

```
                      ┌──────────────────────────────┐
自然语言 ──┐           │  guide.parse_constraints      │  规则抽取（P3-A）
           ├─ 抽取 ───→│  或 extractor.extract_or_...  │  LLM + 校验 + 回退（P3-B2）
           │           └──────────────┬───────────────┘
           │                          ↓ 同一份 Constraints
           │           ┌──────────────────────────────┐
结构化入参 ─┴──────────→│  toolkit.run_tool            │  Pydantic 校验 + 注册表（P3-B1）
                       │   search / get / compare / docs│
                       └──────┬───────────────┬───────┘
                              ↓               ↓
                    guide.select_candidates  knowledge.search_docs
                    （SQL + 参数回查 + 排序） （HybridIndex）
                              ↓
                    HTTP /api/shop/*     MCP stdio server（P3-B3）
```

| 模块 | 位置 | 职责 |
|---|---|---|
| 工具注册表 | `src/tclkb/shop/toolkit.py` | 4 个工具、Pydantic 入参、schema 导出、统一调用 |
| LLM 抽取 | `src/tclkb/shop/extractor.py` | prompt、严格校验、回放、失败回退 |
| MCP 适配 | `src/tclkb/shop/mcp_server.py` | 把工具包成 `MCPServer`，stdio 传输 |
| stdio 入口 | `scripts/shop_mcp_server.py` | 供客户端配置的子进程入口 |
| HTTP | `src/tclkb/serve/shop_api.py` | 新增 `POST /api/shop/compare`、`extractor` 参数 |
| 页面 | `frontend/src/pages/GuidePage.vue` | 规则/模型切换、来源徽章、工具 trace 面板 |
| 回归 | `scripts/shop_check_phase3.py` | 19 个测试方法（含工具层与 LLM 回放） |
| MCP 回归 | `scripts/shop_check_mcp.py` | 真实 stdio 客户端 18 项检查 |
| 录制 | `scripts/shop_llm_record.py` + `scripts/fixtures/` | 19 题真实响应，离线回放 |

## 四、工具层（P3-B1）

### 4.1 四个工具

| 工具 | 入参（Pydantic） | 返回要点 |
|---|---|---|
| `search_products` | 品类（枚举）、预算区间、有货、槽位（≤3）、能效、limit 1–6 | 候选、命中数、品类总量、拒答标志、放宽建议 |
| `get_product` | `product_id > 0` | 演示价/库存/促销 + 全部参数（页码、文档名、链接） |
| `compare_products` | 2–4 个 `product_id` | 价格/库存行 + 参数并集行、差异键、缺失标注 |
| `search_docs` | 查询 1–500 字、品类、top_k 1–8 | 原文片段、文档名、页码、可打开链接 |

所有入参 `extra` 默认忽略、关键枚举与区间用 `Literal` / `Field` 收紧；
`run_tool` 未知工具直接 `KeyError`，非法入参抛 `ValidationError`，不会静默返回空结果。

### 4.2 与自然语言导购共用筛选

`guide.select_candidates(constraints, limit)` 是从 P3-A 主流程抽出来的：

- 自然语言路径：`parse_constraints → select_candidates → reply`
- 工具路径：`结构化入参 → _constraints → select_candidates`

回归 `test_14` 对 3 个问题断言两条路径的候选型号列表逐项相同，
防止「页面一套、Agent 一套」的漂移。

### 4.3 对比：把「没收录」摆到台面上

`compare_products` 的列是各商品参数键的**并集**，按品类常用参数优先排序：

- 价格、库存固定在最前两行；
- 每个单元格 `{value, source, missing}`，参数值带页码与链接；
- 某型号没有这项参数时写「暂未收录」，**不拿空白或相近值补齐**；
- `diff_keys` 列出存在差异（或部分缺失）的行；
- 跨品类直接返回 `{found: false, reason: "cross_category"}`，不同品类的参数没有可比性；
- 任一商品不存在或下架返回 `reason: "not_found"` 并列出缺失 id。

### 4.4 trace：每次工具调用都可核对

`guide()` 的返回新增 `trace`：

```json
{
  "step": 1,
  "tool": "search_products",
  "args": {"category_id": "refrigerator", "slots": [{"kind": "volume_l", "value": 300}]},
  "result": {"candidates": 3, "total_in_category": 19},
  "elapsed_ms": 12.4
}
```

资料分支会记录 `search_docs`（结果摘要为命中段数）。`elapsed_ms` 只用于展示，
回归比较结果时排除该字段，保证同一输入仍然确定。

前端把 trace 收进 `<details>` 面板，默认折叠，避免喧宾夺主；
展开后能看到工具名、中文职责、入参（品类翻成中文）和结果摘要。

## 五、LLM 约束抽取（P3-B2）

### 5.1 分工：模型只说「听懂了什么」

```
一句话 ──→ glm-5（temperature=0, json_mode）
            ↓ JSON 草稿
      ExtractionDraft（Pydantic, extra=forbid）
            ↓ 本地校验：品类白名单、预算顺序、槽位范围、重复槽位、能效枚举
      Constraints（与规则抽取完全相同的结构）
            ↓
      SQL 过滤 / 参数回查 / 排序 / 拒答  ← 一步都没交给模型
```

模型输出**不含文案、不含价格、不含型号**。即使模型幻觉出「BCD-999」，
下游也只按品类和参数查库，查不到就是没有。

本地校验（`ExtractionDraft._shape` + `_check_categories`）：

| 检查 | 例子 |
|---|---|
| 品类必须是库里的 5 个 id | `sofa` → 拒绝 → 回退规则 |
| `category` 与 `ambiguous_categories` 不能同时非空 | 避免既确定又歧义 |
| 预算 `min ≤ max` | 反过来 → 拒绝 |
| 槽位不重复、取值在合理范围 | 屏幕 20–120 英寸、容积 50–900 L、制冷量 1,000–25,000 W |
| 能效只能是「一级/二级/三级」 | 「A++」→ 拒绝 |
| 禁止额外字段 | `extra="forbid"`，模型自作主张加字段也进不来 |

### 5.2 回退：模型不可用不影响导购

`extract_or_fallback` 捕获**所有**异常（无 key、超时、坏 JSON、校验失败、越界品类），
回到 `parse_constraints`，并在返回的 `extractor` 元信息里写明原因：

```json
{"source": "rule", "mode": "rule", "fallback": true,
 "reason": "ExtractionError: 字段校验失败：..."}
```

页面据此显示徽章：

- 模型成功 → 「模型理解」；
- 模型失败 → 「模型失败 · 已回退规则」（悬停显示原因）；
- 规则模式 → 不显示模型徽章。

按钮旁的提示固定写明「**模型只解析需求，参数与价格仍来自数据库**」，
避免演示时被误解成「模型在编推荐」。

### 5.3 不烧配额的回归

真实模型每次跑 19 题约 30–36 秒，且有费用。做法：

1. `scripts/shop_llm_record.py` 把 19 题真实响应写入
   `scripts/fixtures/shop_llm_extractions.json`（模型 `glm-5`，录制于 2026-10-29）；
2. 常规回归用 `mode="replay"` 直接回放草稿，零网络、可重复；
3. `SHOP_LLM_LIVE=1` 时才执行真实调用。

回放测试断言「LLM 草稿 → Constraints」与「规则抽取 → Constraints」在**语义字段**上一致
（比较品类、预算、槽位种类/数值、能效、有货、歧义，不比较 `raw` 原文）。

这一步暴露过一个 prompt 问题，已修：

| 输入 | 错误行为 | 修正 |
|---|---|---|
| `75寸电视，预算5000` | 模型把「预算」也当成「左右」，返回 5,500 | prompt 明确：「预算5000」没有左右/以内字样时上限就是 5,000，不加余量 |
| `1万以内` | 未换算 | prompt 增加「万」的换算规则 |

修改 prompt 后重新录制 19/19 成功，回放与规则结果一致。

## 六、MCP Server（P3-B3）

### 6.1 定位

MCP 在这里是**适配器**：

- 工具实现只有 `toolkit.py` 一份；
- HTTP 导购在进程内直接调用，少一次序列化；
- MCP 让外部客户端（Claude Desktop / Claude Code）发现并调用同一批工具；
- 只读、stdio 传输、不监听端口、不暴露任意 SQL。

### 6.2 运行

```bash
cd /Users/fengjiabin/PycharmProjects/tcl-product-kb
PYTHONPATH=src /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 \
  scripts/shop_mcp_server.py
```

客户端配置：

```json
{"mcpServers": {"tcl-shop": {
  "command": "/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3",
  "args": ["/Users/fengjiabin/PycharmProjects/tcl-product-kb/scripts/shop_mcp_server.py"],
  "env": {"PYTHONPATH": "/Users/fengjiabin/PycharmProjects/tcl-product-kb/src"}
}}}
```

MCP 依赖是可选项：`requirements-mcp.txt` 固定 `mcp==2.3.0`
（2.x 把 `FastMCP` 改名为 `MCPServer`，导入路径为 `mcp.server.mcpserver`）。

### 6.3 错误语义

SDK 会把工具内未预期的异常吞成 `Error executing tool xxx`，模型拿不到原因。
处理分两层：

- schema 能表达的约束（品类枚举、槽位枚举、类型）直接写进函数签名，
  SDK 在调用前校验，客户端看到 `Input should be 'tv', 'refrigerator', …`；
- schema 表达不了的（对比数量 2–4、预算顺序）由 `toolkit` 的 Pydantic 校验，
  `mcp_server._run` 把它转成 MCP 的 `ToolError`，客户端收到 `is_error=True`
  且带可读原因。

```
category_id: Input should be 'tv', 'refrigerator', 'air_conditioner', 'washer' or 'monitor'
参数不合法：product_ids: List should have at least 2 items after validation, not 1
```

业务上的「无候选」「跨品类」「暂未收录」不是异常，仍是正常返回的结构化结果，
让模型自己决定怎么向用户解释。

## 七、API 与前端变化

### `POST /api/shop/guide`

新增可选字段 `extractor`：`"rule"`（默认）或 `"llm"`，其他值 422。
返回新增 `extractor` 元信息和 `trace`。

### `POST /api/shop/compare`

```json
{"product_ids": [23, 24]}
```

2–4 个 id，越界 422；跨品类返回 200 + `{found: false, reason: "cross_category"}`。
本版只提供 API，未做独立对比页。

### `/shop/guide`

- 表单底部新增「规则 / 模型」切换，切换时提示当前由谁解析需求；
- 结果标题旁显示「模型理解」或「模型失败 · 已回退规则」徽章；
- 新增折叠的「本次依据」面板，列出每次工具调用的入参、结果与耗时；
- 390px 无横向溢出。

## 八、验证记录（2026-10-29）

1. **P3 回归**：`scripts/shop_check_phase3.py`，19 个测试方法全部通过（11.5s，1 项跳过）。
   - 01–12：P3-A 原有抽取、候选、事实回查、拒答、RAG、确定性、HTTP 契约；
   - 13：工具注册表、schema、非法入参、未知工具；
   - 14：工具筛选与自然语言导购候选一致；
   - 15：对比结果逐格回查 `product_parameters` 与价格库存表，跨品类/缺货有结构化拒绝；
   - 16：trace 步骤、工具名、入参与结果摘要；
   - 17：19 题 LLM 回放与规则抽取语义一致；`guide(extractor="replay")` 与规则模式一致；
   - 18：模型异常、坏 JSON、越界品类、预算倒置、未知抽取器均回退规则并带原因；
   - 19：真实模型调用，仅 `SHOP_LLM_LIVE=1` 时执行（本次单独跑 30.6s 通过）。
2. **MCP 回归**：`scripts/shop_check_mcp.py` 18/18 通过——真实 stdio 握手、4 个工具清单与
   schema、搜索与进程内结果逐字节一致、单品参数带出处、同品类对比有差异项、
   跨品类拒绝、资料检索带页码、非法入参可读报错、调用前后数据库行数不变。
3. **P1 回归**：`scripts/shop_check_phase1.py` 8/8 通过（0.59s）。
4. **前端构建**：39 个模块；CSS 23.04 kB（gzip 5.41 kB）、JS 130.72 kB（gzip 48.10 kB）。
5. **真实浏览器（Chrome CDP）**：8 项全 PASS——规则模式出结果且无模型徽章、
   切换模型后出现「模型理解」、候选 3 个、无回退、提示文案写明事实来源、390px 无横向溢出。

## 九、已知边界

- **LLM 只做抽取**，不参与选品、不生成推荐文案、不做工具调用循环；这是刻意限制，
  保证「事实来自数据库」可被回归验证；
- **回放不等于实时**：fixture 是 glm-5 在录制时的响应，模型升级后需重录；
  实时只跑一个可选测试，不作为每次提交的门槛；
- **模型模式仍可能回退**：key 缺失、网络失败、超时 45s、返回不合规都会回到规则，
  页面只提示、不阻断；
- **对比只有 API**，没有独立对比页；前端只在工具 trace 里间接体现；
- **MCP 只读**：没有加购、下单、写库工具；也没有接入外部 MCP 工具（P6 接真实系统时再考虑）；
- **MCP 返回是文本 JSON**：当前 SDK 未声明 output schema 时 `structuredContent` 为空，
  客户端需读取 `content[0].text`；
- **单轮**：仍不保存会话上下文，`conv_session/conv_message` 未启用；
- 场景词（「小户型」「母婴」）仍未接入，规则抽取的同义改写覆盖仍有限。

## 十、下一步：P3-C 多轮澄清

1. 缺口追问 ≤2 轮：先补预算，再补尺寸/容量，选项式提问而非开放式；
2. 会话写入 `conv_session/conv_message`，页面支持连续提问与「上一轮条件」回显；
3. 澄清状态机仍用确定性代码，LLM 只在需要时把追问翻成自然语言；
4. 评估是否引入 LangGraph：只有在状态分支真正复杂、手写状态机开始难维护时才引入；
5. 之后才是业务面扩张（场景知识库、比价、售后 Agent），避免过早陷入「大而全」。
