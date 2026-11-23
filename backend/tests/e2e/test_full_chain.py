"""Task 15: end-to-end acceptance against design §11's 19 criteria.

This is the last task and the one that decides whether the earlier claims were
true. Every test here asserts the criterion **as written**; where the system
cannot satisfy it, the test fails rather than being softened. ``docs/acceptance.md``
records the same 19 rows with the test that covers each one.

Infrastructure:

* **Real PostgreSQL** — the same throwaway ``postgres:16-alpine`` testcontainer
  (or ``TEST_DATABASE_URL``) the rest of the suite uses, via ``alembic_runner``.
* **In-process fake model server** — a small HTTP server speaking the
  OpenAI-compatible ``/v1/chat/completions`` shape. The suite deliberately does
  **not** monkeypatch ``model_gateway.generate``: the real gateway, its
  ``max_tokens`` rule, its 429 handling and its usage accounting all run, so a
  bug between the gateway and the workflows would be caught here.
* **Real worker loop body** — ``worker.process_one``, the same code the worker
  process runs. Where a test needs "five minutes later" or "Relay was down"
  inverted, it manipulates the database/queue explicitly and says so.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from app import model_gateway, worker
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.model_call import ModelCall
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaVersion,
)
from app.models.reply_candidate import ReplyCandidate
from app.models.source import DataSource
from app.models.task import Outbox, Task
from app.models.user import User
from app.tasks import create, idempotency, reaper

BACKEND_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"

#: A value that must never leak into a browser asset or a log line.
API_KEY_SENTINEL = "sk-e2e-SECRET-6f1c9d2a"

#: Three messages every chain test can import. Each quote the fake distillation
#: returns is a verbatim substring of one of these lines.
CHAIN_LINES = [
    "[2024-01-01 10:00] 张三: 明天下午三点能见面吗？",
    "[2024-01-01 10:05] 李四: 可以，三点见。",
    "[2024-01-01 10:06] 张三: 这个账要会算，别糊里糊涂。",
    "[2024-01-01 10:07] 李四: 周末我喜欢去爬山，尤其是早上。",
]


def _utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# --------------------------------------------------------------------------
# in-process OpenAI-compatible model server
# --------------------------------------------------------------------------


class FakeModelServer:
    """A tiny HTTP server that answers like an OpenAI chat-completions API.

    Knobs (set per test):

    * ``rate_limit_remaining`` — emit that many 429s before answering;
    * ``fail_analysis`` — 503 for every analysis call (retryable failure);
    * ``fail_distill`` — 503 for every distillation call;
    * ``always_fail`` — 500 for every call.
    """

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.rate_limit_remaining = 0
        self.fail_analysis = False
        self.fail_distill = False
        self.always_fail = False
        #: Seconds to sleep before answering — with a gateway timeout below it,
        #: this is a genuine read timeout, not a 503 pretending to be one.
        self.delay_seconds = 0.0
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(
            ("127.0.0.1", 0), self._make_handler()
        )
        self._server.daemon_threads = True
        self._server.fake = self
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    # -- response logic ----------------------------------------------------

    @staticmethod
    def _messages(request: dict) -> tuple[str, str]:
        system = ""
        user = ""
        for message in request.get("messages") or []:
            if message.get("role") == "system":
                system = message.get("content") or ""
            elif message.get("role") == "user":
                user = message.get("content") or ""
        return system, user

    def classify(self, request: dict) -> str:
        system, user = self._messages(request)
        if system.startswith("You analyze one chat message"):
            return "analysis"
        if system.startswith("You draft replies"):
            return "reply"
        if system.startswith("You maintain long-term memory"):
            return "proposal"
        if "矛盾检测器" in system:
            return "distill_conflicts"
        if "维度：" in user:
            return "distill_dimension"
        return "unknown"

    def answer(self, kind: str, request: dict) -> object:
        system, user = self._messages(request)
        if kind == "analysis":
            return {"summary": "想约明天下午三点见面。", "intent": "约见面"}
        if kind == "reply":
            return ["好的，明天下午三点见。", "三点可以，到时见。"]
        if kind == "proposal":
            event_id = 0
            for line in user.splitlines():
                if line.startswith("event_id:"):
                    try:
                        event_id = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        event_id = 0
            return {
                "memory": "用户习惯用简短的句子确认约见时间。",
                "source_event_ids": [event_id],
            }
        if kind == "distill_conflicts":
            return {"conflicts": []}
        if kind == "distill_dimension":
            if "维度：procedure" in user:
                return {
                    "claims": [
                        {
                            "text": "先定计划再行动",
                            "evidence_level": "impression",
                            "quote": "明天下午三点能见面吗",
                        }
                    ]
                }
            if "维度：interaction" in user:
                return {
                    "claims": [
                        {
                            "text": "说话简短直接",
                            "evidence_level": "impression",
                            "quote": "别糊里糊涂",
                        }
                    ]
                }
            if "维度：memory" in user:
                return {
                    "claims": [
                        {
                            "text": "记得约见面的时间",
                            "evidence_level": "verbatim",
                            "quote": "明天下午三点能见面",
                        }
                    ]
                }
            if "维度：personality" in user:
                return {
                    "claims": [
                        {
                            "text": "重视健康",
                            "evidence_level": "impression",
                            "quote": "周末我喜欢去爬山",
                        }
                    ]
                }
            return {"claims": []}
        return {}

    def respond(self, request: dict):
        kind = self.classify(request)
        with self._lock:
            self.requests.append(
                {"kind": kind, "request": request, "at": time.monotonic()}
            )
            rate_limited = self.rate_limit_remaining > 0
            if rate_limited:
                self.rate_limit_remaining -= 1

        if rate_limited:
            return 429, {"error": {"message": "rate limited"}}, {"Retry-After": "5"}
        if self.always_fail:
            return 503, {"error": {"message": "upstream unavailable"}}, {}
        if kind == "analysis" and self.fail_analysis:
            return 503, {"error": {"message": "upstream unavailable"}}, {}
        if kind.startswith("distill") and self.fail_distill:
            return 503, {"error": {"message": "upstream unavailable"}}, {}

        content = json.dumps(self.answer(kind, request), ensure_ascii=False)
        body = {
            "id": f"chatcmpl-{uuid4().hex}",
            "object": "chat.completion",
            "model": "fake-e2e-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            # Fixed usage so criterion 19 can assert exact totals.
            "usage": {"prompt_tokens": 21, "completion_tokens": 7},
        }
        return 200, body, {}

    def _make_handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # silence the test output
                pass

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                try:
                    request = json.loads(raw)
                except ValueError:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                status, payload, extra = outer.respond(request)
                if outer.delay_seconds:
                    time.sleep(outer.delay_seconds)
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                for name, value in extra.items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    # The client gave up (timeout test); nothing to answer.
                    pass

        return Handler


@pytest.fixture
def model_server():
    server = FakeModelServer()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def gateway_env(model_server, monkeypatch):
    """Point the production gateway at the in-process stub.

    Both the environment and the already-built ``settings`` object are set:
    collection may have imported ``app.config`` before this fixture ran.
    """
    import app.config as config_module
    import app.model_gateway as gateway_module

    monkeypatch.setenv("MODEL_BASE_URL", model_server.base_url)
    monkeypatch.setenv("MODEL_NAME", "fake-e2e-model")
    monkeypatch.setenv("MODEL_API_KEY", API_KEY_SENTINEL)
    monkeypatch.setenv("MEM_LLM_MAX_TOKENS", "8192")

    monkeypatch.setattr(config_module.settings, "model_base_url", model_server.base_url)
    monkeypatch.setattr(config_module.settings, "model_name", "fake-e2e-model")
    monkeypatch.setattr(config_module.settings, "model_api_key", API_KEY_SENTINEL)
    # Force the lazy singleton to be rebuilt against this stub.
    monkeypatch.setattr(gateway_module, "_default_gateway", None)
    yield model_server


@pytest.fixture
def client(gateway_env, alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


# --------------------------------------------------------------------------
# database helpers
# --------------------------------------------------------------------------


def _session():
    from app.db import SessionLocal

    return SessionLocal()


def _seed_user_source(prefix: str = "e2e") -> tuple[int, int]:
    with _session() as session:
        user = User(email=f"{prefix}-{uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="generic_text", label="e2e")
        session.add(source)
        session.flush()
        ids = (user.id, source.id)
        session.commit()
    return ids


def _seed_event(
    user_id: int,
    source_id: int,
    *,
    content: str = "明天下午三点能见面吗？",
    status: str = "ready",
    sender: str = "张三",
) -> int:
    with _session() as session:
        event = Event(
            user_id=user_id,
            source_id=source_id,
            external_id=None,
            happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
            sender=sender,
            content=content,
            status=status,
        )
        session.add(event)
        session.flush()
        event_id = event.id
        session.commit()
    return event_id


def _post_import(client, body: str, source_id: int):
    return client.post(
        "/api/events/import",
        files={"file": body},
        data={"source_id": source_id},
    )


def _run_worker_once(worker_id: str = "e2e-worker") -> bool:
    """One iteration of the real worker loop body, on a dedicated session."""
    with _session() as session:
        return worker.process_one(session, worker_id)


def _drain_worker(limit: int = 50, worker_id: str = "e2e-worker") -> int:
    handled = 0
    for _ in range(limit):
        if not _run_worker_once(worker_id):
            break
        handled += 1
    return handled


def _expire_leases() -> None:
    """Simulate elapsed time for every non-terminal task's lease."""
    with _session() as session:
        session.execute(
            text(
                "UPDATE tasks SET lease_until = now() - interval '1 second' "
                "WHERE status IN ('processing', 'retrying')"
            )
        )
        session.commit()


def _task(task_id: int) -> Task:
    with _session() as session:
        return session.get(Task, task_id)


def _latest_task_id(task_type: str) -> int:
    with _session() as session:
        return session.execute(
            select(Task.id)
            .where(Task.task_type == task_type)
            .order_by(Task.id.desc())
            .limit(1)
        ).scalar_one()


def _requests_of(model_server: FakeModelServer, kind: str) -> list[dict]:
    return [item for item in model_server.requests if item["kind"] == kind]


def _request_system(item: dict) -> str:
    for message in item["request"].get("messages") or []:
        if message.get("role") == "system":
            return message.get("content") or ""
    return ""


class DeliveringQueue:
    """A queue that hands out a fixed list of ids, then times out."""

    def __init__(self, ids: list[int]) -> None:
        self._ids = list(ids)

    def consume(self, timeout_seconds: float) -> int | None:
        return self._ids.pop(0) if self._ids else None


class PublishingQueue:
    """A relay queue that records what was published."""

    def __init__(self) -> None:
        self.published: list[int] = []

    def publish(self, task_id: int) -> None:
        self.published.append(task_id)


# --------------------------------------------------------------------------
# criterion 1 — re-importing the same file creates no duplicate events
# --------------------------------------------------------------------------


def test_criterion_01_reimport_does_not_duplicate_events(client):
    user_id, source_id = _seed_user_source("crit01")
    body = "[2024-01-01 10:00] 张三: 你好\n[2024-01-01 10:01] 李四: 在\n"

    first = _post_import(client, body, source_id)
    second = _post_import(client, body, source_id)
    assert first.status_code == 200
    assert first.json() == {"imported": 2, "skipped": 0}
    assert second.json() == {"imported": 0, "skipped": 2}

    with _session() as session:
        count = session.execute(
            select(func.count()).select_from(Event).where(Event.user_id == user_id)
        ).scalar_one()
    assert count == 2


# --------------------------------------------------------------------------
# criterion 2 — task + delivery are atomic; a relay that starts later drains it
# --------------------------------------------------------------------------


def test_criterion_02_task_and_outbox_commit_atomically_then_relay_delivers(client):
    user_id, source_id = _seed_user_source("crit02")
    body = "[2024-01-01 10:00] 张三: 你好\n"

    # No relay is running: this is "Relay was killed before the import".
    response = _post_import(client, body, source_id)
    assert response.status_code == 200

    with _session() as session:
        task = session.execute(
            select(Task).where(Task.task_type == "event_analysis")
        ).scalar_one()
        outbox = session.execute(
            select(Outbox).where(Outbox.task_id == task.id)
        ).scalar_one()
        # Atomic: both rows exist, and the delivery is still unsent.
        assert task.status == "queued"
        assert outbox.sent_at is None
        task_id = task.id

    # "Restart the Relay": one real relay round publishes the committed row.
    from app import relay

    queue = PublishingQueue()
    with _session() as session:
        published = relay.run_once(session, queue)
    assert published == 1
    assert queue.published == [task_id]

    with _session() as session:
        outbox = session.execute(
            select(Outbox).where(Outbox.task_id == task_id)
        ).scalar_one()
        assert outbox.sent_at is not None

    # The published task is processed normally.
    assert _run_worker_once() is True
    assert _task(task_id).status == "succeeded"


# --------------------------------------------------------------------------
# criterion 3 — duplicate delivery produces one analysis
# --------------------------------------------------------------------------


def test_criterion_03_duplicate_delivery_yields_one_analysis(client):
    user_id, source_id = _seed_user_source("crit03")
    assert _post_import(client, "[2024-01-01 10:00] 张三: 你好\n", source_id).status_code == 200
    task_id = _latest_task_id("event_analysis")

    # Deliver the very same task id twice.
    queue = DeliveringQueue([task_id, task_id])
    with _session() as session:
        first = worker.process_one(session, "dup-worker", queue=queue)
    with _session() as session:
        second = worker.process_one(session, "dup-worker", queue=queue)

    assert first is True
    assert second is False  # already succeeded: not claimable again

    with _session() as session:
        analyses = session.execute(
            select(func.count()).select_from(EventAnalysis)
        ).scalar_one()
    assert analyses == 1


# --------------------------------------------------------------------------
# criterion 4 — pressing generate twice creates two candidate groups
# --------------------------------------------------------------------------


def test_criterion_04_two_generations_create_two_candidate_groups(client):
    user_id, source_id = _seed_user_source("crit04")
    event_id = _seed_event(user_id, source_id, status="ready")

    first = client.post(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    )
    second = client.post(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert first.json()["request_id"] != second.json()["request_id"]

    _drain_worker()

    body = client.get(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    ).json()
    groups = {item["request_id"] for item in body}
    assert len(groups) == 2
    assert all(item["content"] for item in body)


# --------------------------------------------------------------------------
# criterion 5 — a crashed worker's task is recovered by the reaper
# --------------------------------------------------------------------------


def test_criterion_05_expired_lease_returns_task_to_retrying(client):
    user_id, source_id = _seed_user_source("crit05")
    assert _post_import(client, "[2024-01-01 10:00] 张三: 你好\n", source_id).status_code == 200
    task_id = _latest_task_id("event_analysis")

    # Claim it the way a worker does, then "kill -9" it: the row is left
    # processing with a five-minute lease and nobody will finish it.
    from app.tasks import claim

    with _session() as session:
        claimed = claim.claim_next(session, "crashed-worker")
        session.commit()
    assert claimed is not None
    assert _task(task_id).status == "processing"

    # Five minutes later: the lease has expired. The reaper is the recovery.
    _expire_leases()
    with _session() as session:
        reaped = reaper.reap_expired(session)
        session.commit()
    assert reaped >= 1
    assert _task(task_id).status == "retrying"

    # And the task is then processed normally.
    assert _run_worker_once() is True
    assert _task(task_id).status == "succeeded"


# --------------------------------------------------------------------------
# criterion 6 — a task that keeps failing reaches failed after max_attempts
# --------------------------------------------------------------------------


def test_criterion_06_persistent_model_failure_ends_failed(client, model_server):
    user_id, source_id = _seed_user_source("crit06")
    assert _post_import(client, "[2024-01-01 10:00] 张三: 你好\n", source_id).status_code == 200
    task_id = _latest_task_id("event_analysis")

    # A real read timeout: the server stalls longer than the gateway waits.
    # ``httpx.ReadTimeout`` becomes a retryable ``GatewayError``, the same
    # class a hung provider produces in production.
    import app.model_gateway as gateway_module

    gateway_module._default_gateway = model_gateway.Gateway(
        base_url=model_server.base_url,
        model="fake-e2e-model",
        api_key=API_KEY_SENTINEL,
        timeout=0.25,
    )
    model_server.delay_seconds = 1.0

    for _ in range(3):
        _expire_leases()
        assert _run_worker_once() is True

    task = _task(task_id)
    assert task.status == "failed"
    assert task.attempts == task.max_attempts == 3
    assert task.error
    # The failure really was a timeout, not a fabricated status code.
    assert "ReadTimeout" in task.error or "Timeout" in task.error


# --------------------------------------------------------------------------
# criterion 7 — an analysis failure does not hide the event from the list
# --------------------------------------------------------------------------


def test_criterion_07_analysis_failed_event_stays_visible(client, model_server):
    user_id, source_id = _seed_user_source("crit07")
    assert _post_import(client, "[2024-01-01 10:00] 张三: 你好\n", source_id).status_code == 200
    model_server.fail_analysis = True
    for _ in range(3):
        _expire_leases()
        _run_worker_once()

    body = client.get("/api/events", params={"user_id": user_id}).json()
    assert len(body) == 1
    assert body[0]["status"] == "analysis_failed"
    assert body[0]["analysis_status"] == "analysis_failed"
    assert body[0]["content_preview"]


# --------------------------------------------------------------------------
# criterion 8 — feedback proposes a memory but never writes one
# --------------------------------------------------------------------------


def test_criterion_08_feedback_proposes_but_never_writes_a_memory(client):
    user_id, source_id = _seed_user_source("crit08")
    event_id = _seed_event(user_id, source_id, status="ready")
    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    _drain_worker()

    candidates = client.get(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    ).json()
    candidate_id = candidates[0]["id"]

    response = client.post(
        "/api/feedback",
        json={"user_id": user_id, "candidate_id": candidate_id, "action": "accepted"},
    )
    assert response.status_code == 201, response.text

    # The feedback endpoint itself writes no memory and no proposal yet.
    with _session() as session:
        memories_before = session.execute(
            select(func.count()).select_from(Memory)
        ).scalar_one()
        proposals_before = session.execute(
            select(func.count()).select_from(MemoryProposal)
        ).scalar_one()
    assert memories_before == 0
    assert proposals_before == 0

    # The proposal workflow then writes exactly a proposal.
    _drain_worker()
    with _session() as session:
        memories_after = session.execute(
            select(func.count()).select_from(Memory)
        ).scalar_one()
        proposals_after = session.execute(
            select(func.count()).select_from(MemoryProposal)
        ).scalar_one()
    assert memories_after == 0
    assert proposals_after == 1

    pending = client.get(
        "/api/memories/proposals", params={"user_id": user_id}
    ).json()
    assert len(pending) == 1
    assert pending[0]["status"] == "pending"


# --------------------------------------------------------------------------
# criterion 9 — a revoked source refuses new imports
# --------------------------------------------------------------------------


def test_criterion_09_revoked_source_returns_403(client):
    user_id, source_id = _seed_user_source("crit09")

    # V1 has no revoke route yet (design §8 does not list one); revocation is
    # a direct state change on the source row, exactly what the column means.
    with _session() as session:
        source = session.get(DataSource, source_id)
        source.revoked_at = datetime.now(timezone.utc)
        session.commit()

    response = _post_import(client, "[2024-01-01 10:00] 张三: 你好\n", source_id)
    assert response.status_code == 403
    assert "revoked" in response.json()["detail"]

    with _session() as session:
        events = session.execute(
            select(func.count()).select_from(Event).where(Event.user_id == user_id)
        ).scalar_one()
    assert events == 0


# --------------------------------------------------------------------------
# criterion 10 — a reply traces the memory it actually used
# --------------------------------------------------------------------------


def test_criterion_10a_generation_uses_an_approved_memory(client):
    """An approved memory reaches the prompt and is traced on the candidate.

    Design §9.1 lists "（可选）相关记忆" in the generation prompt and §11.10
    requires ``used_memory_ids`` to contain the approved memory. The workflow
    renders the user's approved, non-archived memories (newest first, budgeted)
    and records the ids it actually sent.
    """
    user_id, source_id = _seed_user_source("crit10")
    event_id = _seed_event(user_id, source_id, status="ready")

    with _session() as session:
        proposal = MemoryProposal(
            user_id=user_id,
            content="用户习惯用简短的句子确认约见时间。",
            source_event_ids=[event_id],
            status="pending",
        )
        session.add(proposal)
        session.commit()
        proposal_id = proposal.id

    review = client.post(
        f"/api/memories/proposals/{proposal_id}/review",
        json={"user_id": user_id, "action": "approve"},
    )
    assert review.status_code == 200, review.text
    memory_id = review.json()["memory_id"]
    assert memory_id is not None

    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    _drain_worker()

    with _session() as session:
        rows = session.execute(
            select(ReplyCandidate).where(ReplyCandidate.event_id == event_id)
        ).scalars().all()
    assert rows, "generation produced no candidates"
    assert any(
        memory_id in row.used_memory_ids for row in rows
    ), f"approved memory {memory_id} missing from used_memory_ids"


def test_criterion_10b_no_memory_means_empty_used_memory_ids(client):
    user_id, source_id = _seed_user_source("crit10b")
    event_id = _seed_event(user_id, source_id, status="ready")
    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    _drain_worker()

    with _session() as session:
        rows = session.execute(
            select(ReplyCandidate).where(ReplyCandidate.event_id == event_id)
        ).scalars().all()
    assert rows
    assert all(row.used_memory_ids == [] for row in rows)


# --------------------------------------------------------------------------
# criterion 11 — the model key never reaches the frontend or the logs
# --------------------------------------------------------------------------


class _CollectingHandler(logging.Handler):
    """Collect every record a specific logger emits, regardless of handlers.

    ``caplog`` works through the root logger, but ``alembic/env.py`` calls
    ``logging.config.fileConfig()`` with the default
    ``disable_existing_loggers=True``. That disables ``app.model_gateway`` — the
    one module that holds the key — so ``caplog`` never sees its records and an
    assertion over ``caplog`` alone would pass no matter what that module logs.
    A handler attached directly to the logger, plus re-enabling it, makes the
    assertion able to fail.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_criterion_11_model_key_absent_from_frontend(client, caplog):
    # The key lives only in app.model_gateway, whose logger alembic's
    # fileConfig() disables. Re-enable it and attach a handler directly for the
    # duration of the call, restoring both afterwards.
    gateway_logger = logging.getLogger("app.model_gateway")
    handler = _CollectingHandler()
    was_disabled = gateway_logger.disabled
    was_level = gateway_logger.level
    gateway_logger.disabled = False
    # Effective level is checked before handlers; root is WARNING after
    # fileConfig(), so a successful call's INFO line would be filtered unless
    # the logger itself is lowered too.
    gateway_logger.setLevel(logging.DEBUG)
    gateway_logger.addHandler(handler)
    try:
        # Run one real (stubbed) model call while capturing every log record.
        with caplog.at_level(logging.DEBUG):
            user_id, source_id = _seed_user_source("crit11")
            assert _post_import(
                client, "[2024-01-01 10:00] 张三: 你好\n", source_id
            ).status_code == 200
            _drain_worker()
    finally:
        gateway_logger.removeHandler(handler)
        gateway_logger.disabled = was_disabled
        gateway_logger.setLevel(was_level)

    # A live capture must have seen the gateway's own record; without this the
    # "no key in logs" assertion could be satisfied by an empty capture.
    assert handler.records, (
        "app.model_gateway emitted no records during the call: the log "
        "assertion below would be vacuous"
    )
    log_text = "\n".join(handler.format(record) for record in handler.records)
    assert API_KEY_SENTINEL not in log_text

    frontend_files = [
        path for path in FRONTEND_DIR.rglob("*") if path.is_file()
    ] if FRONTEND_DIR.is_dir() else []
    # The frontend must exist for the criterion to be meaningful.
    assert frontend_files, f"frontend directory missing at {FRONTEND_DIR}"
    for path in frontend_files:
        if path.suffix in {".map", ".png", ".jpg", ".jpeg", ".gif", ".woff", ".woff2"}:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        assert API_KEY_SENTINEL not in content, f"model key leaked into {path}"


# --------------------------------------------------------------------------
# criterion 12 — a distillation produces a traceable ready version
# --------------------------------------------------------------------------


def test_criterion_12_distillation_produces_ready_version_with_evidence(client):
    user_id, source_id = _seed_user_source("crit12")
    for line in CHAIN_LINES[:3]:
        _seed_event(user_id, source_id, content=line.split(": ", 1)[1], status="ready")

    response = client.post("/api/persona/distill", json={"user_id": user_id})
    assert response.status_code == 202, response.text
    _drain_worker()

    versions = client.get("/api/persona/versions", params={"user_id": user_id}).json()
    assert len(versions) == 1
    assert versions[0]["status"] == "ready"

    detail = client.get(
        f"/api/persona/versions/{versions[0]['id']}", params={"user_id": user_id}
    ).json()
    assert detail["claims"], "a ready version with no claims"
    assert all(claim["evidence_event_ids"] for claim in detail["claims"])

    with _session() as session:
        claims = session.execute(
            select(PersonaClaim).where(PersonaClaim.version_id == versions[0]["id"])
        ).scalars().all()
        for claim in claims:
            evidence = session.execute(
                select(func.count())
                .select_from(PersonaClaimEvidence)
                .where(PersonaClaimEvidence.claim_id == claim.id)
            ).scalar_one()
            assert evidence >= 1, f"claim {claim.id} has no evidence"


# --------------------------------------------------------------------------
# criterion 13 — unchanged material does not produce a second version
# --------------------------------------------------------------------------


def test_criterion_13_repeat_distill_keeps_one_version(client, model_server):
    user_id, source_id = _seed_user_source("crit13")
    for line in CHAIN_LINES[:3]:
        _seed_event(user_id, source_id, content=line.split(": ", 1)[1], status="ready")

    first = client.post("/api/persona/distill", json={"user_id": user_id})
    assert first.status_code == 202
    _drain_worker()

    distill_calls_after_first = len(_requests_of(model_server, "distill_dimension"))
    second = client.post("/api/persona/distill", json={"user_id": user_id})
    assert second.status_code == 202
    _drain_worker()

    assert second.json()["task_id"] == first.json()["task_id"]
    # The first enqueue ran before any version existed (version_id null); the
    # second finds the built one. What the criterion asserts is the count.
    assert second.json()["version_id"] is not None

    versions = client.get("/api/persona/versions", params={"user_id": user_id}).json()
    assert len(versions) == 1
    # No second build: no second set of dimension calls.
    assert len(_requests_of(model_server, "distill_dimension")) == distill_calls_after_first


# --------------------------------------------------------------------------
# criterion 14 — a failed distillation leaves the active version in force
# --------------------------------------------------------------------------


def test_criterion_14_failed_distillation_keeps_active_version(client, model_server):
    user_id, source_id = _seed_user_source("crit14")
    for line in CHAIN_LINES[:3]:
        _seed_event(user_id, source_id, content=line.split(": ", 1)[1], status="ready")

    # Build and activate v1.
    client.post("/api/persona/distill", json={"user_id": user_id})
    _drain_worker()
    v1 = client.get("/api/persona/versions", params={"user_id": user_id}).json()[0]
    assert client.post(
        f"/api/persona/versions/{v1['id']}/activate", json={"user_id": user_id}
    ).status_code == 200

    # New material => new fingerprint => a new distillation, which fails.
    _seed_event(
        user_id,
        source_id,
        content="周末我喜欢去爬山，尤其是早上。",
        status="ready",
    )
    model_server.fail_distill = True
    response = client.post("/api/persona/distill", json={"user_id": user_id})
    assert response.status_code == 202
    _drain_worker()

    versions = client.get("/api/persona/versions", params={"user_id": user_id}).json()
    assert len(versions) == 2
    failed = [v for v in versions if v["status"] == "failed"]
    assert len(failed) == 1

    with _session() as session:
        user = session.get(User, user_id)
        assert user.active_persona_version_id == v1["id"]


# --------------------------------------------------------------------------
# criterion 15 — generation actually uses the persona block
# --------------------------------------------------------------------------


def _seed_persona_version(user_id: int, text: str, *, version: int = 1) -> int:
    with _session() as session:
        row = PersonaVersion(
            user_id=user_id,
            version=version,
            status="ready",
            material_fingerprint=f"fp-{uuid4().hex}",
            material_count=3,
            pipeline_version="mem-persona-v1",
        )
        session.add(row)
        session.flush()
        claim = PersonaClaim(
            version_id=row.id,
            dimension="interaction",
            text=text,
            evidence_level="impression",
        )
        session.add(claim)
        session.commit()
        return row.id


def test_criterion_15_persona_block_changes_the_system_prompt(client, model_server):
    # User without a persona.
    plain_user, plain_source = _seed_user_source("crit15plain")
    plain_event = _seed_event(plain_user, plain_source, status="ready")
    client.post(f"/api/events/{plain_event}/replies", params={"user_id": plain_user})
    _drain_worker()
    plain_system = _request_system(_requests_of(model_server, "reply")[0])

    # User with an active ready persona.
    persona_user, persona_source = _seed_user_source("crit15persona")
    version_id = _seed_persona_version(persona_user, "说话总是先问一句再回答。")
    with _session() as session:
        session.get(User, persona_user).active_persona_version_id = version_id
        session.commit()
    persona_event = _seed_event(persona_user, persona_source, status="ready")
    client.post(f"/api/events/{persona_event}/replies", params={"user_id": persona_user})
    _drain_worker()
    persona_request = _requests_of(model_server, "reply")[-1]
    persona_system = _request_system(persona_request)

    assert "说话总是先问一句再回答。" not in plain_system
    assert "说话总是先问一句再回答。" in persona_system
    assert len(persona_system) > len(plain_system)


# --------------------------------------------------------------------------
# criterion 16 — a user with no active persona can still generate candidates
# --------------------------------------------------------------------------


def test_criterion_16_generation_works_without_a_persona(client):
    user_id, source_id = _seed_user_source("crit16")
    event_id = _seed_event(user_id, source_id, status="ready")
    with _session() as session:
        assert session.get(User, user_id).active_persona_version_id is None

    # The POST is the async contract (202 + request_id); the criterion's "200
    # and non-empty candidates" is the user-visible read after the worker runs.
    started = client.post(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    )
    assert started.status_code in (200, 202), started.text
    assert started.json()["request_id"]

    _drain_worker()
    listed = client.get(
        f"/api/events/{event_id}/replies", params={"user_id": user_id}
    )
    assert listed.status_code == 200
    assert len(listed.json()) >= 1


# --------------------------------------------------------------------------
# criterion 17 — switching back to v1 makes generation use v1
# --------------------------------------------------------------------------


def test_criterion_17_switching_persona_version_changes_generation(client, model_server):
    user_id, source_id = _seed_user_source("crit17")
    v1 = _seed_persona_version(user_id, "第一版人格：说话简短。", version=1)
    v2 = _seed_persona_version(user_id, "第二版人格：说话详细。", version=2)

    def activate(version_id: int) -> None:
        assert client.post(
            f"/api/persona/versions/{version_id}/activate",
            json={"user_id": user_id},
        ).status_code == 200

    event_id = _seed_event(user_id, source_id, status="ready")

    activate(v2)
    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    _drain_worker()
    v2_system = _request_system(_requests_of(model_server, "reply")[-1])
    assert "第二版人格：说话详细。" in v2_system

    activate(v1)
    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    _drain_worker()
    v1_system = _request_system(_requests_of(model_server, "reply")[-1])
    assert "第一版人格：说话简短。" in v1_system
    assert "第二版人格：说话详细。" not in v1_system


# --------------------------------------------------------------------------
# criterion 18 — a 429 does not fail the task or burn an attempt
# --------------------------------------------------------------------------


def test_criterion_18_rate_limit_then_success(client, model_server):
    user_id, source_id = _seed_user_source("crit18")
    event_id = _seed_event(user_id, source_id, status="ready")
    client.post(f"/api/events/{event_id}/replies", params={"user_id": user_id})
    task_id = _latest_task_id("reply_generation")

    model_server.rate_limit_remaining = 1
    assert _run_worker_once() is True

    task = _task(task_id)
    assert task.status == "retrying"
    # The claim's attempt was refunded: a 429 is not task work.
    assert task.attempts == 0
    assert task.rate_limited_until is not None

    _expire_leases()
    assert _run_worker_once() is True

    task = _task(task_id)
    assert task.status == "succeeded"
    assert task.attempts == 1  # only the successful attempt counted


# --------------------------------------------------------------------------
# criterion 19 — usage reports every analysis call and its tokens
# --------------------------------------------------------------------------


def test_criterion_19_usage_reports_ten_analysis_calls(client, model_server):
    user_id, source_id = _seed_user_source("crit19")
    body = "".join(
        f"[2024-01-01 10:{index:02d}] 张三: 第{index}条消息\n"
        for index in range(10)
    )
    response = _post_import(client, body, source_id)
    assert response.status_code == 200
    assert response.json()["imported"] == 10

    _drain_worker(limit=30)

    assert len(_requests_of(model_server, "analysis")) == 10

    today = _utc_today()
    usage = client.get(
        "/api/usage",
        params={"user_id": user_id, "from": today, "to": today},
    )
    assert usage.status_code == 200
    payload = usage.json()
    assert payload["total_calls"] == 10
    assert payload["total_input_tokens"] == 10 * 21
    assert payload["total_output_tokens"] == 10 * 7
    assert payload["by_type"]["event_analysis"]["calls"] == 10

    with _session() as session:
        rows = session.execute(
            select(func.count()).select_from(ModelCall).where(
                ModelCall.user_id == user_id
            )
        ).scalar_one()
    assert rows == 10


# --------------------------------------------------------------------------
# the chain — one user through every stage, in order
# --------------------------------------------------------------------------


def test_full_chain_create_import_analyse_generate_feedback_proposal_review_distill_activate(
    client, model_server
):
    # 1. create user (API)
    created = client.post(
        "/api/users", json={"email": f"chain-{uuid4().hex}@example.com"}
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    # 2. create source (API)
    source = client.post(
        "/api/data-sources",
        json={"user_id": user_id, "kind": "generic_text", "label": "wechat"},
    )
    assert source.status_code == 201, source.text
    source_id = source.json()["id"]

    # 3. import four events
    imported = _post_import(client, "\n".join(CHAIN_LINES) + "\n", source_id)
    assert imported.status_code == 200
    assert imported.json()["imported"] == len(CHAIN_LINES)

    # 4. analyse every event
    _drain_worker()
    events = client.get("/api/events", params={"user_id": user_id}).json()
    assert len(events) == len(CHAIN_LINES)
    assert all(event["status"] == "ready" for event in events)
    assert all(event["analysis_summary"] for event in events)

    target = events[0]

    # 5. generate candidates
    started = client.post(
        f"/api/events/{target['id']}/replies", params={"user_id": user_id}
    )
    assert started.status_code == 202
    _drain_worker()
    candidates = client.get(
        f"/api/events/{target['id']}/replies", params={"user_id": user_id}
    ).json()
    assert len(candidates) == 2

    # 6. feedback
    feedback = client.post(
        "/api/feedback",
        json={
            "user_id": user_id,
            "candidate_id": candidates[0]["id"],
            "action": "edited",
            "final_content": "好的，明天下午三点见。",
        },
    )
    assert feedback.status_code == 201, feedback.text

    # 7. proposal (workflow) then review approve
    _drain_worker()
    proposals = client.get(
        "/api/memories/proposals", params={"user_id": user_id}
    ).json()
    assert len(proposals) == 1
    review = client.post(
        f"/api/memories/proposals/{proposals[0]['id']}/review",
        json={"user_id": user_id, "action": "approve"},
    )
    assert review.status_code == 200, review.text
    assert review.json()["memory_id"] is not None
    with _session() as session:
        memories = session.execute(
            select(func.count()).select_from(Memory).where(Memory.user_id == user_id)
        ).scalar_one()
    assert memories == 1

    # 8. persona distill
    distill = client.post("/api/persona/distill", json={"user_id": user_id})
    assert distill.status_code == 202, distill.text
    _drain_worker()
    versions = client.get("/api/persona/versions", params={"user_id": user_id}).json()
    assert len(versions) == 1 and versions[0]["status"] == "ready"

    # 9. activate
    activated = client.post(
        f"/api/persona/versions/{versions[0]['id']}/activate",
        json={"user_id": user_id},
    )
    assert activated.status_code == 200

    # 10. generation now carries the persona in the system prompt
    client.post(f"/api/events/{target['id']}/replies", params={"user_id": user_id})
    _drain_worker()
    system = _request_system(_requests_of(model_server, "reply")[-1])
    assert "说话简短直接" in system


# --------------------------------------------------------------------------
# step 4 — one run against a real model (opt-in; skipped in the normal suite)
# --------------------------------------------------------------------------

REAL_MODEL_BASE_URL = os.environ.get(
    "REAL_MODEL_BASE_URL", "http://127.0.0.1:11434/v1"
)
REAL_MODEL_NAME = os.environ.get("REAL_MODEL_NAME", "gemma4:12b-it-q4_K_M")


@pytest.mark.skipif(
    os.environ.get("REAL_MODEL") != "1",
    reason="real-model acceptance is opt-in: REAL_MODEL=1 (needs local Ollama)",
)
def test_real_model_analysis_generation_and_distillation(alembic_runner):
    """One real-model run through the production gateway and workflows.

    The gateway is built here with an explicit 900 s timeout through its
    documented seam (``MEM_LLM_TIMEOUT`` also honours this now, but the
    real-model run is opt-in and must not depend on the caller's environment),
    while every other production rule (max_tokens, usage accounting, retries)
    still applies.
    """
    import app.model_gateway as gateway_module
    from app.super_agent.workflows import analyze_event, distill_persona, generate_reply

    alembic_runner.upgrade("head")
    gateway_module._default_gateway = model_gateway.Gateway(
        base_url=REAL_MODEL_BASE_URL,
        model=REAL_MODEL_NAME,
        api_key="ollama",
        provider="ollama",
        max_tokens=8192,
        timeout=900,
    )

    user_id, source_id = _seed_user_source("realmodel")
    contents = [
        "明天下午三点能见面吗？",
        "可以，三点见。",
        "这个账要会算，别糊里糊涂。",
        "周末我喜欢去爬山，尤其是早上。",
    ]
    event_ids = [
        _seed_event(user_id, source_id, content=c, status="ready") for c in contents
    ]

    # --- analysis: the real model's JSON survives parse_analysis ----------
    with _session() as session:
        event = session.get(Event, event_ids[0])
        task = create.create_task(
            session,
            "event_analysis",
            idempotency.event_analysis(event.id, idempotency.PIPELINE_VERSION),
            {"event_id": event.id},
        )
        session.commit()
        analysis_task_id = task.id
    with _session() as session:
        task = session.get(Task, analysis_task_id)
        task.claimed_by = "real-worker"
        task.status = "processing"
        task.worker_id = "real-worker"
        session.commit()
    with _session() as session:
        task = session.get(Task, analysis_task_id)
        result = analyze_event.run(session, task)
        session.commit()
    print(f"\nREAL ANALYSIS: summary={result.summary!r} intent={result.intent!r}")
    assert result.summary

    # --- reply generation: at least one candidate --------------------------
    request_id = str(uuid4())
    with _session() as session:
        task = create.create_task(
            session,
            "reply_generation",
            idempotency.reply_generation(event_ids[0], request_id),
            {"event_id": event_ids[0], "request_id": request_id},
        )
        session.commit()
        reply_task_id = task.id
    with _session() as session:
        task = session.get(Task, reply_task_id)
        task.claimed_by = "real-worker"
        task.status = "processing"
        task.worker_id = "real-worker"
        session.commit()
    with _session() as session:
        task = session.get(Task, reply_task_id)
        reply_result = generate_reply.run(session, task)
        session.commit()
    with _session() as session:
        candidates = session.execute(
            select(ReplyCandidate).where(
                ReplyCandidate.event_id == event_ids[0]
            )
        ).scalars().all()
        candidate_texts = [row.content for row in candidates]
    print(f"\nREAL REPLIES: {candidate_texts}")
    assert reply_result.candidate_ids

    # --- distillation: a ready version with grounded claims ----------------
    with _session() as session:
        task = create.create_task(
            session,
            "persona_distillation",
            idempotency.persona_distill(user_id, "real-model-run"),
            {"user_id": user_id, "material_fingerprint": "real-model-run"},
        )
        session.commit()
        distill_task_id = task.id
    with _session() as session:
        task = session.get(Task, distill_task_id)
        task.claimed_by = "real-worker"
        task.status = "processing"
        task.worker_id = "real-worker"
        session.commit()
    with _session() as session:
        task = session.get(Task, distill_task_id)
        distill_result = distill_persona.run(session, task)
        session.commit()

    with _session() as session:
        version = session.get(PersonaVersion, distill_result.version_id)
        claims = session.execute(
            select(PersonaClaim).where(
                PersonaClaim.version_id == distill_result.version_id
            )
        ).scalars().all()
        print(
            f"\nREAL DISTILL: version={version.version} status={version.status} "
            f"claims={[(c.dimension, c.text) for c in claims]}"
        )
        assert version.status == "ready"
        assert claims

    gateway_module._default_gateway.close()
    gateway_module._default_gateway = None
