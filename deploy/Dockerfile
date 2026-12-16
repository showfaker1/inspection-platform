FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/inspection
COPY requirements.txt ./

FROM base AS api
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/inspection
COPY backend/__init__.py backend/export_oss.py ./backend/
COPY backend/app/ ./backend/app/
USER 10001:10001
EXPOSE 8765
CMD ["python", "-m", "uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8765", "--no-proxy-headers"]

FROM base AS web
# 网关依赖的版本沿用项目清单，镜像中不放入后端代码、连接配置和运行数据。
RUN grep -iE '^(fastapi|uvicorn|jinja2|httpx|python-multipart)[=<>!~]' requirements.txt > /tmp/web.txt \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r /tmp/web.txt
COPY web/__init__.py web/gateway.py ./web/
COPY web/templates/ ./web/templates/
COPY web/static/ ./web/static/
COPY web/build.py ./web/
RUN python -m web.build
USER 10002:10002
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "web.gateway:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
