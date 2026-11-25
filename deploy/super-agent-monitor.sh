#!/bin/bash
# super-agent 巡检：API 存活、容器状态、备份新鲜度（本机+异地）、任务失败率
# 有问题时通过 Telegram 发给主人；同样的告警只发一次，恢复后再发一条。
#
# 安装：/home/ubuntu/super-agent-monitor.sh，cron 每 5 分钟。

set -u

COMPOSE_FILE=/opt/super-agent/docker-compose.deploy.yml
ENV_FILE=/opt/super-agent/.env
BACKUP_DIR=/home/ubuntu/super-agent-backups
STATE_FILE=/home/ubuntu/super-agent-monitor.state
LOG_FILE=/home/ubuntu/super-agent-monitor.log
#: 主人的 Telegram chat id（不是密钥，可覆盖）
CHAT_ID="${MONITOR_CHAT_ID:-6291943220}"
BACKUP_MAX_AGE_MIN="${BACKUP_MAX_AGE_MIN:-90}"
FAILED_TASK_LIMIT="${FAILED_TASK_LIMIT:-3}"
#: 异地副本（备份脚本每小时 rsync 到 bak；它自己失败不会发通知）
OFFSITE_HOST="${BACKUP_OFFSITE:-ubuntu@43.128.56.51}"
OFFSITE_KEY="${BACKUP_OFFSITE_KEY:-/home/ubuntu/.ssh/backup_key}"
OFFSITE_MAX_AGE_MIN="${OFFSITE_MAX_AGE_MIN:-180}"

log() { echo "[$(date '+%F %T')] $*" >> "$LOG_FILE"; }

send_telegram() {
  local text="$1"
  local token
  token=$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" 2>/dev/null | cut -d= -f2-)
  if [ -z "$token" ]; then
    log "no TELEGRAM_BOT_TOKEN; cannot notify: $text"
    return
  fi
  curl -s -m 15 -o /dev/null -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${CHAT_ID}" \
    --data-urlencode "text=${text}" || log "telegram send failed"
}

problems=()

# 1. API 存活
if ! curl -fsS -m 5 http://127.0.0.1:8000/health >/dev/null 2>&1; then
  problems+=("API /health 不通")
fi

# 2. 容器是否都在运行
not_running=$(sudo docker compose -f "$COMPOSE_FILE" ps --format '{{.Name}} {{.State}}' 2>/dev/null \
  | awk '$2 != "running" {printf "%s(%s) ", $1, $2}')
if [ -n "$not_running" ]; then
  problems+=("容器未运行：$not_running")
fi

# 3. 备份是否新鲜（最近一次 dump 的年龄）
newest=$(ls -1t "$BACKUP_DIR"/super-agent-*.sql.gz 2>/dev/null | head -1)
if [ -z "$newest" ]; then
  problems+=("找不到任何备份文件")
else
  age_min=$(( ( $(date +%s) - $(stat -c %Y "$newest") ) / 60 ))
  if [ "$age_min" -gt "$BACKUP_MAX_AGE_MIN" ]; then
    problems+=("最近一次备份在 ${age_min} 分钟前（阈值 ${BACKUP_MAX_AGE_MIN}）")
  fi
fi

# 3b. 异地副本是否新鲜——rsync 失败时本地文件仍新，只有这里能发现
if [ -r "$OFFSITE_KEY" ]; then
  offsite_epoch=$(ssh -i "$OFFSITE_KEY" -o BatchMode=yes -o ConnectTimeout=10 \
    "$OFFSITE_HOST" \
    'f=$(ls -1t /home/ubuntu/super-agent-backups/super-agent-*.sql.gz 2>/dev/null | head -1); [ -n "$f" ] && stat -c %Y "$f"' \
    2>/dev/null)
  if [ -z "$offsite_epoch" ]; then
    problems+=("异地备份不可读（$OFFSITE_HOST）")
  else
    offsite_age_min=$(( ( $(date +%s) - offsite_epoch ) / 60 ))
    if [ "$offsite_age_min" -gt "$OFFSITE_MAX_AGE_MIN" ]; then
      problems+=("异地最新备份在 ${offsite_age_min} 分钟前（阈值 ${OFFSITE_MAX_AGE_MIN}）")
    fi
  fi
fi

# 4. 最近一小时失败任务数
failed=$(sudo docker compose -f "$COMPOSE_FILE" exec -T postgres \
  psql -U super_agent -d super_agent -tAc \
  "SELECT count(*) FROM tasks WHERE status='failed' AND finished_at > now() - interval '1 hour';" 2>/dev/null | tr -d '[:space:]')
if [ -n "$failed" ] && [ "$failed" -ge "$FAILED_TASK_LIMIT" ] 2>/dev/null; then
  problems+=("最近一小时有 ${failed} 个任务失败")
fi

# 告警去重：状态没变就不重复发
if [ ${#problems[@]} -eq 0 ]; then
  if [ -f "$STATE_FILE" ]; then
    send_telegram "✅ super-agent 恢复正常：API、容器、备份、任务都正常。"
    rm -f "$STATE_FILE"
    log "recovered"
  fi
  exit 0
fi

signature=$(printf '%s\n' "${problems[@]}" | sort | tr '\n' '|')
previous=$(cat "$STATE_FILE" 2>/dev/null || true)
if [ "$signature" = "$previous" ]; then
  log "still failing (not re-notified): $signature"
  exit 0
fi

printf '%s' "$signature" > "$STATE_FILE"
message="⚠️ super-agent 异常："
for p in "${problems[@]}"; do message+=$'\n'"· $p"; done
send_telegram "$message"
log "notified: $signature"
