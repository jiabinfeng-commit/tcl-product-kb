# syntax=docker/dockerfile:1
#
# 星澜知识平台镜像：前端构建 + Python 运行时两阶段。
#
# 边界：镜像只负责在线服务（FastAPI + 已构建的 SPA）。
# 解析、抽取、嵌入、建索引仍在宿主机离线执行，产物经 data/ 卷挂载进容器——
# 这些步骤慢、依赖原始 PDF 与 Ollama，放进启动流程会让容器启动时间不可控。

FROM node:20-alpine AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim AS runtime

# 国内环境可传 --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=""

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# libgomp1：numpy 与 Milvus Lite 依赖的 OpenMP 运行时，slim 镜像不自带。
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依赖分层：requirements 不变时复用缓存，改源码不触发重装。
COPY requirements.txt requirements-agent.txt requirements-milvus.txt ./
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+--index-url "$PIP_INDEX_URL"} \
      -r requirements.txt -r requirements-agent.txt -r requirements-milvus.txt

COPY src/ ./src/
COPY config/ ./config/
COPY scripts/ ./scripts/
COPY deploy/entrypoint-init.sh ./deploy/entrypoint-init.sh
COPY --from=frontend /build/dist ./frontend/dist

# 非 root 运行。data/ 下的目录在镜像里预建，实际内容由 compose 挂载宿主机目录。
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
 && mkdir -p data/raw data/parsed data/extracted data/eval data/index \
 && chown -R app:app /app \
 && chmod +x deploy/entrypoint-init.sh

USER app
EXPOSE 8000

# Milvus Lite 是单进程独占的文件库，多 worker 会争用同一个 milvus.db。
# 健康检查不能只看 HTTP 200：/api/health 在数据库不可用时仍返回 200，
# 必须同时校验 ok 与 db_ok。
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import json,urllib.request,sys; d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)); sys.exit(0 if d.get('ok') and d.get('db_ok') else 1)"

CMD ["python", "-m", "uvicorn", "tclkb.serve.app:app", \
     "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
