#!/usr/bin/env bash
# 合同催收管理系统 —— 云服务器端升级脚本（由 Gitea Actions 通过 ssh 管道执行）
#
# 用法（在服务器上，root）：
#   sudo bash -s -- 1.2.210                     # 自动找包
#   sudo bash -s -- 1.2.210 /path/xxx-deploy.tar  # 指定包
#   自动找包顺序：/opt/apps/htcs/releases → 当前目录 → /home/*/version/<版本>/
#
# 只做六件事，且**不覆盖服务器上的 docker-compose.yml 与 .env**：
#   备份 compose → 解包到临时目录 → docker load → 改 compose 里的 image tag
#   → 只重启 app（db 不动）→ 健康检查；失败时打印回滚命令并退出非 0
#
# 与 deploy.sh 的分工：deploy.sh 用于「新机器首次部署」（会起 db）；
# 本脚本用于「已有环境的版本升级」（绝不碰 db 容器与数据卷）。
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/apps/htcs}"
VER="${1:?用法: sudo bash -s -- <版本号> [发布包路径]}"
BUNDLE="${2:-}"
STAMP="$(date +%Y%m%d-%H%M%S)"

# 找发布包：显式路径 → 惯例目录 → 当前目录 → /home/*/version/<版本>/
if [ -z "$BUNDLE" ]; then
  for f in \
    "$APP_DIR/releases/htcs-${VER}-deploy.tar" \
    "$APP_DIR/releases/htcs-${VER}-deploy.tar.gz" \
    "$PWD/htcs-${VER}-deploy.tar" \
    "$PWD/htcs-${VER}-deploy.tar.gz" \
    "/home/${SUDO_USER:-root}/version/${VER}/htcs-${VER}-deploy.tar" \
    "/home/${SUDO_USER:-root}/version/${VER}/htcs-${VER}-deploy.tar.gz"; do
    if [ -f "$f" ]; then BUNDLE="$(readlink -f "$f")"; break; fi
  done
fi
[ -n "$BUNDLE" ] && [ -f "$BUNDLE" ] || {
  echo "[失败] 找不到发布包 htcs-${VER}-deploy.tar"
  echo "用法: sudo bash -s -- ${VER} /绝对路径/htcs-${VER}-deploy.tar"
  exit 1
}
echo "发布包：$BUNDLE"

cd "$APP_DIR"
[ -f docker-compose.yml ] || { echo "[失败] $APP_DIR 下没有 docker-compose.yml，确认 APP_DIR 是否正确"; exit 1; }
mkdir -p backups releases          # 服务器上可能还没建，缺了 cp/tar 会直接失败

OLD_IMAGE="$(docker inspect htcs-app --format '{{.Config.Image}}' 2>/dev/null || echo '未知')"
echo "当前线上镜像：$OLD_IMAGE → 目标：htcs:${VER}"

echo
echo "──── 1/6 备份 compose ────"
cp -a docker-compose.yml "backups/docker-compose.yml.bak-${STAMP}"
echo "备份：$APP_DIR/backups/docker-compose.yml.bak-${STAMP}"

echo "──── 2/6 解包到临时目录（旧包不删，回滚还要用）────"
STAGE="$APP_DIR/releases/stage-${STAMP}"
mkdir -p "$STAGE"
tar -xf "$BUNDLE" -C "$STAGE"          # -xf 自动识别是否 gzip，裸 tar 与 tar.gz 都吃
IMG="htcs-${VER}.tar"
[ -f "$STAGE/$IMG" ] || IMG="htcs-${VER}.tar.gz"
mv -f "$STAGE/$IMG" "$APP_DIR/"
# 表结构只在首次初始化时用；已有库不动它，缺了才补
if [ ! -f "$APP_DIR/sql/01_schema.sql" ] && [ -f "$STAGE/sql/01_schema.sql" ]; then
  mkdir -p "$APP_DIR/sql"
  cp "$STAGE/sql/01_schema.sql" "$APP_DIR/sql/"
  echo "补齐 sql/01_schema.sql（新库初始化用）"
fi
rm -rf "$STAGE"
echo "镜像包已就位：$APP_DIR/$IMG"

echo "──── 3/6 载入镜像 ────"
docker load -i "$IMG"

echo "──── 4/6 改 compose 的 image tag（正则替换，不依赖行号）────"
# 只用「行内定位 + 直接替换版本串」，不用 \1 反向引用——\1 紧跟数字在部分 sed 上是未定义行为
sed -i -E "/^[[:space:]]*image:.*htcs:/ s#htcs:[0-9][0-9.]*#htcs:${VER}#" docker-compose.yml
grep -n '^[[:space:]]*image:' docker-compose.yml
docker compose -f docker-compose.yml config --quiet && echo "compose 语法 OK"

echo "──── 5/6 只重启 app（db 容器与数据卷不动）────"
APP_IMAGE="htcs:${VER}" docker compose -f docker-compose.yml up -d app

echo "──── 6/6 健康检查（30 × 2s）────"
for _ in $(seq 1 30); do
  BODY="$(curl -fsS -m 3 http://127.0.0.1:8771/healthz 2>/dev/null || true)"
  if printf '%s' "$BODY" | grep -Eq "\"version\":[[:space:]]*\"${VER}\""; then
    echo "$BODY"
    echo
    echo "[成功] 已上线 ${VER}（旧镜像 ${OLD_IMAGE} 仍在本地，可随时回滚）"
    exit 0
  fi
  sleep 2
done

echo
echo "[失败] 30 次探活未见版本 ${VER}，最近 60 行日志："
docker compose -f docker-compose.yml logs --tail=60 app || true
echo
echo "回滚（在 $APP_DIR 执行）："
echo "  cp backups/docker-compose.yml.bak-${STAMP} docker-compose.yml"
echo "  APP_IMAGE=${OLD_IMAGE} docker compose -f docker-compose.yml up -d app"
exit 1
