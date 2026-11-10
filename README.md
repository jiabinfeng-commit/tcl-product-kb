# TCL 产品知识平台 · 星澜商城

把散落的说明书、参数表、故障资料汇聚成**可检索、可问答、可参数对比、可溯源**的知识平台；并在同一份数据之上，用一个虚构品牌「星澜 / XINGLAN」的演示商城，把「选、买、装、修、到店」串起来。

覆盖品类：电视、显示器、空调、冰箱、洗衣机、智能门锁（6 个品类，**加品类只改配置**）。

**三条铁律**：查不到 ≠ 不支持；必须带出处；检索不到就拒答。它们优先于召回率、话术自然度和交付速度。

---

## 当前状态（2026-11-10）

| 维度 | 现状 |
|---|---|
| 知识库 | 305 款产品、1,038 条参数、88 项参数定义；271 份说明书 PDF，解析语料 265 份 |
| 检索索引 | BM25 10,352 块 + 上传增量 41 块 = 活跃 10,393 块，语义覆盖 100%；`hybrid_rrf`（BM25 + 全库余弦 + RRF） |
| 向量存储 | Milvus Lite `data/index/milvus.db`（`TCLKB_VECTOR_BACKEND=milvus`，默认仍可切回 `npy`） |
| 模型 | 嵌入：本机 Ollama `bge-m3:latest`（1024 维，免费）；生成：云端 `deepseek-flash` |
| 商城 | 305 个在售 SKU、20 家门店 / 6 城；全部虚构品牌与 mock 数据 |
| 账户 | P9 手机号 + 密码登录（PBKDF2）、地址、收藏、优惠券、评价、物流、退款；`X-Demo-User` 演示旁路保留 |
| Agent | P10 LangGraph 工具循环：4 域 15 工具、证据闭包、确认闸门、Postgres 断点恢复、SSE、MCP |
| 回归 | `bash scripts/check_all.sh` **22/22 通过**（含种子复位、前端构建、MCP、端到端导购/售后） |

---

## 能做什么

| 能力 | 用户看到什么 | 入口 |
|---|---|---|
| 参数查询 / 型号对比 | 参数值 + 文档名 + 页码；未收录写「暂未收录」 | `/` |
| 说明书问答 | 原文片段与出处；检索不到明确拒答 | `/` |
| 导购 | 规则 + 模型解析需求，候选带证据、缺失标 `unknown`、无证据不硬推、可点击放宽 | `/shop/guide`、商城右下角抽屉 |
| 交易 | 服务端购物车、结算、库存预留/实扣、幂等与防超卖、物流、退款 | `/shop/cart`、`/shop/checkout`、`/shop/orders` |
| 账户 | 注册登录、地址簿、收藏、优惠券、评价展示 | `/shop/login`、`/shop/account` |
| 售后 | 四类红线转人工；按说明书原文给步骤；显式确认后建 mock 工单 | `/shop/aftersales` |
| 门店与留资 | 按城市匹配 20 家演示门店；留资只读脱敏工作台 | `/shop/stores`、`/shop/admin/leads` |
| 智能客服 | 一个入口承接导购/查单/售后；写操作先出确认卡 | 抽屉、`/shop/guide`、`/shop/aftersales` |

---

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/00-架构总览.md`](docs/00-架构总览.md) | 系统上下文、模块地图、数据流、存储布局、关键架构决策 |
| [`docs/01-技术细节.md`](docs/01-技术细节.md) | 数据管线、抽取归一化、检索与向量后端、ModelStore、Agent、交易、P9、测试运维 |
| [`docs/02-业务说明.md`](docs/02-业务说明.md) | 角色与流程、导购/交易/售后/门店规则、账户体系、验收指标、演示边界 |
| [`docs/Agent代码导读.md`](docs/Agent代码导读.md) | 从 `agent/graph.py` 到 `runtime.py`、`tools.py`、`verify.py` 的阅读路线 |

---

## 快速开始

前提：本机 PostgreSQL（OrbStack 的 `rag-postgres`，库 `tcl_product`）、Ollama 已拉取 `bge-m3`、Node 已安装前端依赖。

```bash
cd /Users/fengjiabin/PycharmProjects/tcl-product-kb
PY=/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3

# 1. 依赖（按需）
$PY -m pip install -r requirements.txt
$PY -m pip install -r requirements-agent.txt -r requirements-mcp.txt
$PY -m pip install -r requirements-milvus.txt      # 用 Milvus Lite 时才需要
$PY -m pip install -r requirements-ocr.txt         # 扫描版 PDF 才需要

# 2. 环境变量（写在项目根 .env；只列变量名）
#    TCLKB_PG_PASSWORD=...
#    DEEPSEEK_API_KEY=...
#    TCLKB_VECTOR_BACKEND=milvus
#    TCLKB_MILVUS_URI=/Users/fengjiabin/PycharmProjects/tcl-product-kb/data/index/milvus.db

# 3. 启动（8000 端口请由你自己启动；临时调试换端口）
PYTHONPATH=src $PY -m uvicorn tclkb.serve.app:app --host 127.0.0.1 --port 8000
# 或：$PY scripts/dev_server.py --port 8010

# 4. 前端（开发 5173；构建产物由 FastAPI 托管在 /shop/）
npm --prefix frontend install
npm --prefix frontend run build

# 5. 健康检查与离线回归
curl -s http://127.0.0.1:8000/api/health
bash scripts/check_all.sh
```

浏览器打开 `http://127.0.0.1:8000`（知识问答）和 `http://127.0.0.1:8000/shop/`（商城）。演示账号见 `docs/02-业务说明.md` §7。

### 重建数据产物

日常启动不需要重建；以下操作会改 `data/` 与索引，按需执行：

```bash
$PY scripts/step2e_parse_manual_files.py --dry-run   # 先看有哪些新 PDF
$PY scripts/step2e_parse_manual_files.py             # 解析说明书 → data/parsed/manuals.jsonl
$PY scripts/step3_init_db.py                         # 建表/同步品类与参数（幂等）
$PY scripts/step3_load_db.py --dry-run && $PY scripts/step3_load_db.py
$PY scripts/step4_build_index.py                     # 切块 + BM25 → data/index/bm25.json
```

向量由 ModelStore 管理，不在 BM25 脚本里：

- 页面「检索设置」手动准备/继续；构建完成才切换代际，旧代保留可回滚。
- 命令行重建当前 Milvus 索引：`$PY scripts/step4_migrate_vectors_milvus.py --keep-cache`（备份 → 复位 → 用缓存补缺失 → 读回校验；全量重算约 25 分钟，复用缓存约 6 分钟）。
- `scripts/step4_build_vectors.py` 是旧版 npy 路径（写 `cloud_vectors.npy`），只在明确需要 npy 时使用。
- 嵌入走本机 Ollama，不消耗云额度；缓存按「配置指纹 + 文本 SHA-256」存在 `data/index/cloud_embedding_cache.sqlite`。
- 迁移脚本（`migrate_p5/p7/p9/p10.py`）与 `migrate_comments.py --check` 均可重复执行；新增表/列必须有 `COMMENT ON`。

---

## 目录结构

```
tcl-product-kb/
├── docs/                 4 份文档（架构 / 技术细节 / 业务 / Agent 代码导读）
├── config/
│   ├── settings.yaml     模型、检索阈值、Agent 预算、切块
│   ├── categories/       6 个品类定义（加品类只加这里的文件）
│   └── scenarios/        4 个导购场景（偏好必须能指到说明书原文）
├── src/tclkb/
│   ├── config/           配置模型与加载器
│   ├── domain/           领域模型（Product/Document/Chunk/Provenance…）
│   ├── ingest/           多格式解析为统一 UIF
│   ├── extract/          参数抽取（表格、行投影、能效页）
│   ├── normalize/        型号消歧与数值/单位归一化
│   ├── retrieve/         BM25、嵌入、RRF、ModelStore、Milvus Lite
│   ├── serve/            FastAPI、路由、问答管线、上传、商城/Agent API
│   ├── shop/             导购、会话、交易、售后、账户、门店、展示与渲染
│   ├── agent/            LangGraph 图、工具、证据校验、SSE、checkpoint
│   └── storage/          DDL、迁移、数据库连接
├── frontend/             Vue 3 + Vite 商城与智能客服
├── scripts/              流水线、迁移、回归、评测、端到端
└── data/                 raw / parsed / extracted / index / eval（可重建，不入库）
```

---

## 设计原则

| 原则 | 一句话 | 落点 |
|---|---|---|
| **事实与表达分离** | 参数、价格、库存、页码由代码给；模型只负责说自然 | `shop/narrative.py`、`agent/verify.py` |
| **品类无关** | 加品类不改核心代码 | `config/categories/*.yaml` |
| **离线 / 在线分离** | 抽取与嵌入慢且可失败，检索与问答只读已发布索引 | `ingest`+`extract` / `retrieve`+`serve` |
| **按问题类型分流** | 参数与对比走 SQL，文档问答才走 RAG | `serve/router.py`、`serve/pipeline.py` |
| **写操作必须先确认** | 加购、报修由用户显式确认后才落库，重复确认幂等 | `agent/graph.py` 确认闸门 |

---

## 阶段与状态

| 阶段 | 内容 | 状态 |
|---|---|---|
| P1 | 商业数据底座（14 张表、SKU/库存/促销/门店种子） | ✅ |
| P2 | Vue 商城前端，FastAPI 托管 `/shop/` | ✅ |
| P3 | 导购 Agent、只读工具层、MCP、多轮澄清 | ✅ |
| P4 | 场景、否定、放宽重试、演示身份 | ✅ |
| P5 | 交易闭环（预留/实扣/释放、防超卖、幂等） | ✅ |
| P6 | 售后 Agent（三流分派、红线、工单确认） | ✅ |
| P7 | 门店与留资、脱敏只读工作台 | ✅ |
| P8 | 端到端与离线总回归体系 | ✅ |
| P9 | 商城增强：账户、地址、收藏、优惠券、评价、物流、退款 | ✅ |
| P10 | Agent 改造：工具循环、证据闭包、确认闸门、断点恢复、SSE | ✅ |
| 后续 | 真实支付/售后坐席、短信与风控、P9 专项回归、Agent P95 优化 | 未承诺，见 `docs/02` §13 |

---

## 演示与合规边界

- 商城品牌「星澜 / XINGLAN」、展示型号 `XL-*`、门店、地址、电话均为虚构；价格、库存、促销、订单、CRM、设备、工单、留资均带 `is_mock`，**不代表真实经营信息**。
- 不接真实支付、不开票、不对接仓库/快递；不接真实售后坐席、不派单、不远程控制设备。
- 演示身份 `X-Demo-User` 可自报，**不是鉴权**；`/shop/admin/leads` 工作台无登录控制。上线前必须移除旁路、补齐鉴权、短信验证与限流。
- 不输出密钥；模型密钥只从环境变量读取。导购/售后会话保留 30 天，启动时与每日 03:00 清理。

---

## 环境约束

- macOS / Apple Silicon，16GB 内存；容器运行时 OrbStack，本项目只操作 `rag-postgres` 里的 `tcl_product`。
- Python 解释器：`/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3`（源码运行需 `PYTHONPATH=src`）。
- 本机 Ollama `127.0.0.1:11434` 提供 `bge-m3:latest`；生成走云端 `https://api.deepseek.com`。
- Milvus Lite 的 `milvus.db` 单进程独占：服务在跑时，自检脚本要么停服务，要么用 `check_all.sh` 的临时快照。
- Git remote 必须保持 SSH：`git@github.com:jiabinfeng-commit/tcl-product-kb.git`。本机全局规则会把 HTTPS 地址改写到第三方镜像，不要改成 HTTPS。
