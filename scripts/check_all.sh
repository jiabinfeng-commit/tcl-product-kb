#!/usr/bin/env bash
# P8 全套离线回归：按阶段串起所有确定性 check 脚本 + 两条端到端 + 前端构建。
#
# 只跑不依赖真实模型/云端 API 的套件；真实模型评测（step8_eval 等）需显式另行执行。
# 生成层（narrative）用例把模型调用替换成假实现，因此同样可以离线跑。
# 任一环节失败，脚本继续跑完其余环节，最后统一返回非零退出码。
#
# 用法：
#   bash scripts/check_all.sh
#   PYTHON=/path/to/python bash scripts/check_all.sh   # 覆盖解释器
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# 默认使用本项目唯一的 tclkb 环境；环境变量可覆盖，找不到时回落到 python3。
PYTHON="${PYTHON:-/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3}"
if [ ! -x "$PYTHON" ]; then
  PYTHON="python3"
fi

export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

# Milvus Lite 独占 db 文件：服务在跑时自检打不开同一份库（报 Open local milvus failed）。
# 向量是只读的（构建完才发布，之后不再改写），所以整目录热拷贝一份快照给自检用，
# 既不影响在跑的服务，也不用停服务。拷贝失败就退回直连真实库。
MV_DB="$ROOT/data/index/milvus.db"
if [ -d "$MV_DB" ] && [ -z "${TCLKB_MILVUS_URI:-}" ]; then
  MV_SNAP="${TMPDIR:-/tmp}/tclkb-milvus-snapshot-$$.db"
  rm -rf "$MV_SNAP"
  if cp -R "$MV_DB" "$MV_SNAP" 2>/dev/null; then
    export TCLKB_VECTOR_BACKEND="milvus"
    export TCLKB_MILVUS_URI="$MV_SNAP"
    trap 'rm -rf "$MV_SNAP"' EXIT
    echo "向量库快照：${MV_SNAP}（避免与在跑的服务争用 milvus.db）"
  fi
fi

# 失败计数：0 表示全部通过。
FAILED=0
# 通过的环节数，用于最后汇总。
PASSED=0

# run <名称> <命令...>
# 跑一个环节；成功 +1，失败只记数不中断，保证一轮看到所有问题。
run() {
  local name="$1"
  shift
  echo
  echo "============================================================"
  echo "▶ $name"
  echo "============================================================"
  if "$@"; then
    PASSED=$((PASSED + 1))
    echo "✔ $name"
  else
    FAILED=$((FAILED + 1))
    echo "✘ $name"
  fi
}

# 端到端会真实下单/加购，消耗 mock 库存；先复位种子，
# 否则 P1 的「库存可复现」检查在第二次运行时必然失败。
run "商城演示种子复位" "$PYTHON" scripts/shop_init.py
run "P1 商业数据底座" "$PYTHON" scripts/shop_check_phase1.py
# 表/列注释必须齐备：每张表有表注释、每一列有列注释（含 checkpointer 自建表）
run "数据库表与列注释" "$PYTHON" scripts/migrate_comments.py --check
run "P3 导购 Agent" "$PYTHON" scripts/shop_check_phase3.py
run "P3-C 多轮澄清" "$PYTHON" scripts/shop_check_phase3c.py
run "P3-C+ 会话收口" "$PYTHON" scripts/shop_check_phase3cplus.py
run "P4 场景与身份" "$PYTHON" scripts/shop_check_phase4.py
run "P5 交易闭环" "$PYTHON" scripts/shop_check_phase5_write.py
run "P6 售后 Agent" "$PYTHON" scripts/shop_check_phase6.py
run "P7 门店与留资" "$PYTHON" scripts/shop_check_phase7.py
run "有依据生成层" "$PYTHON" scripts/shop_check_narrative.py
run "MCP 工具服务" "$PYTHON" scripts/shop_check_mcp.py
run "P10 Agent 图与证据闭包" "$PYTHON" scripts/agent_check_graph.py
run "P10 断点恢复与确认闸门" "$PYTHON" scripts/agent_check_resume.py
# 客户端断连后不再推事件，但本轮投影照常落库
run "P10 断连取消" "$PYTHON" scripts/agent_check_cancel.py
# 生产关闭兼容层后，旧接口必须 410；核心接口与 Agent 会话必须不受影响
run "P10 兼容层开关" "$PYTHON" scripts/shop_check_legacy.py
# 20 条固定剧本算六项指标（成功率 / 工具准确率 / 无依据陈述率 / 步数 / 降级率 / P95）
run "P10 指标（20 条剧本）" "$PYTHON" scripts/agent_metrics.py
# 录制 → 回放：证明工具契约与证据闭包在数据变化后仍然成立
run "P10 trajectory 回放" "$PYTHON" scripts/agent_replay.py selfcheck
run "检索问答回归" "$PYTHON" scripts/step4_check_retrieval.py
run "型号对比回归" "$PYTHON" scripts/step5_check_compare.py
run "上传泛化回归" "$PYTHON" scripts/step7_check_generalization.py
run "端到端：导购" "$PYTHON" scripts/e2e_shopping.py
run "端到端：售后" "$PYTHON" scripts/e2e_aftersales.py

# 前端构建：只在依赖已安装时执行；没有 node_modules 视为环境未准备，明确跳过。
if [ -d "$ROOT/frontend/node_modules" ]; then
  run "前端构建" npm --prefix frontend run build
else
  echo
  echo "↷ 跳过前端构建：frontend/node_modules 不存在（先运行 npm install）"
fi

echo
echo "============================================================"
echo "汇总：$PASSED 个环节通过，$FAILED 个环节失败"
echo "============================================================"
if [ "$FAILED" -ne 0 ]; then
  exit 1
fi
