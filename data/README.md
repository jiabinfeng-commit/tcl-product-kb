# data/ —— 数据目录（不入版本库）

> **这个目录的内容全部被 `.gitignore` 排除。** 只保留目录结构（`.gitkeep`）。

## 为什么不入库

| 原因 | 具体 |
|---|---|
| **体积** | 实测 **732MB**，单文件最大 **44MB**（说明书 PDF）。GitHub 单文件硬上限 100MB，仓库建议 < 1GB |
| **版权** | `raw/manuals/` 里是 **TCL 官方说明书 PDF**，属第三方内容，不适合放公开仓库 |
| **可复现** | 所有数据都能用 `scripts/` 里的脚本重新拉取，不需要版本管理 |

## 目录职责

```
data/
├── raw/                     原始数据（只读，绝不修改）
│   ├── _sitemap.xml         官网 sitemap（931 条 URL）
│   ├── _cache/              网页原始 HTML 缓存（323 个文件）
│   ├── manuals_index.jsonl  说明书索引（3,632 条：型号+品类+PDF地址）
│   ├── manuals/             下载的说明书 PDF
│   └── manuals_sample_report.json
├── parsed/                  解析后的统一中间格式（UIF）
│   ├── blog.jsonl           51 篇博客文章
│   ├── products.jsonl       268 个产品页
│   └── manuals.jsonl        26 份说明书（文字链路 14 + OCR 链路 12）
├── extracted/               抽取结果（Step 3 产出）
├── eval/                    评测集（Step 8 产出）
└── README.md                本文件
```

## 怎么重新生成

```bash
# 环境：依赖装在隔离 venv（见 docs/02 E1，
#       注意 base 是 Python 3.14，很多包装不上）
PY=/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3

# ① 抓官网 sitemap + 收割真实型号 + 验证型号正则
/opt/miniconda3/bin/python3 scripts/step2_harvest.py

# ② 抓博客文章 + 产品页 → 解析成 UIF
/opt/miniconda3/bin/python3 scripts/step2_ingest.py --only blog
/opt/miniconda3/bin/python3 scripts/step2_ingest.py --only products

# ③ 从官方服务站点收割说明书索引（3,632 条）
$PY scripts/step2b_manual_api.py --max-id 45

# ④ 分层抽样验证说明书结构（先看值不值得全量下）
$PY scripts/step2c_manual_sample.py --per-category 5

# ⑤ 构建说明书语料（文字链路 + OCR 链路，含自动降级）
$PY scripts/step2d_build_corpus.py --all --per-category 6
```

## 数据源说明

| 来源 | 内容 | 合规依据 |
|---|---|---|
| `www.tcl.com` sitemap | 931 条 URL | robots.txt 明确 Allow AI 爬虫，对通用 UA 无全局禁止 |
| 官网博客 / 产品页 | 319 篇 | 同上 |
| `service2.tcl.com/api.php` | 3,632 份说明书索引 | 说明书是面向消费者公开提供下载的服务内容 |

**抓取器自带三重保护**（见 `src/tclkb/ingest/fetcher.py`）：
robots.txt 校验 + 请求限速（1.5s）+ 本地缓存。
