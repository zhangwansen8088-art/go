#!/bin/bash
# 恢复演练：把最新备份还原到临时库，校验行数与迁移版本，然后删掉临时库。
# 生产库只读不写；失败返回非 0，并用 Telegram 报一声（与巡检同一 chat）。
# 安装：/home/ubuntu/super-agent-restore-drill.sh，建议每月 1 日跑一次。
set -u

COMPOSE=/opt/super-agent/docker-compose.deploy.yml
ENV_FILE=/opt/super-agent/.env
BACKUP_DIR=/home/ubuntu/super-agent-backups
LOG=/home/ubuntu/super-agent-restore-drill.log
CHAT_ID="${DRILL_CHAT_ID:-6291943220}"

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

notify() {
  local token
  token=$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" 2>/dev/null | cut -d= -f2-)
  [ -z "$token" ] && return 0
  curl -s -m 15 -o /dev/null -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${CHAT_ID}" --data-urlencode "text=$1" || true
}

pg_exec() { sudo docker compose -f "$COMPOSE" exec -T postgres "$@"; }

fail() {
  log "FAIL $1"
  notify "⚠️ 恢复演练失败：$1"
  exit 1
}

newest=$(ls -1t "$BACKUP_DIR"/super-agent-*.sql.gz 2>/dev/null | head -1)
[ -z "$newest" ] && fail "找不到任何备份文件"

DB="drill_$(date +%Y%m%d%H%M%S)"
cleanup() { pg_exec dropdb -U super_agent --if-exists "$DB" >/dev/null 2>&1 || true; }
trap cleanup EXIT

pg_exec createdb -U super_agent "$DB" >/dev/null 2>&1 || fail "建临时库 $DB 失败"

gunzip -c "$newest" | pg_exec psql -U super_agent -d "$DB" -q -v ON_ERROR_STOP=1 >/dev/null 2>&1 \
  || fail "还原 $(basename "$newest") 出错"

users=$(pg_exec psql -U super_agent -d "$DB" -tAc "SELECT count(*) FROM users;" | tr -d '[:space:]')
events=$(pg_exec psql -U super_agent -d "$DB" -tAc "SELECT count(*) FROM events;" | tr -d '[:space:]')
migrations=$(pg_exec psql -U super_agent -d "$DB" -tAc "SELECT version_num FROM alembic_version;" | tr -d '[:space:]')

[ -n "$users" ] && [ "$users" -ge 1 ] 2>/dev/null || fail "还原后 users=$users，不像一份可用备份"
[ -n "$migrations" ] || fail "还原后没有 alembic_version"

size=$(du -h "$newest" | cut -f1)
log "OK $(basename "$newest") size=$size users=$users events=$events alembic=$migrations"
notify "✅ 恢复演练通过：$(basename "$newest")（$size）→ users=$users / events=$events / 迁移 $migrations，临时库已删除。"
