# 合同催收管理系统 —— 上云容器镜像（2026-10-22）
#
# 设计要点：
#   · 纯标准库，零第三方 pip 依赖 → 镜像里只有 python 运行时 + 代码
#   · **不装 apt 包**：基础镜像已自带 /usr/share/zoneinfo 与 CA 证书（实测确认），
#     TZ=Asia/Shanghai 直接生效 → 构建不依赖国外 deb 源，镜像更小、离线也能重建
#   · 非 root 运行（uid/gid 10001），配合 compose 的 no-new-privileges + cap_drop ALL
#   · **业务数据不打进镜像**：台账 / 附件 / 文书草稿 / 备份 / runtime 全部由卷挂载，
#     镜像里只有代码。好处：① 客户数据不留在镜像层；② 换镜像不动数据。
#   · 监听 0.0.0.0:8771（容器内），对外由 compose 端口映射 + 反代控制。
#
# 基础镜像留成参数：国内机器直连 docker.io 常常超时，构建时传镜像站即可：
#   docker build --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim-bookworm -t htcs:1.1.1 .
# 云服务器（或能直连 docker.io 的环境）不传这个参数，用默认官方地址。
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8771

RUN groupadd -g 10001 app \
 && useradd -u 10001 -g app -M -s /usr/sbin/nologin app

WORKDIR /app

# 2026-10-29 数据层迁 MySQL：唯一第三方依赖 PyMySQL（纯 Python，无编译依赖）。
# ⚠️ 用**离线 wheel**（vendor/ 目录），构建过程不联网 —— 国内构建机拉 pypi 常超时。
COPY vendor/ /tmp/vendor/
RUN pip install --no-cache-dir --no-index --find-links /tmp/vendor pymysql  && rm -rf /tmp/vendor

# 代码（.dockerignore 已排除台账/附件/文书草稿/备份/runtime/__pycache__）
COPY --chown=app:app . /app

# 数据目录先建空壳并授权；运行时由卷覆盖（首次启动 app 会补空台账）
RUN mkdir -p /app/台账 /app/附件 /app/文书草稿 /app/备份 /app/runtime \
 && chown -R app:app /app

USER app
EXPOSE 8771
STOPSIGNAL SIGTERM

# 存活探针走 /healthz（该接口不读台账，探针不会产生 IO 抖动）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8771/healthz', timeout=4).status == 200 else 1)"

CMD ["python", "server.py"]
