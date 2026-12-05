#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
[ -f "${SCRIPT_DIR}/deploy.local.env" ] && . "${SCRIPT_DIR}/deploy.local.env"
NAS_HOST="${FNOS_HOST:?请设置 FNOS_HOST（可写在 scripts/deploy.local.env）}"
SYNC_TARGET="${REMOTE_SRC:?请设置 REMOTE_SRC（NAS 上源码目录）}"
COMPOSE_FILE="${REMOTE_COMPOSE:?请设置 REMOTE_COMPOSE（NAS 上 docker-compose.yml）}"
NAS_DIR="$(dirname "$COMPOSE_FILE")"
IMAGE_NAME="ayuanaa/autolist:latest"
CONTAINER_NAME="${AUTOLIST_CONTAINER:-Autolist}"
BUILD_MODE="docker_build"
COMPOSE_UP_ARGS=(--force-recreate)
DOCKER_BUILD_ARGS=(--build-arg "NODE_IMAGE=${AUTOLIST_NODE_IMAGE:-node:22-alpine}")
EXPECTED_VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "${PROJECT_DIR}/app/config.py" | head -n 1)"
HEALTH_URL="${AUTOLIST_WEB_URL:?请设置 AUTOLIST_WEB_URL}/api/health"
HEALTH_FROM_LOCAL=1
HEALTH_JSON_KEY="version"
DANGLING_CMD_MATCH="app.main:app"
EXTRA_EXCLUDES=('node_modules/' 'app/static/ui/' '.scratch/' '.claude/' 'docs/' 'scripts/deploy.local.env' '*.db' '*.db-*' 'logs/')

nas_pre_build_hook() {
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$NAS_HOST" "docker inspect -f '{{.State.Running}}' '$CONTAINER_NAME' 2>/dev/null | grep -q true" || return 0
  local bak
  bak="$(ssh -o ConnectTimeout=8 -o BatchMode=yes "$NAS_HOST" "docker exec '$CONTAINER_NAME' python -c \"import os, sqlite3, time; from app.config import APP_VERSION; name = '/data/playlist-autodown.db.bak-%s-%s' % (APP_VERSION, time.strftime('%Y%m%d-%H%M%S')); s = sqlite3.connect('/data/playlist-autodown.db'); t = sqlite3.connect(name); s.backup(t); t.close(); s.close(); os.chmod(name, 0o600); print(name)\"")" || { echo "❌ 数据库备份失败，中止部署。" >&2; return 1; }
  ssh -o ConnectTimeout=8 -o BatchMode=yes "$NAS_HOST" "docker exec '$CONTAINER_NAME' sh -c 'ls -1t /data/playlist-autodown.db.bak-* 2>/dev/null | tail -n +4 | xargs -r rm -f'" || echo "⚠️  清理旧备份失败（不影响部署）。"
  echo "  已备份: ${bak}"
}

source "${HOME}/Documents/Vibe/Ayuan/scripts/deploy-nas-common.sh"
nas_deploy_main "$@"
