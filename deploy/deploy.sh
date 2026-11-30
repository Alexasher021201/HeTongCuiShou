#!/usr/bin/env bash
# 合同催收管理系统 —— 一键部署（OpenCloudOS / 任意已装 Docker 的 Linux）
# 2026-10-29：应用 + MySQL 双容器
#
# 用法（在服务器上，解压后的 htcs-deploy 目录里）：
#   bash deploy.sh                 # 起服务（空库，首次打开建管理员）
#   bash deploy.sh --with-data     # 起服务并导入 sql/02_data.sql 里的历史数据
#
# 只做五件事：检查环境 → 建目录 → 加载镜像 → 起两个容器 → 自检。
# 不动服务器上其他容器，不改 Caddy/Nginx。
set -euo pipefail

GREEN='\033[0;32m'; RED='\033[0;31m'; YEL='\033[0;33m'; NC='\033[0m'
ok()   { echo -e "${GREEN}[OK]${NC} $*"; }
warn() { echo -e "${YEL}[!]${NC} $*"; }
die()  { echo -e "${RED}[失败]${NC} $*"; exit 1; }
step() { echo; echo "──── $* ────"; }

WITH_DATA=0
for a in "$@"; do [ "$a" = "--with-data" ] && WITH_DATA=1; done

cd "$(dirname "$0")"

step "1/5 环境检查"
command -v docker >/dev/null 2>&1 || die "没有 docker"
docker info >/dev/null 2>&1 || die "docker 没运行，或当前用户没有权限（sudo usermod -aG docker \$USER 后重新登录）"
ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null)"

if docker compose version >/dev/null 2>&1; then COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then COMPOSE="docker-compose"
else die "缺少 docker compose"; fi
ok "compose 可用"

step "2/5 建数据目录"
mkdir -p data/mysql data/附件 data/文书草稿 data/备份 data/runtime
if ! chown -R 10001:10001 data/附件 data/文书草稿 data/备份 data/runtime 2>/dev/null; then
  warn "chown 失败（可能不是 root）；若之后 app 报 Permission denied，用 sudo 重跑"
fi
ok "数据目录就绪：$(pwd)/data"

step "3/5 加载镜像"
# 2026-11-16：原来这里写死 htcc:1.2.0 —— 镜像早就 1.2.16 了，脚本还在找 1.2.0 的包，
# 一跑就「找不到 htcc-1.2.0.tar」。改成变量，默认与 docker-compose.yml 一致。
APP_IMAGE="${APP_IMAGE:-htcs:1.2.204}"
if docker image inspect "$APP_IMAGE" >/dev/null 2>&1; then
  ok "应用镜像已存在：$APP_IMAGE"
else
  if [ -f "${APP_IMAGE}.tar" ]; then
    echo "  加载应用镜像…"; docker load -i "${APP_IMAGE}.tar"; ok "应用镜像已加载"
  elif [ -f "${APP_IMAGE}.tar.gz" ]; then
    echo "  加载应用镜像（压缩包）…"; gunzip -c "${APP_IMAGE}.tar.gz" | docker load; ok "应用镜像已加载"
  else
    die "找不到 ${APP_IMAGE}.tar 或 ${APP_IMAGE}.tar.gz（可用 APP_IMAGE=htcs:x.y.z 指定）"
  fi
fi
# 让下面的 docker compose 用同一个 tag（compose 里写的是 ${APP_IMAGE:-...}）
export APP_IMAGE

if docker image inspect mysql:8.4 >/dev/null 2>&1; then
  ok "MySQL 镜像已存在"
elif [ -f mysql-8.4.tar.gz ]; then
  echo "  加载 MySQL 镜像（约 230MB，1-2 分钟）…"
  gunzip -c mysql-8.4.tar.gz | docker load
  ok "MySQL 镜像已加载"
else
  warn "本地没有 mysql:8.4，尝试从镜像站拉取…"
  docker pull docker.m.daocloud.io/library/mysql:8.4 || die "拉取失败，请把 mysql-8.4.tar.gz 一起上传"
  docker tag docker.m.daocloud.io/library/mysql:8.4 mysql:8.4
  ok "MySQL 镜像已就绪"
fi

step "4/5 启动容器"
$COMPOSE up -d
echo "  等待数据库健康…"
for i in $(seq 1 40); do
  if docker inspect --format '{{.State.Health.Status}}' htcs-db 2>/dev/null | grep -q healthy; then
    ok "数据库就绪"; break
  fi
  sleep 3
done

# 2026-11-16：`sql/02_data.sql` 已删除 —— 那是 dz 时代的历史数据（180 行 INSERT），
# 表结构早就变了（evidence_dir 已删、编号规则已换），导入必失败。
# 数据一律在界面「一键导入」用源表 xlsx 导入，不再走 SQL 灌数据。

step "5/5 自检"
echo "  等待应用健康…"
for i in $(seq 1 30); do
  if curl -fsS -m 3 http://127.0.0.1:8771/healthz >/dev/null 2>&1; then
    echo; ok "服务已就绪"; curl -s http://127.0.0.1:8771/healthz; echo
    echo "  查看容器：   $COMPOSE ps"
    echo "  查看日志：   $COMPOSE logs -f --tail=100 app"
    echo "  进数据库：   docker exec -it htcs-db mysql -uhtcs -p htcs"
    echo
    echo "  ⚠ 从旧版本升级（库里已有数据）时，先跑一次表头字典迁移，否则驾驶舱的"
    echo "    「项目进度 / 项目类型」和登记卡栏位会全空（2026-11-14 起表结构变了）："
    echo "      docker exec htcs-app python scripts/migrate_header_map.py --apply"
    echo
    warn "只绑了 127.0.0.1:8771，公网请走 Caddy（见 反代配置.txt）"
    exit 0
  fi
  sleep 2
done

die "30 秒内未通过健康检查。排查：$COMPOSE logs --tail=100 app ; $COMPOSE ps"
