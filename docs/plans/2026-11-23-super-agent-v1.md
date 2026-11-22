# Super-agent V1 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付文字闭环 + 人格蒸馏的 V1：导入 → 事件分析 → 生成候选 → 人工确认 → 反馈，回复带上蒸馏出的人格特征。

**Architecture:** FastAPI 单体 + Celery Worker + Redis 队列 + PostgreSQL。任务状态以数据库为唯一真相，通过 outbox 保证"有任务必有投递"，通过幂等键和条件更新防止重复处理。人格蒸馏复用 mem-persona 的算法函数。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy 2.x、Alembic、Celery 5、Redis 7、PostgreSQL 16、pytest

**Spec:** [docs/V1-设计.md](../V1-设计.md)

## Global Constraints

- 所有表必须有 `created_at`；软删除用 `deleted_at`，不用物理删除。
- 任务状态只能通过 `claim → 执行 → 终态` 转换，禁止从终态回退（除管理员手动干预）。
- 所有 `/api/*` 查询必须带 `user_id` 过滤。
- 模型调用只能经 `app/model_gateway.py`，禁止在业务代码里直接 import httpx 调模型。
- 每次模型调用必须记录 `provider`、`model`、`input_tokens`、`output_tokens`。
- 429 不消耗 `attempts`，单独记 `rate_limited_until`。
- 幂等键构造规则集中在 `app/tasks/idempotency.py`，不许散落在调用点。
- 前端不注入任何密钥或内部服务地址。
- 提交信息使用 `feat:` / `fix:` / `test:` / `chore:` 前缀。

## Review Focus

设计文档隐含、但任何任务的单测都不会覆盖的五类情况：

1. **两个 Worker 同时领到同一任务** —— 必须只有一个执行，另一个放弃；重复执行会产生重复模型调用和重复写库。
2. **Redis 不可用时导入** —— 事件和任务应已入库，Relay 恢复后继续投递；不能丢事件，也不能让 API 500。
3. **蒸馏跑在长事务里** —— 13 分钟的任务如果持有数据库锁，其他操作会全部阻塞。
4. **人格块超长挤掉用户消息** —— 2000 字符上限必须真的生效，否则当前消息会被模型忽略。
5. **事件被删除后仍被检索到** —— 软删除的事件不能进入蒸馏材料池，也不能出现在回复上下文里。

---

## 文件结构

```
backend/
├── alembic/versions/
├── app/
│   ├── main.py                 # FastAPI 装配
│   ├── config.py               # 环境变量读取
│   ├── db.py                   # 引擎与 session
│   ├── models/                 # SQLAlchemy 模型
│   │   ├── base.py
│   │   ├── user.py
│   │   ├── event.py
│   │   ├── task.py
│   │   ├── analysis.py
│   │   ├── reply.py
│   │   ├── memory.py
│   │   └── persona.py
│   ├── api/
│   │   ├── events.py
│   │   ├── replies.py
│   │   ├── feedback.py
│   │   ├── memories.py
│   │   ├── persona.py
│   │   └── usage.py
│   ├── tasks/
│   │   ├── idempotency.py      # 幂等键构造
│   │   ├── create.py           # 原子创建任务 + outbox
│   │   ├── claim.py            # 条件更新抢占
│   │   ├── finish.py           # 终态写入
│   │   └── reaper.py           # lease 回收
│   ├── relay.py                # outbox → Redis
│   ├── worker.py               # Celery 任务入口
│   ├── model_gateway.py        # 统一模型调用
│   ├── super_agent/
│   │   ├── orchestrator.py
│   │   ├── policies.py
│   │   └── workflows/
│   │       ├── analyze_event.py
│   │       ├── generate_reply.py
│   │       └── distill_persona.py
│   └── imports/
│       └── text_export.py      # 文件解析 → events
└── tests/
```

---

### Task 1: 骨架与数据库迁移

**Files:**
- Create: `backend/pyproject.toml`, `backend/app/main.py`, `backend/app/config.py`, `backend/app/db.py`, `backend/app/models/base.py`, `backend/alembic.ini`, `backend/alembic/env.py`
- Create: `backend/alembic/versions/0001_users_sources_events.py`
- Test: `backend/tests/test_migrations.py`

**Interfaces:**
- Produces: `config.settings`（`DATABASE_URL`、`REDIS_URL`、`MODEL_BASE_URL`、`MODEL_NAME`、`MODEL_API_KEY`）、`db.engine`、`db.SessionLocal`、`app.main.create_app() -> FastAPI`
- Produces 表：`users`、`data_sources`、`events`（字段见设计文档 §5.1）

- [ ] **Step 1: 写失败的测试** `backend/tests/test_migrations.py`

```python
def test_migrations_create_core_tables(alembic_runner):
    alembic_runner.upgrade("head")
    tables = inspect_tables()
    assert {"users", "data_sources", "events"} <= tables

def test_events_unique_on_source_and_external_id(alembic_runner, session):
    alembic_runner.upgrade("head")
    ...  # 插入两条同 (source_id, external_id) → 第二次抛 IntegrityError
```

- [ ] **Step 2: 运行确认失败** — `cd backend && pytest tests/test_migrations.py -q`，期望 `ModuleNotFoundError`

- [ ] **Step 3: 实现骨架**

`config.py` 用 `pydantic-settings` 读环境变量，缺 `DATABASE_URL` 时启动即失败（不要默认指向 sqlite，避免生产误连）。

`db.py` 建 `engine = create_engine(settings.database_url, pool_pre_ping=True)`，`SessionLocal = sessionmaker(bind=engine)`。

`main.create_app()` 挂 `/health` 返回 `{"status":"ok"}`，`/ready` 检查数据库连通（`SELECT 1`）。

Alembic 的 `env.py` 从 `app.config` 读 URL，不写死在 ini 里。

- [ ] **Step 4: 运行确认通过** — `pytest tests/test_migrations.py -q` 全 PASS；`curl localhost:8000/health` 返回 ok

- [ ] **Step 5: 提交**

```bash
git add backend && git commit -m "feat: backend skeleton with alembic migrations"
```

---

### Task 2: 文件导入

**Files:**
- Create: `backend/app/imports/text_export.py`, `backend/app/api/events.py`（仅 import 接口）
- Test: `backend/tests/test_import.py`

**Interfaces:**
- Consumes: `db.SessionLocal`、`models.event.Event`
- Produces: `text_export.parse_text(content: str, source_id: int) -> list[ParsedEvent]`，`ParsedEvent(external_id, happened_at, sender, content)`
- Produces: `POST /api/events/import` 返回 `{imported: int, skipped: int}`

- [ ] **Step 1: 写失败的测试**

```python
def test_reimport_same_file_is_idempotent(client, source):
    body = "[2024-01-01 10:00] 张三: 你好\n"
    first = client.post("/api/events/import", files={"file": body}, data={"source_id": source.id})
    second = client.post("/api/events/import", files={"file": body}, data={"source_id": source.id})
    assert first.json()["imported"] == 1
    assert second.json()["imported"] == 0
    assert second.json()["skipped"] == 1

def test_oversize_file_is_rejected(client, source):
    big = "x" * (6 * 1024 * 1024)
    resp = client.post("/api/events/import", files={"file": big}, data={"source_id": source.id})
    assert resp.status_code == 413

def test_revoked_source_rejects_import(client, revoked_source):
    resp = client.post("/api/events/import", ...)
    assert resp.status_code == 403
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

支持两种格式（与 mem-persona 一致）：
- 微信风格 txt：`YYYY-MM-DD HH:MM:SS 昵称` 开头，其后为正文
- 通用 txt：`[YYYY-MM-DD HH:MM] 昵称: 正文`

`external_id` 的构造：`sha256(f"{happened_at.isoformat()}|{sender}|{content}")[:32]`。这是导入幂等的依据。

导入时**不创建任务**——Task 3 才接上任务创建。这一步只保证事件入库正确。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: text export import with idempotent dedupe"`

---

### Task 3: 任务创建与幂等键

**Files:**
- Create: `backend/app/models/task.py`, `backend/app/tasks/idempotency.py`, `backend/app/tasks/create.py`
- Create: `backend/alembic/versions/0002_tasks_outbox.py`
- Modify: `backend/app/api/events.py`（导入后创建分析任务）
- Test: `backend/tests/test_task_create.py`

**Interfaces:**
- Produces: `idempotency.event_analysis(event_id, pipeline_version) -> str`、`idempotency.reply_generation(event_id, request_id) -> str`、`idempotency.persona_distill(user_id, material_fingerprint) -> str`
- Produces: `create.create_task(session, task_type, key, payload) -> Task`（已存在则返回旧任务，不抛错）
- Produces 表：`tasks`、`outbox`

- [ ] **Step 1: 写失败的测试**

```python
def test_same_key_returns_existing_task(session):
    a = create.create_task(session, "event_analysis", "k1", {})
    b = create.create_task(session, "event_analysis", "k1", {})
    assert a.id == b.id
    assert session.query(Task).count() == 1

def test_task_creation_also_writes_outbox(session):
    task = create.create_task(session, "event_analysis", "k2", {})
    row = session.query(Outbox).one()
    assert row.task_id == task.id
    assert row.sent_at is None

def test_idempotency_key_shapes():
    assert idempotency.event_analysis(7, "v1.0.0") == "event-analysis:7:v1.0.0"
    assert idempotency.reply_generation(7, "req-1") == "reply-generation:7:req-1"

def test_import_creates_analysis_task(client, source):
    client.post("/api/events/import", ...)
    assert session.query(Task).filter_by(task_type="event_analysis").count() == 1
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

`create_task` 在单事务里：

```python
with session.begin():
    task = Task(...)
    session.add(task)
    try:
        session.flush()
    except IntegrityError:          # idempotency_key 冲突
        session.rollback()
        return session.query(Task).filter_by(idempotency_key=key).one()
    session.add(Outbox(task_id=task.id))
return task
```

注意：`uidx_tasks_idempotency_key` 必须是唯一索引，这是整个防重复机制的地基。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: atomic task creation with idempotency keys"`

---

### Task 4: Outbox Relay

**Files:**
- Create: `backend/app/relay.py`
- Test: `backend/tests/test_relay.py`

**Interfaces:**
- Produces: `relay.run_once(session, queue) -> int`（返回投递条数）
- Consumes: `outbox` 表、Redis 列表

- [ ] **Step 1: 写失败的测试**

```python
def test_relay_publishes_and_marks_sent(session, fake_queue):
    task = create.create_task(session, "event_analysis", "k", {})
    assert relay.run_once(session, fake_queue) == 1
    assert fake_queue.published == [task.id]
    assert session.query(Outbox).one().sent_at is not None

def test_relay_survives_queue_failure(session, failing_queue):
    create.create_task(session, "event_analysis", "k", {})
    assert relay.run_once(session, failing_queue) == 0
    row = session.query(Outbox).one()
    assert row.sent_at is None
    assert row.attempts == 1
    assert row.last_error

def test_relay_stops_retrying_after_ten(session, failing_queue):
    ...  # attempts 到 10 后 run_once 返回 0 且不再尝试
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

用 `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 100`。投递失败时 `attempts += 1`，达到 10 停止并打警告日志（设计文档 §6.3）。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: outbox relay with bounded retries"`

---

### Task 5: Worker、claim 与 lease 回收

**Files:**
- Create: `backend/app/tasks/claim.py`, `backend/app/tasks/finish.py`, `backend/app/tasks/reaper.py`, `backend/app/worker.py`
- Test: `backend/tests/test_claim.py`, `backend/tests/test_reaper.py`

**Interfaces:**
- Produces: `claim.claim_next(session, worker_id, lease_seconds=300) -> Task | None`
- Produces: `finish.succeed(session, task, result_ref)`、`finish.fail(session, task, error, retryable: bool)`
- Produces: `reaper.reap_expired(session) -> int`

- [ ] **Step 1: 写失败的测试（含 Review Focus 1）**

```python
def test_two_workers_claim_different_tasks(session):
    create.create_task(session, "event_analysis", "k1", {})
    a = claim.claim_next(session, "w1")
    b = claim.claim_next(session, "w2")
    assert a is not None
    assert b is None            # 只有一个任务，第二个领不到

def test_claimed_task_invisible_to_others(session):
    create.create_task(session, "event_analysis", "k1", {})
    claim.claim_next(session, "w1")
    assert claim.claim_next(session, "w2") is None

def test_expired_lease_returns_task_to_queue(session):
    task = create.create_task(session, "event_analysis", "k1", {})
    claimed = claim.claim_next(session, "w1")
    claimed.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    session.commit()
    assert reaper.reap_expired(session) == 1
    assert claim.claim_next(session, "w2") is not None

def test_reaper_fails_task_after_max_attempts(session):
    task = create.create_task(session, "event_analysis", "k1", {})
    task.max_attempts = 1
    task.attempts = 1
    task.status = "processing"
    task.lease_until = past()
    reaper.reap_expired(session)
    assert task.status == "failed"
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

`claim_next` 用设计文档 §6.4 的条件更新 SQL。关键点：`WHERE status IN ('queued','retrying') AND (lease_until IS NULL OR lease_until < now())`，配合 `FOR UPDATE SKIP LOCKED`。返回 `rowcount == 0` 时为 `None`。

`finish.fail` 里判断：`attempts >= max_attempts` → `failed`，否则 `retrying`。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: atomic claim, finish and lease reaper"`

---

### Task 6: 模型网关

**Files:**
- Create: `backend/app/model_gateway.py`
- Test: `backend/tests/test_model_gateway.py`

**Interfaces:**
- Produces: `model_gateway.generate(system: str, user: str) -> ModelResult`，`ModelResult(content, provider, model, input_tokens, output_tokens)`
- Produces: `model_gateway.RateLimited` 异常（携带 `retry_after: float`）
- Produces: `model_gateway.EmptyCompletion` 异常（模型返回空内容）

- [ ] **Step 1: 写失败的测试**

```python
def test_returns_usage_counts(gateway_with_fake_http):
    result = gateway.generate("sys", "user")
    assert result.input_tokens > 0
    assert result.output_tokens > 0

def test_429_raises_rate_limited_with_retry_after(gateway_returning_429):
    with pytest.raises(model_gateway.RateLimited) as e:
        gateway.generate("s", "u")
    assert e.value.retry_after == 60

def test_empty_content_raises(gateway_returning_empty):
    with pytest.raises(model_gateway.EmptyCompletion):
        gateway.generate("s", "u")

def test_never_logs_api_key(gateway_with_fake_http, caplog):
    gateway.generate("s", "u")
    assert "sk-" not in caplog.text
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

httpx 调用 OpenAI 兼容接口。必须设 `max_tokens`（mem-persona 的教训：不设会被截断）。429 读 `Retry-After` 头，缺省 60 秒。

**空内容必须当错误处理**：思考模型在 OpenAI 兼容层可能返回空 `content`（mem-persona 真跑踩过）。返回空字符串时抛 `model_gateway.EmptyCompletion`，由工作流决定重试还是失败，不能把空内容当成功写库。

日志只记 provider/model/tokens/耗时，不记正文与密钥。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: model gateway with usage accounting"`

---

### Task 7: 事件分析工作流

**Files:**
- Create: `backend/app/super_agent/orchestrator.py`, `backend/app/super_agent/workflows/analyze_event.py`
- Modify: `backend/app/worker.py`（接上真实任务执行）
- Test: `backend/tests/test_analyze_event.py`

**Interfaces:**
- Consumes: `claim`、`finish`、`model_gateway`
- Produces: `orchestrator.run(session, task) -> Result`，按 `task.task_type` 分派
- Produces: 写入 `event_analysis`，更新 `events.status`

- [ ] **Step 1: 写失败的测试**

```python
def test_analysis_sets_event_ready(session, fake_gateway):
    event = make_event(status="received")
    task = create.create_task(session, "event_analysis", idempotency.event_analysis(event.id, "v1"), {"event_id": event.id})
    orchestrator.run(session, task)
    assert session.query(Event).get(event.id).status == "ready"
    assert session.query(EventAnalysis).count() == 1

def test_analysis_failure_marks_event_failed(session, failing_gateway):
    ...  # 重试用尽后 events.status == 'analysis_failed'

def test_retry_does_not_reanalyze(session, fake_gateway):
    """Review Focus 1 的延伸：重复投递不产生第二份分析"""
    ...  # 手动把同一任务投两次，event_analysis 只有一行
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

编排模块保持纯函数风格：接收 session 和 task，返回结果对象，不自己提交事务。

写 `event_analysis` 时用 `ON CONFLICT (event_id, pipeline_version) DO NOTHING` 兜底。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: event analysis workflow"`

---

### Task 8: 候选生成与反馈

**Files:**
- Create: `backend/app/super_agent/workflows/generate_reply.py`, `backend/app/api/replies.py`, `backend/app/api/feedback.py`
- Create: `backend/alembic/versions/0003_replies_feedback.py`
- Test: `backend/tests/test_generate_reply.py`

**Interfaces:**
- Produces: `POST /api/events/{id}/replies` → `{request_id, task_id}`
- Produces: `GET /api/events/{id}/replies` → 候选列表
- Produces: `POST /api/feedback` → 记录 `accepted|edited|rejected|regenerated`

- [ ] **Step 1: 写失败的测试**

```python
def test_new_request_id_allows_regeneration(client, ready_event):
    first = client.post(f"/api/events/{ready_event.id}/replies").json()
    second = client.post(f"/api/events/{ready_event.id}/replies").json()
    assert first["request_id"] != second["request_id"]

def test_duplicate_candidate_content_does_not_fail_batch(session, gateway_returning_duplicates):
    """模型返回两条相同内容时不整批失败"""
    ...

def test_feedback_records_edit_content(client, candidate):
    client.post("/api/feedback", json={"candidate_id": candidate.id, "action": "edited", "final_content": "改过的"})
    assert session.query(ReplyFeedback).one().final_content == "改过的"
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

`request_id` 由服务端 `uuid4()` 生成并返回（设计文档 §8 约定 1）。

写候选用 `ON CONFLICT DO NOTHING` 配 `uq_candidates_content`。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: reply generation and feedback"`

---

### Task 9: 记忆候选与审核

**Files:**
- Create: `backend/app/api/memories.py`, `backend/app/super_agent/workflows/propose_memory.py`
- Create: `backend/alembic/versions/0004_memories.py`
- Test: `backend/tests/test_memories.py`

**Interfaces:**
- Produces: `GET /api/memories/proposals`、`POST /api/memories/proposals/{id}/review`
- 约束：拒绝过的同一内容可再次提出（部分唯一索引只作用于 `pending`）

- [ ] **Step 1: 写失败的测试**

```python
def test_rejected_proposal_can_be_proposed_again(session):
    p1 = make_proposal("爱吃甜", status="rejected")
    p2 = make_proposal("爱吃甜", status="pending")   # 不应抛 IntegrityError
    assert p2.id != p1.id

def test_two_pending_identical_proposals_conflict(session):
    make_proposal("爱吃甜", status="pending")
    with pytest.raises(IntegrityError):
        make_proposal("爱吃甜", status="pending")

def test_approval_creates_memory_not_automatic(session):
    p = make_proposal("爱吃甜", status="pending")
    review_approve(p.id)
    assert session.query(Memory).count() == 1
    assert p.status == "approved"
```

- [ ] **Step 2–4:** 运行失败 → 实现 → 运行通过

- [ ] **Step 5: 提交** — `git commit -m "feat: memory proposals with review"`

---

### Task 10: 人格表与蒸馏工作流

**Files:**
- Create: `backend/alembic/versions/0005_persona.py`
- Create: `backend/app/super_agent/workflows/distill_persona.py`, `backend/app/api/persona.py`
- Create: `backend/app/persona_store.py`（替代 mem-persona 的 persist）
- Test: `backend/tests/test_distill_persona.py`

**Interfaces:**
- Consumes: `mem.persona.extract`、`mem.persona.validate`、`mem.persona.merge`
- Produces: `persona_store.build_resolver(events) -> Callable[[str], int | None]`（mem-persona 的 `resolve.for_person` 依赖 SQLite，这里重写）
- Produces: `POST /api/persona/distill`、`GET /api/persona/versions`、`POST /api/persona/versions/{id}/activate`

- [ ] **Step 1: 写失败的测试（含 Review Focus 3、5）**

```python
def test_distill_creates_version_with_claims(session, fake_gateway, ready_events):
    version = run_distill(session, user_id=1, gateway=fake_gateway)
    assert version.status == "ready"
    assert session.query(PersonaClaim).filter_by(version_id=version.id).count() > 0

def test_claim_requires_evidence(session):
    """没有事件的结论不入库"""
    ...

def test_deleted_events_excluded_from_material(session):
    """Review Focus 5"""
    event = make_event(status="ready", deleted_at=now())
    version = run_distill(session, user_id=1, ...)
    assert version.material_count == 0

def test_distill_does_not_hold_long_transaction(session):
    """Review Focus 3：蒸馏期间其他写入不被阻塞"""
    ...

def test_same_material_fingerprint_returns_existing(session):
    ...  # 连点两次，版本数不变
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

按设计文档 §9.2 的组合方式调用 mem-persona 的算法函数。**注意**：蒸馏开始前取出全部事件到内存，结束前不持有事务——分段提交，避免长时间锁表。

材料指纹：`sha256(",".join(str(e.id) for e in sorted(events)))` 取前 16 位。

- [ ] **Step 4: 运行确认通过**

- [ ] **Step 5: 提交** — `git commit -m "feat: persona distillation into postgres"`

---

### Task 11: 生成时注入人格上下文

**Files:**
- Modify: `backend/app/super_agent/workflows/generate_reply.py`
- Test: `backend/tests/test_persona_context.py`

**Interfaces:**
- Produces: `build_persona_block(session, user_id, budget=2000) -> str`

- [ ] **Step 1: 写失败的测试（含 Review Focus 4）**

```python
def test_block_never_exceeds_budget(session, active_version):
    block = build_persona_block(session, user_id=1, budget=2000)
    assert len(block) <= 2000

def test_only_interaction_and_personality_included(session, active_version):
    block = build_persona_block(session, user_id=1)
    assert "procedure" not in block
    assert "memory" not in block

def test_no_active_version_returns_empty(session):
    assert build_persona_block(session, user_id=1) == ""

def test_generation_works_without_persona(session, fake_gateway):
    """没有生效版本也能生成"""
    result = run_generate(session, ...)
    assert result.candidates

def test_persona_block_present_when_active(session, fake_gateway, active_version):
    ...  # captured system prompt 含活跃版本的文本
```

- [ ] **Step 2–4:** 运行失败 → 实现 → 运行通过

- [ ] **Step 5: 提交** — `git commit -m "feat: persona context in generation prompt"`

---

### Task 12: 用量统计

**Files:**
- Create: `backend/app/api/usage.py`
- Test: `backend/tests/test_usage.py`

**Interfaces:**
- Produces: `GET /api/usage?from=&to=` → 按天、按 task_type 的调用次数与 token

- [ ] **Step 1: 写失败的测试**

```python
def test_usage_aggregates_by_day_and_type(client, seeded_calls):
    resp = client.get("/api/usage?from=2026-11-01&to=2026-11-30")
    assert resp.json()["total_calls"] == 10
    assert "event_analysis" in resp.json()["by_type"]
```

- [ ] **Step 2–4:** 运行失败 → 实现 → 运行通过

- [ ] **Step 5: 提交** — `git commit -m "feat: usage endpoint"`

---

### Task 13: 前端最小页面

**Files:**
- Create: `frontend/index.html`, `frontend/app.js`, `frontend/style.css`
- Test: 手动验收（见 Step 3）

**Interfaces:**
- Consumes: 全部 `/api/*` 接口

- [ ] **Step 1: 实现三个页面状态**

单页，三个视图：事件列表、事件详情（含候选）、人格版本。

- [ ] **Step 2: 确认无密钥**

`grep -riE 'sk-|api_key|DATABASE_URL' frontend/` 必须无结果。

- [ ] **Step 3: 手动走一遍**

导入 → 看到事件从 received 变 ready → 点生成 → 看到候选 → 确认 → 看到反馈记录。

- [ ] **Step 4: 提交** — `git commit -m "feat: minimal frontend"`

---

### Task 14: 部署

**Files:**
- Create: `docker-compose.yml`, `Caddyfile`, `scripts/backup.sh`, `.env.example`

- [ ] **Step 1: 写 compose**

六个服务：caddy / api / worker / relay / postgres / redis。注意 worker 分两个队列消费者（`default` 和 `heavy`）。

- [ ] **Step 2: 验证 compose 可解析** — `docker compose config` 无报错

- [ ] **Step 3: 验证备份脚本** — `bash -n scripts/backup.sh`；实际跑一次 `pg_dump` 并校验文件非空

- [ ] **Step 4: 提交** — `git commit -m "chore: deployment compose and backup script"`

---

### Task 15: 端到端验收

**Files:**
- Create: `backend/tests/e2e/test_full_chain.py`

- [ ] **Step 1: 写端到端测试**

覆盖设计文档 §11 的 19 条验收，用真实的 Postgres（docker）和假的模型服务。

- [ ] **Step 2: 运行**

```bash
docker compose up -d postgres redis
cd backend && pytest tests/e2e -q
```

- [ ] **Step 3: 逐条核对 19 条验收**，把结果记入 `docs/acceptance.md`

- [ ] **Step 4: 用真模型跑一次**（借用 ollama 或云端 API），确认不是只有假模型能过

- [ ] **Step 5: 提交** — `git commit -m "test: end to end acceptance"`

---

## Self-Review

- **规格覆盖**：设计文档 §5 的 14 张表 → Task 1/3/8/9/10；§6 幂等与 outbox → Task 3/4/5；§7 状态机 → Task 5/7/10；§8 接口 → Task 2/8/9/10/12；§9 编排与人格 → Task 7/10/11；§11 验收 19 条 → Task 15。
- **Review Focus 归属**：并发抢占 → Task 5；Redis 不可用 → Task 4；长事务 → Task 10；人格块超长 → Task 11；软删除事件 → Task 10。
- **类型一致**：`Task`、`Outbox`、`ParsedEvent`、`ModelResult`、`PersonaClaim` 在各任务中同名同义。
- **比例**：本计划 697 行，规格 789 行，主要是测试断言与 SQL，未转录实现体。
