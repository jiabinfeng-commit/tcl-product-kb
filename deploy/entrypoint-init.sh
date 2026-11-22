#!/bin/sh
# 一次性初始化容器：建表、迁移、播种商城数据，可选灌入知识库。
#
# 所有步骤都是幂等的，重复执行不会重复写数据；失败即退出，compose 不会放行 app。
# 不在这里建索引：切块与嵌入需要读原始语料并调用 Ollama，耗时以十分钟计，
# 应作为离线构建步骤在宿主机执行，产物通过 data/index 卷挂载。

set -eu

cd /app
export PYTHONPATH=/app/src

echo "== 知识库表与品类参数 =="
python scripts/step3_init_db.py

echo "== 商城迁移 P5 / P7 / P9 / P10 =="
python scripts/migrate_p5.py
python scripts/migrate_p7.py
python scripts/migrate_p9.py
python scripts/migrate_p10.py

# 有解析产物才灌知识库；没有就只保留商城种子，服务仍可启动（问答会拒答）。
if [ -s data/parsed/manuals.jsonl ] || [ -s data/parsed/products.jsonl ]; then
  echo "== 灌入解析后的知识库数据 =="
  python scripts/step3_load_db.py
else
  echo "== 跳过知识库灌入：data/parsed 为空 =="
fi

echo "== 商城种子（价格/库存/促销/门店，全部 is_mock）=="
python scripts/shop_init.py

echo "== 初始化完成 =="
