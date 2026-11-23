"""Idempotency key constructors (design §6.1).

Each task type owns the shape of its key — a single shared rule would be
self-contradictory (``reply_generation`` keys on ``request_id``, the others
do not). The database still enforces one UNIQUE index over all of them.

Keys are pure functions of their inputs: no timestamps, no randomness. The
same request for the same work therefore maps to the same row, so an
accidental double click is harmless while genuinely new work (a new
``request_id``, a new material fingerprint) still gets a new task.
"""

# Code constant, not configuration: bump it when orchestration logic or
# prompts change, and new events pick up the new version (design §6.6).
PIPELINE_VERSION = "v1.0.0"

#: Extractor version folded into a memory-proposal key. Bump it when the
#: proposal prompt or parsing logic changes, so an old feedback row can be
#: re-proposed under the new extractor without colliding with the old task.
EXTRACTOR_VERSION = "v1"


def event_analysis(event_id: int, pipeline_version: str) -> str:
    return f"event-analysis:{event_id}:{pipeline_version}"


def reply_generation(event_id: int, request_id: str) -> str:
    return f"reply-generation:{event_id}:{request_id}"


def persona_distill(user_id: int, material_fingerprint: str) -> str:
    return f"persona-distill:{user_id}:{material_fingerprint}"


def memory_proposal(feedback_id: int, extractor_version: str) -> str:
    return f"memory-proposal:{feedback_id}:{extractor_version}"
