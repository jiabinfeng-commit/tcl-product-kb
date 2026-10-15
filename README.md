# TCL 产品知识平台

把散落在各处的 TCL 产品知识（规格书、说明书、FAQ、客服话术、故障码表、售后政策、宣传物料）汇聚成一个**可检索、可问答、可参数对比、可溯源**的内部知识平台。

覆盖品类：电视、显示器、空调、冰箱、洗衣机、智能门锁（多品类，且**加品类不用改代码**）。

---

## 先读这个

**`docs/00-技术思路.md`** —— 为什么这么设计、每个决策的取舍、初学者会踩的坑。
**`docs/01-Step2-数据方案.md`** —— 数据从哪来、两条被真实数据推翻的假设。
**`docs/02-踩坑记录.md`** —— **28 个坑按层面分类**（数据/解析/检索/模型/工程/方法论/架构）+ 29 条可迁移规则速查。
**`docs/03-Step3-参数抽取.md`** —— 归一化层（型号消歧 + 值归一化）与表格抽取思路。
**`docs/04-阅读指南.md`** —— **读哪些文件、按什么顺序、读到什么程度**（2,892 行里只读 668 行）。
**`docs/05-Git推送配置.md`** —— Git 配置与 ghproxy 安全说明。
**`docs/06-数据库打通.md`** —— PostgreSQL 接通、建表、同步配置、冒烟测试。
**`docs/08-Step4-检索问答.md`** —— 结构感知切块、BM25、去模板（连错四次的复盘）。
**`docs/09-Step5-7-8-服务与评测.md`** —— 意图路由、FastAPI 服务、评测体系（含 6 个被评测逼出来的 bug）。
**`docs/10-项目交接说明.md`** —— **给 Codex / 接手方**：进度 / 环境 / 代码地图 / 任务规格 / 已知坑 / 验证基线。
**`docs/11-Codex任务提示词.md`** —— **可直接复制给编码 Agent 的提示词**（含硬约束、验证基线、反例）。

代码只是结论。看不懂设计，代码就是一堆文件。

---

## 快速开始

```bash
# 环境（本机 /opt/miniconda3 已带 pydantic + pyyaml）
cd ~/PycharmProjects/tcl-product-kb

# Step 1 自检：验证配置驱动的多品类骨架
/opt/miniconda3/bin/python3 scripts/check_categories.py

# Step 2 自检：数据源盘点 + 真实型号收割 + 正则验证
/opt/miniconda3/bin/python3 scripts/step2_harvest.py
/opt/miniconda3/bin/python3 scripts/step2_harvest.py --fetch 5   # 加抓页面取权威型号
```

预期输出：Step 1 加载 6 品类 → 凭空加「扫地机器人」跑通；
Step 2 盘点 931 条 URL → 284 个产品页 → 用真实型号验证正则。

---

## 目录结构

```
tcl-product-kb/
├── docs/
│   └── 00-技术思路.md          ★ 先读这个
├── config/
│   ├── settings.yaml           全局配置（存储、模型、检索参数）
│   └── categories/             ★ 品类定义，加品类只加这里的文件
│       ├── tv.yaml
│       ├── monitor.yaml
│       ├── air_conditioner.yaml
│       ├── refrigerator.yaml
│       ├── washer.yaml
│       └── smart_lock.yaml
├── src/tclkb/
│   ├── config/
│   │   ├── schemas.py          配置的 Pydantic 模型 + 校验规则
│   │   └── loader.py           配置加载 + 品类注册中心
│   ├── domain/
│   │   └── models.py           领域模型（Product/Document/Chunk/ParamValue…）
│   ├── ingest/                 【Step 2】文档接入与解析
│   │   ├── uif.py              ★ 统一中间格式（ParsedDoc / Block）
│   │   ├── fetcher.py          合规抓取器（限速 + 缓存 + robots 检查）
│   │   ├── html_parser.py      HTML → UIF（三层去壳）
│   │   └── sitemap.py          sitemap 解析 + URL 分类 + 型号收割
│   ├── storage/
│   │   └── ddl.sql             数据库表结构（EAV + 物化视图）
│   ├── extract/                【Step 3】参数抽取（表格 + 序列标注）
│   ├── normalize/              【Step 3】型号/数值归一化
│   ├── retrieve/               【Step 4】混合检索 + RAG
│   └── serve/                  【Step 5/7】API 与路由
├── scripts/
│   ├── check_categories.py     Step 1 自检
│   └── step2_harvest.py        Step 2 自检（数据源 + 型号 + 正则）
└── data/
    ├── raw/                    原始文档 + sitemap + 抓取缓存（只读，绝不修改）
    ├── parsed/                 解析后的 UIF
    ├── extracted/              抽取结果（含型号清单）
    └── eval/                   评测集
```

---

## 三个设计原则（详见 docs/00）

| 原则 | 一句话 | 落点 |
|---|---|---|
| **品类无关** | 加品类不改代码 | `config/categories/*.yaml` |
| **离线/在线分离** | 抽取慢、问答快，两条链路解耦 | `ingest`+`extract` / `retrieve`+`serve` |
| **按问题类型分流** | 参数查询走 SQL，文档问答才走 RAG | `domain/models.py::Intent` |

---

## Step 1 已交付

- [x] 项目骨架（分层目录）
- [x] 6 个品类的配置（60 个参数维度）
- [x] 配置校验层（Pydantic）——错误**在加载时**就报错
- [x] 品类注册中心 + 跨品类一致性检查
- [x] 领域模型（含 `Provenance` 溯源结构、`QueryPlan` 意图计划）
- [x] 数据库 DDL（EAV 核心表 + 物化视图补性能）
- [x] 自检脚本，实测「加品类不改代码」

### Step 1 的三个"意外收获"

写自检脚本的过程中，**校验层抓出了三个配置错误**（都是配置的问题，不是代码的问题）：

| # | 问题 | 谁来抓的 |
|---|---|---|
| 1 | `apf` 是无量纲比值，却被要求给单位 | Pydantic 校验 → 改成显式声明 `dimensionless: true` |
| 2 | `75Q10K` / `98X11H` 匹配不上自己写的正则 | **正则与示例自检** → 正则假设错了（以为是"数字-字母-数字"，实际是"字母-数字-字母"） |
| 3 | `backlight_zones` 是计数，不是可换算量纲 | 同上 → 显式声明无量纲 |

> 这三个错误如果留到 Step 3 抽取阶段才暴露，你要花几小时跑流水线才发现"怎么什么都没抽出来"。
> **这就是"错误要早暴露"的具体收益。**

（该结论已被 Step 2 用真实数据大幅修正，见下文。）

---

## Step 2 已交付

- [x] 合规抓取器（robots 检查 + 限速 + 缓存）
- [x] sitemap 解析与数据源盘点（931 条 URL → 284 个产品页 + 55 篇博客）
- [x] **统一中间格式 UIF**（`ParsedDoc` / `Block`）
- [x] HTML 解析器（三层去壳，实测 3148 字 → 1470 字纯正文）
- [x] **6 份品类配置的型号正则全部用真实数据重写**
- [x] 真实型号收割 + 正则验证脚本

### Step 2 的两条核心结论（详见 docs/01）

**① 我凭想象写的正则，在真实数据上漏报 90%。**

| 品类 | 改前漏报 | 改后漏报 |
|---|---|---|
| 洗衣机 | 41/41（**100%**） | 3（经核实非真漏） |
| 冰箱 | 44/45 | **0** |
| 电视 | 40/44 | **0** |
| 门锁 | 7/15 | **0** |
| 空调 | 38/56 | 21（经核实非型号） |

真实形态：电视是 `C11`/`X11`/`Q8E`（纯系列名，**不是我猜的 `55C655`**）；
冰箱是 `R491P8-U`（营销名）；洗衣机是 `G100P12-HDI`。

> **教训：任何"凭经验写规则"的环节，必须先看一眼真实数据。**

**② 型号正则「在原理上」无法区分品类。**

```
电视：  C11
门锁：  C10
冰箱：  C10 SS
```

字符形态完全相同 → 信息不足 → 换更复杂的正则也没用。

**正确架构是职责分离**：
- 型号正则 → 只负责**召回候选**（宁可多召）
- 上下文消歧层 → 负责**判定品类**，证据优先级：
  - ★★★ **URL 分区**（`/tvs/...` 是站点自己标的，最可靠）
  - ★★ 品类词（文本里的"电视""空调"，已落到 `context_hints` 字段）
  - ★ 参数名线索

### ⚠️ Step 2 如实说明的数据缺口

| 缺口 | 情况 |
|---|---|
| **产品规格表** | 产品页是 JS 渲染，静态抓不到。我一度用关键词计数以为找到了（"分区"87 次），**结果全是导航链接** —— 教训：计数 ≠ 数据存在 |
| **显示器** | 官网中国站 sitemap 里样本为 **0**，已在 `monitor.yaml` 显式标注「未经真实数据验证」 |
| **型号 vs 尺寸** | URL 是 `85-inch-c11`，真实型号是 `C11`，85 是尺寸不是型号的一部分 |

---

## 阅读顺序（建议）

1. `docs/00-技术思路.md` —— 建立全局观（架构与决策取舍）
2. `docs/01-Step2-数据方案.md` —— 数据方案与两条被推翻的假设
3. `config/categories/tv.yaml` —— 看"数据长什么样"（含真实型号与 context_hints）
4. `src/tclkb/config/schemas.py` —— 看"怎么约束数据"
5. `src/tclkb/ingest/uif.py` —— 看"中间格式为什么这么设计"
6. `src/tclkb/ingest/html_parser.py` —— 看"去壳三层策略"
7. `src/tclkb/ingest/fetcher.py` —— 看"合规抓取怎么做"
8. `src/tclkb/domain/models.py` —— 看"业务概念怎么表达"
9. `src/tclkb/storage/ddl.sql` —— 看"数据怎么落库"
10. `scripts/step2_harvest.py` —— 看"怎么用真实数据验证自己的假设"

---

## 环境约束（本机实测）

- macOS / Apple Silicon，物理内存 16GB
- 容器运行时是 **OrbStack**；跑重型训练前先完全退出 OrbStack 释放内存
- **HuggingFace 不通**，模型一律走 ModelScope
- GitHub 走 `ghproxy.net` 镜像（`~/.gitconfig` 已配好 `insteadOf`）
- Python：`/opt/miniconda3/bin/python3`（已带 pydantic 2.x + pyyaml）

---

## 路线图

| Step | 内容 | 状态 |
|---|---|---|
| 1 | 骨架 + 品类配置 + 数据模型 | ✅ 完成 |
| 2 | 数据源发现 + 解析层 + 正则修正 | ✅ 完成 |
| 3 | 参数抽取 + 上下文消歧 + 归一化 | 待做（建议：先打通文档问答链路） |
| 4 | 混合检索 + RAG 问答 | 待做 |
| 5 | 意图路由 | 待做 |
| 6 | 序列标注 + LoRA 微调 | 待做 |
| 7 | Web 前端 + 服务化 | 待做 |
| 8 | 评测体系 | 贯穿始终 |
