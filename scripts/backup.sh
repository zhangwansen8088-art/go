#!/usr/bin/env bash
# Dump the PostgreSQL database to a host directory and verify the dump.
#
# Runs against the running compose stack: the postgres container already has
# POSTGRES_USER / POSTGRES_DB in its own environment, so this script never
# reads, echoes or needs a credential on the host.
#
# Configuration (environment wins, then .env, then the default):
#   BACKUP_DIR   host directory for the dumps   (default: <repo>/backups)
#   BACKUP_KEEP  how many dumps to retain       (default: 48)
#
# Exit status is non-zero unless the dump is a real, non-empty pg_dump stream
# that passes `gzip -t`. That verification is the point: a cron job that
# "succeeded" while writing an empty file is worse than no backup.
#
# Usage:  scripts/backup.sh
# Restore: gunzip -c backups/super-agent-<stamp>.sql.gz \
#            | docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Read one assignment from .env without executing it. Last assignment wins;
# a surrounding simple quote pair is stripped. Missing file = empty result.
env_value() {
  local key="$1"
  [ -f "$ROOT/.env" ] || return 0
  sed -n "s/^${key}=//p" "$ROOT/.env" | tail -n 1 \
    | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

[ -n "${BACKUP_DIR:-}" ] || BACKUP_DIR="$(env_value BACKUP_DIR)"
[ -n "${BACKUP_KEEP:-}" ] || BACKUP_KEEP="$(env_value BACKUP_KEEP)"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-48}"

mkdir -p "$BACKUP_DIR"

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$BACKUP_DIR/super-agent-$stamp.sql.gz"
partial="$out.partial"

cleanup_partial() { rm -f -- "$partial"; }
trap cleanup_partial EXIT

# `set -o pipefail` above makes a failed pg_dump fail the whole pipeline
# instead of leaving gzip's valid empty stream behind as a "success".
docker compose exec -T postgres \
  sh -c 'pg_dump --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  | gzip -9 > "$partial"

# 1. The stream must be valid gzip.
gzip -t "$partial"

# 2. It must not be empty, and it must actually start like a pg_dump.
bytes="$(wc -c < "$partial" | tr -d '[:space:]')"
header="$(gzip -dc "$partial" 2>/dev/null | head -n 20 || true)"
case "$header" in
  *"PostgreSQL database dump"*) ;;
  *)
    echo "backup FAILED: dump is empty or not a pg_dump stream ($bytes bytes): $partial" >&2
    exit 1
    ;;
esac
if [ "${bytes:-0}" -lt 200 ]; then
  echo "backup FAILED: dump is only $bytes bytes: $partial" >&2
  exit 1
fi

mv -- "$partial" "$out"
trap - EXIT
echo "backup ok: $out ($bytes bytes)"

# 3. Rotate: keep the newest BACKUP_KEEP dumps.
if [ "$BACKUP_KEEP" -gt 0 ] 2>/dev/null; then
  ls -1t "$BACKUP_DIR"/super-agent-*.sql.gz 2>/dev/null \
    | tail -n "+$((BACKUP_KEEP + 1))" \
    | while IFS= read -r old; do
        rm -f -- "$old"
      done
fi
