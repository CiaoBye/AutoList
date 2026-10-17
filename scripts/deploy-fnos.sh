#!/usr/bin/env bash
# AutoList - 飞牛 (fnOS) 局域网本地极速构建与部署脚本
# 作用：跳过 Docker Hub，直接在局域网内同步最新源码至飞牛 NAS 并秒级完成原生打包与重启

set -euo pipefail

# 个人环境（SSH 主机别名、远端路径、访问地址）放在不入库的 scripts/deploy.local.env，或用环境变量传入。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "${SCRIPT_DIR}/deploy.local.env" ] && . "${SCRIPT_DIR}/deploy.local.env"
FNOS_HOST="${FNOS_HOST:?请设置 FNOS_HOST（~/.ssh/config 里的主机别名），可写在 scripts/deploy.local.env}"
REMOTE_SRC="${REMOTE_SRC:?请设置 REMOTE_SRC（NAS 上存放源码的目录）}"
REMOTE_COMPOSE="${REMOTE_COMPOSE:?请设置 REMOTE_COMPOSE（NAS 上 docker-compose.yml 的路径）}"
WEB_URL="${AUTOLIST_WEB_URL:?请设置 AUTOLIST_WEB_URL（如 http://<NAS 地址>:8585）}"
# 飞牛的 Docker 镜像加速源拉取 node:22-* 会返回 401，默认使用 NAS 本地已有的 Node 镜像构建前端。
NODE_IMAGE="${AUTOLIST_NODE_IMAGE:-node:22.16.0-alpine}"

echo "==============================================="
echo " 🚀 AutoList -> 飞牛 (fnOS) 本地极速构建与部署"
echo "==============================================="

# 1. 检查 SSH 连通性
echo "📡 [1/4] 检查飞牛主机连通性 (${FNOS_HOST})..."
if ! ssh -o ConnectTimeout=5 "${FNOS_HOST}" "docker --version >/dev/null 2>&1"; then
  echo "❌ 无法通过 SSH 连接到 ${FNOS_HOST} 或当前用户无 Docker 权限！"
  echo "请确认 ~/.ssh/config 中已配置 host ${FNOS_HOST}，且账号已在 docker 组。"
  exit 1
fi

# 2. 局域网增量同步源码
echo "📦 [2/4] 正在局域网增量同步代码到飞牛 (${REMOTE_SRC})..."
ssh "${FNOS_HOST}" "mkdir -p ${REMOTE_SRC}"
rsync -az --delete \
  --exclude='.git' \
  --exclude='node_modules' \
  --exclude='app/static/ui' \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.DS_Store' \
  --exclude='.scratch' \
  --exclude='.claude' \
  --exclude='docs' \
  --exclude='scripts/deploy.local.env' \
  --exclude='.pytest_cache' \
  --exclude='data' \
  ./ "${FNOS_HOST}:${REMOTE_SRC}/"

# 2.5 部署前备份数据库：用 SQLite 在线备份接口备份到数据目录，权限 600；备份失败则中止部署。
CONTAINER="${AUTOLIST_CONTAINER:-Autolist}"
if ssh "${FNOS_HOST}" "docker inspect -f '{{.State.Running}}' ${CONTAINER} 2>/dev/null | grep -q true"; then
  echo "💾 部署前备份数据库..."
  BACKUP_NAME=$(ssh "${FNOS_HOST}" "docker exec ${CONTAINER} python -c \"
import sqlite3, time
from app.config import APP_VERSION
name = '/data/playlist-autodown.db.bak-%s-%s' % (APP_VERSION, time.strftime('%Y%m%d-%H%M%S'))
source = sqlite3.connect('/data/playlist-autodown.db')
target = sqlite3.connect(name)
source.backup(target)
target.close()
source.close()
print(name)
\"") || { echo "❌ 数据库备份失败，已中止部署。"; exit 1; }
  ssh "${FNOS_HOST}" "docker exec ${CONTAINER} chmod 600 ${BACKUP_NAME}" || { echo "❌ 备份文件权限设置失败，已中止部署。"; exit 1; }
  echo "   已备份：${BACKUP_NAME}"
  # 只保留最近 3 个备份（按修改时间），更早的删除，免得数据目录越攒越大。
  ssh "${FNOS_HOST}" "docker exec ${CONTAINER} sh -c 'ls -1t /data/playlist-autodown.db.bak-* 2>/dev/null | tail -n +4 | xargs -r rm -f'" || echo "⚠️  清理旧备份失败（不影响部署）。"
else
  echo "⚠️  未找到运行中的 ${CONTAINER} 容器，跳过备份。"
fi

# 3. 飞牛本地 Docker 原生构建
echo "🔨 [3/4] 在飞牛 NAS 上执行 Docker 原生构建 (利用本地缓存)..."
ssh "${FNOS_HOST}" "docker build --build-arg NODE_IMAGE=${NODE_IMAGE} -t autolist:local -t ayuanaa/autolist:latest ${REMOTE_SRC}"

# 4. 平滑重启容器
echo "🔄 [4/4] 正在重启飞牛上的 AutoList 容器..."
ssh "${FNOS_HOST}" "docker compose -f ${REMOTE_COMPOSE} up -d --force-recreate"

# 5. 验证健康状态
echo "🩺 正在验证服务健康状态..."
for i in {1..15}; do
  if curl -fsSL "${WEB_URL}/api/health" -o /tmp/autolist-health.json 2>/dev/null; then
    VERSION=$(python3 -c "import json; print(json.load(open('/tmp/autolist-health.json')).get('version', 'unknown'))")
    echo "✅ 部署成功！AutoList 当前运行版本: v${VERSION}"
    echo "👉 访问地址: ${WEB_URL}"
    break
  fi
  sleep 1
  if [ "$i" -eq 15 ]; then
    echo "⚠️ 容器已启动，但健康检查接口暂未就绪，请稍后访问 ${WEB_URL} 查看日志。"
  fi
done
# 6. 清理被替换下来的 AutoList 悬空镜像：只删 Cmd 含 app.main:app 的（飞牛上还有别的项目的悬空镜像，不能碰）。
CLEANED=$(ssh "${FNOS_HOST}" 'n=0; for id in $(docker images -f dangling=true -q); do c=$(docker image inspect -f "{{.Config.Cmd}}{{.Config.Entrypoint}}" $id 2>/dev/null); case "$c" in *app.main:app*) docker rmi $id >/dev/null 2>&1 && n=$((n+1));; esac; done; echo $n' 2>/dev/null || echo 0)
echo "🧹 已清理 AutoList 悬空镜像 ${CLEANED} 个"
echo "==============================================="
