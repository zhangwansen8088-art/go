#!/bin/bash
# super-agent 备份：数据库 pg_dump + 每小时异地同步到 43.128.56.51
# 源：Docker 卷 super-agent_pgdata（通过 compose 里的 postgres 容器导出，不需要停服）
# 本机保留 48 份；异地目录同名
set -u

BACKUP_DIR=/home/ubuntu/super-agent-backups
OFFSITE=ubuntu@43.128.56.51:/home/ubuntu/super-agent-backups/
LOG=/home/ubuntu/super-agent-backup.log
KEEP=48
STAMP=$(date "+%F %T")
TS=$(date +%Y%m%d-%H%M%S)

mkdir -p "$BACKUP_DIR"

# pg_dump 跑在容器里，写到宿主的备份目录（-T 保证管道干净）
if sudo docker compose -f /opt/super-agent/docker-compose.deploy.yml exec -T postgres \
      pg_dump -U super_agent -d super_agent --no-owner --clean --if-exists \
      | gzip > "$BACKUP_DIR/super-agent-$TS.sql.gz" \
   && [ -s "$BACKUP_DIR/super-agent-$TS.sql.gz" ]; then
  echo "[$STAMP] OK dump $(du -h "$BACKUP_DIR/super-agent-$TS.sql.gz" | cut -f1)" >> "$LOG"
else
  echo "[$STAMP] FAIL pg_dump 失败，退出码 $?" >> "$LOG"
  rm -f "$BACKUP_DIR/super-agent-$TS.sql.gz"
  exit 1
fi

# 本机轮转：只留最近 $KEEP 份
ls -1t "$BACKUP_DIR"/super-agent-*.sql.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f

# 异地同步（--delete 让远端与本机一致，也就是跟着轮转）
if rsync -az --delete --timeout=120 \
      -e "ssh -i /home/ubuntu/.ssh/backup_key -o BatchMode=yes -o ConnectTimeout=10" \
      "$BACKUP_DIR/" "$OFFSITE" >> "$LOG" 2>&1; then
  echo "[$STAMP] OK 异地同步完成" >> "$LOG"
else
  echo "[$STAMP] FAIL 异地同步失败，退出码 $?" >> "$LOG"
  exit 1
fi