# Super-agent V1

Personal super-agent backend: events come in, they are analysed, reply
candidates are generated for human confirmation, memories are proposed for
human review, and a persona is distilled with the `mem-persona` algorithm
layer. See `docs/V1-设计.md` and `docs/plans/`.

- `backend/` — FastAPI app, SQLAlchemy models, Alembic migrations, the
  orchestrator, and the three process entrypoints.
- `frontend/` — static page served same-origin by the API at `/`.
- `docker-compose.yml`, `Caddyfile`, `scripts/backup.sh` — deployment.

## Prerequisites

- Docker with Compose v2 (`docker compose version`) **and the buildx plugin /
  BuildKit** — `docker buildx version` must work. The build resolves the
  mem-persona sibling with `additional_contexts`, which only BuildKit supports;
  a CLI-only or Colima install without the plugin falls back to the classic
  builder and fails with `the classic builder doesn't support additional
  contexts`. One-line fix on macOS/Homebrew:

  ```bash
  brew install docker-buildx && \
    ln -sf /opt/homebrew/bin/docker-buildx ~/.docker/cli-plugins/docker-buildx
  ```

  (or add `/opt/homebrew/lib/docker/cli-plugins` to `cliPluginsExtraDirs` in
  `~/.docker/config.json`).
- **`mem-persona` checked out next to this project.** `backend/pyproject.toml`
  depends on it as an editable path dependency (`../../记忆与人格蒸馏`), so the
  two repositories must sit side by side:

  ```
  01-正式项目/
  ├── super-agent/          # this project
  └── 记忆与人格蒸馏/       # mem-persona
  ```

  The Docker build keeps `super-agent/` as its context and passes the sibling
  as the extra build context `mem_persona` (see `backend/Dockerfile` and
  `docker-compose.yml`). Build fails with a missing-path error if the sibling
  is absent.

## Run

```bash
cp .env.example .env      # fill in CHANGE_ME values
docker compose up -d --build
docker compose ps         # every service should be healthy/running
curl -k https://localhost/health          # SITE_ADDRESS=localhost
curl -k https://localhost/ready           # database reachable
```

The `api` container runs `alembic upgrade head` before starting uvicorn, and
`worker` / `relay` wait for `api` to become healthy, so the schema always
exists before any task is claimed.

Services:

| service | role |
|---|---|
| `caddy` | TLS termination, the only published ports (80/443), reverse-proxies `api:8000` |
| `api` | FastAPI, migrations, static frontend |
| `worker` | `app.worker_main` — claim and run tasks (queue hint, database fallback) |
| `relay` | `app.relay_main` — outbox publish loop + expired-lease reaper loop |
| `postgres` | database, named volume `pgdata` |
| `redis` | queue, AOF persistence, named volume `redisdata` |

The `relay` process owns **two** periodic jobs: outbox delivery and
expired-lease recovery. One process lifetime therefore governs both — a
stalled relay also delays lease recovery. Accepted for V1; it is also what
keeps lease recovery running while Redis is unreachable (the reaper does not
need the queue). Running more than one relay replica is safe for delivery
(`FOR UPDATE SKIP LOCKED`) and for the reaper (a conditional UPDATE).

**TLS:** the API publishes no host port. Exposing it without TLS is a
deliberate non-goal — V1 has no authentication and object ids are enumerable,
so plain HTTP on the internet is never a supported configuration. Caddy
obtains a Let's Encrypt certificate for a real `SITE_ADDRESS`; `localhost`
uses Caddy's internal CA.

**Secrets:** only in `.env` (git-ignored). The compose file passes it via
`env_file`; nothing secret is baked into the image.

**CORS:** off by default. `ALLOWED_ORIGINS` is the opt-in for a separate
static dev server. Never set `*` together with no auth.

## Backup and restore

```bash
scripts/backup.sh
# → backups/super-agent-<UTC stamp>.sql.gz

# cron, hourly at :17 (same convention as the other servers):
17 * * * * cd /path/to/super-agent && BACKUP_DIR=/srv/backups scripts/backup.sh

# restore (nothing exports .env for you — source it first):
set -a; . ./.env; set +a
gunzip -c backups/super-agent-<stamp>.sql.gz \
  | docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"
```

The script dumps from the running `postgres` container to a host path and
verifies the result (`gzip -t`, non-empty, and a real `PostgreSQL database
dump` header); it exits non-zero and deletes the partial file otherwise. It
keeps the newest `BACKUP_KEEP` dumps (default 48). The dump contains
`--clean --if-exists`, so restoring replaces existing objects.

## Tests

```bash
cd backend
uv run pytest -q
```

The suite needs PostgreSQL (a testcontainer by default; set
`TEST_DATABASE_URL` to reuse a database). `TESTCONTAINERS_RYUK_DISABLED=true`
helps on Docker setups whose reaper cannot start.

## Process entrypoints

`app.worker_main` and `app.relay_main` are the production loops around
`worker.process_one` and `relay.run_once`:

- Each iteration gets a fresh, dedicated session — both callees own and commit
  their transaction and refuse a session with one already open.
- **Worker:** uses `RedisQueue` (`REDIS_URL`, list `super-agent:tasks`); a
  message is a hint and the database row is re-claimed under a lease. If Redis
  is unreachable at startup it logs, counts on the database poll, and retries
  the connection every `WORKER_RECONNECT_SECONDS`. Later Redis failures also
  degrade to the poll inside `process_one`.
- **Relay:** probes Redis before each outbox round; while Redis is down it
  leaves outbox rows untouched (so a long outage does not burn each row's
  retry budget and park it) and retries every `RELAY_POLL_INTERVAL_SECONDS`.
  It also runs `reaper.reap_expired` every `RELAY_REAP_INTERVAL_SECONDS`,
  which returns a crashed worker's task to `retrying`.

One worker service is deployed in V1. Design §10 sketches a second consumer
for a `heavy` queue (persona distillation); `RedisQueue` accepts a name but
nothing routes by task type yet, so a second service would only drain an
always-empty list.

## Known limitations (V1)

- **No authentication.** Every request states its own `user_id`; ids are
  enumerable. The API must stay behind TLS and must not be opened to the
  public internet as-is. `ALLOWED_ORIGINS` is off by default for the same
  reason.
- **User and data-source creation is open.** `POST /api/users` (`{email}`) and
  `POST /api/data-sources` (`{user_id, kind, label}`) exist so a fresh
  deployment can bootstrap. They are unauthenticated by design, like the rest
  of V1, and must not be exposed to the public internet as-is.
- **`/api/usage` failure counters are process-local.** Usage *recording*
  happens in the worker process; the endpoint is served by the api process, so
  the failure counters read 0 in the standard split-process deployment. The
  ERROR/WARNING log lines are the authoritative signal.
- The static mount serves every file in `frontend/` — keep only public assets
  there.

`POST /api/feedback` enqueues the `memory_proposal` task in the same
transaction as the feedback row, so the proposal stage runs from the normal
chain. The workflow only writes `memory_proposals`; approving a proposal via
`POST /api/memories/proposals/{id}/review` is still the only way a `memories`
row is created.
