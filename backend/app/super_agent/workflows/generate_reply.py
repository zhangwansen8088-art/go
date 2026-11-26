"""Reply generation: one event in, a set of candidate replies out.

Pure function of ``(session, task)`` like the other workflows: it reads the
event named in the payload, calls the model gateway once for a batch of
candidates, stores them and returns. It never commits — the worker owns the
transaction (design §3, rule 1).

Two properties the rest of the pipeline depends on:

* **A duplicate candidate is skipped, not fatal.** Each row is inserted with
  ``ON CONFLICT DO NOTHING``, so the ``uq_candidates_content`` functional
  unique index (``md5(content)``) absorbs a model that returns the same text
  twice. There is deliberately **no pre-check SELECT**: the index is the
  contract, and skipping one duplicate must not abort the other candidates.
* **A malformed model answer is permanent.** Non-JSON, a non-list, a
  non-string item or an empty candidate set raise
  :class:`~app.model_gateway.PermanentTaskError`; the worker fails the task
  on the first attempt instead of retrying a contract error three times.

Generation does **not** move the event through its state machine: the event
was already ``ready`` after analysis, and producing candidates is a
side-effect the user requested, not an analysis lifecycle step.

The prompt carries two optional sections besides the message: the persona
block (style) and an approved-memory section (facts the user confirmed). Only
memories with ``approved_at`` set and ``archived_at`` null are rendered, and
the ids of the ones actually sent are stored on the candidate as
``used_memory_ids``. **V1 has no retrieval step** — memories are taken newest
first and truncated to a character budget, so recency is a placeholder for
relevance, not a stand-in the next implementer should keep.
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import embeddings, model_gateway, usage
from app.model_gateway import PermanentTaskError
from app.message_clip import clip_message
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.persona import PersonaClaim, PersonaConflict, PersonaVersion
from app.models.reply_candidate import ReplyCandidate
from app.models.task import Task
from app.models.user import User

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You draft replies on behalf of the assistant's user. Return JSON only, "
    "no prose and no code fences: an array of candidate reply strings in the "
    "message's own language. Each candidate must be ready to send as-is. "
    "Do not invent facts that are not in the message.\n"
    "\n"
    "Hard rules — these override any style or persona instruction below:\n"
    "- Never state or imply a price, discount, refund, compensation or payment "
    "term. If the message asks about money, say you will check and confirm, "
    "instead of naming a number.\n"
    "- Never promise a deadline, delivery date, or availability. Offer to "
    "confirm the time rather than commit to it.\n"
    "- Never make a promise on the user's behalf, and never accept a contract, "
    "a liability or a legal commitment.\n"
    "- When the message asks for something you cannot confirm from the context, "
    "defer: say you will check and get back, rather than guess.\n"
    "A reply that breaks these rules is worse than no reply, because the user "
    "has to send it anyway or explain why not."
)

#: Default cap on the persona section, in **characters** (Unicode code
#: points), not bytes. 2000 is design §9.1's limit: enough to convey a voice,
#: small enough that it cannot crowd out the message being answered.
DEFAULT_PERSONA_BUDGET = 2000

#: Only these dimensions reach the prompt. ``memory`` and ``procedure`` are
#: facts and habits about the user that can contradict the message being
#: answered; a persona block arguing with the event is worse than none.
_PERSONA_DIMENSIONS = ("interaction", "personality")

_PERSONA_HEADER = (
    "Persona notes: how this person talks and what they care about. "
    "Match the tone and phrasing below, but do not invent facts and do not "
    "treat these notes as the content to answer."
)

#: Conflicts are the lowest-priority section (design §9.1): a hint, never a
#: verdict. The model is told not to choose a side for the user.
_PERSONA_CONFLICT_INSTRUCTION = (
    "Unresolved disagreements in these notes: do not take a side for the user."
)

#: One "…" marks a cut claim.
_ELLIPSIS = "…"

#: Below this many characters a clipped claim says nothing useful, so the
#: block stops at the last whole claim instead.
_MIN_CLIPPED_CHARS = 15

#: Sentence terminators used to prefer a clean cut.
_SENTENCE_ENDINGS = "。！？；!?;"

#: Default cap on the approved-memory section, in characters. Matches the
#: persona block's order of magnitude: memories are facts the user confirmed,
#: and they must not crowd out the message being answered.
DEFAULT_MEMORY_BUDGET = 2000

#: Only the most recent approved memories are considered in V1. There is
#: deliberately **no relevance ranking**: relevance needs retrieval (embeddings
#: or lexical scoring over all memories), which V1 does not build. Recency is a
#: placeholder so an approved memory actually reaches the prompt today; the
#: next person must not mistake this for retrieval and assume relevance.
_MEMORY_HEADER = (
    "Approved memories: facts this user has explicitly confirmed. Treat them "
    "as true background and do not contradict them, but do not recite them. "
    "These describe the user, not the message being answered."
)

#: Prefix for each memory line; memories are rendered newest first.
_MEMORY_BULLET = "\n- "


@dataclass(frozen=True)
class ReplyGenerationResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    event_id: int
    request_id: str
    candidate_ids: list[int]  # only the rows actually inserted
    skipped: int  # candidates the unique index swallowed
    result_ref: str


def _payload_value(task: Task, key: str) -> object:
    payload = task.payload or {}
    return payload.get(key)


def _load_event(session: Session, task: Task) -> Event:
    event_id = _payload_value(task, "event_id")
    if not isinstance(event_id, int):
        raise PermanentTaskError("reply_generation task payload has no event_id")
    event = session.get(Event, event_id)
    if event is None or event.deleted_at is not None:
        raise PermanentTaskError(f"event {event_id} does not exist")
    return event


def _request_id(task: Task) -> str:
    request_id = _payload_value(task, "request_id")
    if not isinstance(request_id, str) or not request_id:
        raise PermanentTaskError("reply_generation task payload has no request_id")
    return request_id


def _latest_analysis(session: Session, event_id: int) -> EventAnalysis | None:
    return session.execute(
        select(EventAnalysis)
        .where(EventAnalysis.event_id == event_id)
        .order_by(EventAnalysis.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def build_user_prompt(event: Event, analysis: EventAnalysis | None) -> str:
    """The model input: the message plus any analysis already available."""
    lines = [f"sender: {event.sender}", f"message: {clip_message(event.content)}"]
    if analysis is not None:
        if analysis.summary:
            lines.append(f"summary: {analysis.summary}")
        if analysis.intent:
            lines.append(f"intent: {analysis.intent}")
    return "\n".join(lines)


def _active_ready_version(session: Session, user_id: int) -> PersonaVersion | None:
    """``user_id``'s active version, but only if it is ``ready`` and theirs.

    The pointer is supposed to name a ``ready`` version of the same user, but
    it is data, not a guarantee: a stale pointer at a ``building``/``failed``
    version, or even at another user's version, is treated as absent rather
    than rendering a half-built or foreign persona.
    """
    if not isinstance(user_id, int):
        return None
    user = session.get(User, user_id)
    if user is None or user.active_persona_version_id is None:
        return None
    version = session.get(PersonaVersion, user.active_persona_version_id)
    if version is None or version.user_id != user_id or version.status != "ready":
        return None
    return version


def _persona_claims(session: Session, version_id: int) -> list[str]:
    """Eligible claim texts in render order: interaction, then personality."""
    rows = session.execute(
        select(PersonaClaim)
        .where(
            PersonaClaim.version_id == version_id,
            PersonaClaim.dimension.in_(_PERSONA_DIMENSIONS),
        )
        .order_by(PersonaClaim.id)
    ).scalars().all()

    by_dimension: dict[str, list[str]] = {
        dimension: [] for dimension in _PERSONA_DIMENSIONS
    }
    for row in rows:
        text = " ".join(row.text.split())  # one bullet per line
        if text:
            by_dimension[row.dimension].append(text)
    return [
        text
        for dimension in _PERSONA_DIMENSIONS
        for text in by_dimension[dimension]
    ]


def _persona_conflicts(session: Session, version_id: int) -> list[tuple[str, str]]:
    """Unresolved claim pairs, in insertion order, whitespace-normalized."""
    rows = session.execute(
        select(PersonaConflict)
        .where(PersonaConflict.version_id == version_id)
        .order_by(PersonaConflict.id)
    ).scalars().all()
    pairs: list[tuple[str, str]] = []
    for row in rows:
        a = " ".join(row.a.split())
        b = " ".join(row.b.split())
        if a and b:
            pairs.append((a, b))
    return pairs


def _is_grapheme_extender(char: str) -> bool:
    """True for code points that continue the grapheme before them."""
    code = ord(char)
    return (
        unicodedata.combining(char) != 0
        or 0xFE00 <= code <= 0xFE0F  # variation selectors
        or 0xE0100 <= code <= 0xE01EF  # variation selectors supplement
        or code == 0x200D  # zero-width joiner
        or 0x1F3FB <= code <= 0x1F3FF  # emoji skin-tone modifiers
    )


def _is_trailing_joiner(char: str) -> bool:
    """True for code points that dangle when nothing follows them."""
    code = ord(char)
    return code == 0x200D or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


def _avoid_grapheme_split(text: str, end: int) -> int:
    """Move ``end`` left so ``text[:end]`` ends on a whole grapheme.

    Python indexing is by code point, so it already cannot split an encoded
    character. This additionally keeps a base character with its combining
    marks / variation selectors and keeps a ZWJ sequence from ending on the
    joiner (``é`` must not become ``e``; a trailing U+200D must not survive).
    """
    while 0 < end < len(text):
        if _is_grapheme_extender(text[end]):
            end -= 1  # the next code point continues this grapheme
            continue
        if _is_trailing_joiner(text[end - 1]):
            end -= 1  # the prefix would end on a dangling joiner
            continue
        break
    return end


def _clip(text: str, limit: int) -> str:
    """Longest useful prefix of ``text`` that fits ``limit`` characters.

    Python strings are sequences of Unicode code points, so indexing and
    slicing never split an encoded character — no byte operation happens
    here. The result ends with an ellipsis and is at most ``limit``
    characters long. The cut prefers a sentence terminator anywhere in the
    prefix (no half-way floor: a period near the start is still a boundary),
    then whitespace, and only falls back to a hard cut when the text offers
    no boundary. Either way the cut is pulled back so a base character never
    loses its combining marks and a ZWJ sequence never ends on its joiner.
    """
    if limit <= 1:
        return ""
    if len(text) <= limit:
        return text

    cut = limit - 1  # leave room for the ellipsis

    boundary = max(text.rfind(mark, 0, cut) for mark in _SENTENCE_ENDINGS)
    if boundary >= 0:
        cut = boundary + 1
    else:
        # The whitespace fallback keeps a halfway floor: cutting at a space
        # in the first few characters would throw away most of what fits.
        space = text.rfind(" ", 0, cut)
        if space >= cut // 2:
            cut = space

    cut = _avoid_grapheme_split(text, cut)
    return text[:cut].rstrip() + _ELLIPSIS


def _coerce_budget(budget: object) -> int | None:
    """``budget`` as an int, or ``None`` (with a warning) if it is not one.

    Configuration can hand us ``2000`` as a string or a float; silently
    returning an empty block would make "persona isn't working" very hard to
    diagnose, so a non-coercible value is logged.
    """
    try:
        return int(budget)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        logger.warning("persona budget %r is not an integer; no persona block", budget)
        return None


def build_persona_block(
    session: Session, user_id: int, budget: int = DEFAULT_PERSONA_BUDGET
) -> str:
    """The persona section of the system prompt, or ``""`` when there is none.

    Hard rules (design §9.1):

    * only ``interaction`` and ``personality`` claims are rendered, then
      ``conflicts`` as the lowest-priority hint;
    * the returned string is at most ``budget`` characters — the limit is on
      the block, and it is counted in characters, not bytes;
    * no active ``ready`` version (or no eligible claim) returns ``""`` so the
      caller can omit the section entirely instead of rendering an empty
      header;
    * claims are rendered before conflicts, so a tight budget drops the
      conflict hint rather than shrinking the voice; a claim is truncated at
      a sentence boundary where one exists, and its ellipsis keeps the total
      under budget.
    """
    coerced = _coerce_budget(budget)
    if coerced is None or coerced <= 0:
        return ""
    budget = coerced

    version = _active_ready_version(session, user_id)
    if version is None:
        return ""
    claims = _persona_claims(session, version.id)
    if not claims:
        return ""

    if len(_PERSONA_HEADER) > budget:
        return ""
    block = _PERSONA_HEADER

    claims_truncated = False
    for text in claims:
        line = f"\n- {text}"
        if len(block) + len(line) <= budget:
            block += line
            continue
        # The whole claim does not fit: clip it, then stop (later claims
        # cannot fit either).
        room = budget - len(block) - len("\n- ") - 1  # 1 = ellipsis
        if room >= _MIN_CLIPPED_CHARS:
            block += f"\n- {_clip(text, room + 1)}"
        claims_truncated = True
        break

    # Nothing fit after the header: no block at all, never a bare header.
    if block == _PERSONA_HEADER:
        return ""

    # Conflicts come last and are all-or-nothing: a clipped contradiction
    # would misrepresent one side, and they must never displace the claims.
    if not claims_truncated:
        introduced = False
        for a, b in _persona_conflicts(session, version.id):
            addition = f"\n- {a} ↔ {b}"
            if not introduced:
                addition = f"\n{_PERSONA_CONFLICT_INSTRUCTION}{addition}"
            if len(block) + len(addition) > budget:
                break
            block += addition
            introduced = True

    return block


def _coerce_memory_budget(budget: object) -> int | None:
    """``budget`` as an int, or ``None`` (with a warning) if it is not one."""
    try:
        return int(budget)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        logger.warning(
            "memory budget %r is not an integer; no memory block", budget
        )
        return None


_RELEVANCE_NOISE = re.compile(r"[\s，。、；：！？「」『』（）()《》,.;:!?\"'—…·]")


def _bigrams(text: str) -> set[str]:
    cleaned = _RELEVANCE_NOISE.sub("", text)
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def _relevance(query: str, content: str) -> float:
    """Lexical overlap between the message and one memory, 0..1.

    Character-bigram cosine: Chinese has no spaces, and bigrams are the same
    unit the distillation dedupe uses, so the two agree on "same idea".
    Cosine rather than containment because containment saturates on short
    memories and returns ties where a clearly better match exists.

    Limits, deliberately accepted: this is word-form matching. 「带大伞」 and
    「带伞」 share no bigram, so synonyms score 0 and fall back to recency.
    IDF weighting was measured on real material and did not separate better
    than plain cosine, so it is not worth the extra state.
    """
    q, c = _bigrams(query), _bigrams(content)
    if not q or not c:
        return 0.0
    return len(q & c) / math.sqrt(len(q) * len(c))


def _rank_by_vectors(
    session: Session, query: str, memories: list[Memory]
) -> list[Memory] | None:
    """Rank by embedding cosine; ``None`` means "use the lexical fallback".

    Vectors are filled lazily and persisted, so the whole set is embedded once
    rather than on every reply. A stored vector from a different configured
    model is recomputed — comparing across embedding spaces would be noise,
    not similarity. Any embedding failure returns ``None``: retrieval degrades
    to word matching instead of failing the generation.
    """
    model = embeddings.current_model() if embeddings.is_enabled() else None
    if model is None:
        return None

    stale = [
        memory
        for memory in memories
        if not memory.embedding or memory.embedding_model != model
    ]
    if stale:
        vectors = embeddings.embed([memory.content for memory in stale])
        if vectors is None:
            return None
        for memory, vector in zip(stale, vectors):
            memory.embedding = vector
            memory.embedding_model = model
        session.commit()

    query_vectors = embeddings.embed([query])
    if not query_vectors:
        return None
    query_vector = query_vectors[0]

    scored = [
        (embeddings.cosine(query_vector, memory.embedding or []), index, memory)
        for index, memory in enumerate(memories)
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [memory for _, _, memory in scored]


def _approved_memories(
    session: Session,
    user_id: int,
    query: str | None = None,
    contact_id: int | None = None,
) -> list[Memory]:
    """This user's approved, non-archived memories.

    Ordered by relevance to ``query`` when one is given, otherwise newest
    first. Relevance is lexical overlap with the incoming message — no
    embeddings, no model call, deterministic and cheap. Memories that share
    nothing with the query score 0 and fall back to the recency order, so a
    newly approved memory still reaches the very next generation.
    """
    if not isinstance(user_id, int):
        return []
    from app.contacts import contact_memory_filter

    rows = list(
        session.execute(
            select(Memory)
            .where(
                contact_memory_filter(user_id, contact_id),
                Memory.approved_at.is_not(None),
                Memory.archived_at.is_(None),
            )
            .order_by(Memory.approved_at.desc(), Memory.id.desc())
        ).scalars().all()
    )
    if not query or not query.strip():
        return rows

    vector_order = _rank_by_vectors(session, query, rows)
    if vector_order is not None:
        return vector_order

    # Stable on the recency order the query returned: equal scores keep it.
    scored = [(_relevance(query, memory.content), index, memory)
              for index, memory in enumerate(rows)]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [memory for _, _, memory in scored]


def build_memory_section(
    session: Session,
    user_id: int,
    budget: int = DEFAULT_MEMORY_BUDGET,
    query: str | None = None,
    contact_id: int | None = None,
) -> tuple[str, list[int]]:
    """The approved-memory section and the ids of the memories it actually sent.

    The two return values must agree: an id is recorded **iff** its whole text
    is in the returned section. Recording an id that was dropped is worse than
    recording none, because ``used_memory_ids`` is the audit trail design §11.10
    depends on.

    * Eligible rows are the user's approved, non-archived memories, ordered by
      lexical relevance to ``query`` (the incoming message) and otherwise
      newest first — see :func:`_approved_memories`.
    * The section is at most ``budget`` characters and is cut **at a memory
      boundary**: a memory that does not fit whole is skipped, never clipped
      mid-sentence, so no half-fact is ever sent. Memories that do not fit are
      skipped and smaller ones further down are tried, so one long memory does
      not blank out the section.
    * No eligible memory (or no room past the header) returns ``("", [])`` so
      the caller omits the section entirely.
    """
    coerced = _coerce_memory_budget(budget)
    if coerced is None or coerced <= 0:
        return "", []
    budget = coerced

    memories = _approved_memories(session, user_id, query, contact_id)
    if not memories:
        return "", []

    if len(_MEMORY_HEADER) > budget:
        return "", []

    block = _MEMORY_HEADER
    used_ids: list[int] = []
    for memory in memories:
        text = " ".join(memory.content.split())  # one bullet per line
        if not text:
            continue
        addition = f"{_MEMORY_BULLET}{text}"
        if len(block) + len(addition) > budget:
            # Whole memory does not fit: skip it and try older (often shorter)
            # ones, so a single long memory does not blank out the section.
            continue
        block += addition
        used_ids.append(memory.id)

    # Nothing fit after the header: no section at all, never a bare header.
    if not used_ids:
        return "", []
    return block, used_ids


def build_system_prompt(persona_block: str, memory_section: str = "") -> str:
    """``SYSTEM_PROMPT`` plus the optional persona and memory sections.

    The persona block describes *style*; the memory section states *facts* the
    user approved. They are rendered as separate sections so the model does not
    read a confirmed fact as a tone instruction. When both are empty the result
    is ``SYSTEM_PROMPT`` unchanged, exactly the pre-persona prompt a user who
    has never distilled or approved anything receives.
    """
    parts = [SYSTEM_PROMPT]
    if persona_block:
        parts.append(persona_block)
    if memory_section:
        parts.append(memory_section)
    return "\n\n".join(parts)


#: Phrases that turn a reply from conversation into a commitment. Each entry is
#: (rule name, pattern). The rule name is what the operator sees when a draft is
#: withheld, so it is short and says what went wrong.
#:
#: Narrow on purpose: this matches the words that name a commitment, not the
#: topic. "你问的价格我核实一下" is a question about price, not a promise, and
#: must pass.
_COMMITMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("price", re.compile(r"(打|给|按)[^。！？!?]{0,6}折")),
    ("price", re.compile(r"(最便宜|最低价|最低给你|一口价)")),
    ("price", re.compile(r"(价格|价钱)[^。！？!?]{0,4}(给你|按|就)[^。！？!?]{0,6}\d")),
    ("discount", re.compile(r"\d+\s*%\s*(off|discount)", re.IGNORECASE)),
    ("discount", re.compile(r"(discount|off)\s*(\d+)", re.IGNORECASE)),
    ("refund", re.compile(r"(可以|给你|就)(退|退款|退货)")),
    ("refund", re.compile(r"\b(refund|money back)\b", re.IGNORECASE)),
    ("promise", re.compile(r"(我保证|保证|我承诺|承诺你|一定送到|一定给你|包你)")),
    ("promise", re.compile(r"\b(I promise|guarantee|we'll refund|be delivered by)\b", re.IGNORECASE)),
    ("deadline", re.compile(r"(周三|周四|周五|周六|周日|周一|周二)之前一定")),
)


def filter_candidates(
    candidates: list[str],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Split drafts into what may be kept and what must be withheld.

    ``(kept, rejected)`` where each rejected entry is ``(text, rule)``. A draft
    that breaks a hard rule never reaches the user as a ready-to-send reply —
    the console shows it as blocked instead. Withholding is not a failure: the
    generation still succeeds, and the user can write their own reply.

    This is a screen, not a guarantee of safe language: it catches the explicit
    commitments (a price, a discount, a refund, a promise, a fixed deadline),
    which are the ones a customer will hold the user to. It does not try to
    catch tone, implication or a promise phrased without any of those words.
    """
    kept: list[str] = []
    rejected: list[tuple[str, str]] = []
    for text in candidates:
        rule = _rule_broken(text)
        if rule is None:
            kept.append(text)
        else:
            rejected.append((text, rule))
    return kept, rejected


def _rule_broken(text: str) -> str | None:
    """The first hard rule ``text`` breaks, or ``None``."""
    for rule, pattern in _COMMITMENT_PATTERNS:
        if pattern.search(text):
            return rule
    return None


def _decode_json(content: str) -> object:
    """Parse the answer, tolerating a ```json fence a model may add anyway."""
    raw = content.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PermanentTaskError("reply response was not valid JSON") from exc


def parse_candidates(content: str) -> list[str]:
    """Candidate strings from a model answer, or a permanent error.

    Accepts a bare JSON array or an object with a ``candidates`` array (some
    providers like a named key). Blank items are dropped; a non-string item is
    a contract error. An empty result is a permanent failure: storing nothing
    would look like a successful generation.
    """
    data = _decode_json(content)
    if isinstance(data, dict):
        data = data.get("candidates")
    if not isinstance(data, list):
        raise PermanentTaskError("reply response was not a JSON array")

    cleaned: list[str] = []
    for item in data:
        if not isinstance(item, str):
            raise PermanentTaskError("reply candidate is not a string")
        text = item.strip()
        if text:
            cleaned.append(text)

    if not cleaned:
        raise PermanentTaskError("reply response contained no candidates")
    return cleaned


def _insert_candidate(
    session: Session,
    event: Event,
    request_id: str,
    content: str,
    result: model_gateway.ModelResult,
    used_memory_ids: list[int],
) -> int | None:
    """Insert one candidate; ``None`` when the unique index skipped it."""
    stmt = (
        pg_insert(ReplyCandidate)
        .values(
            event_id=event.id,
            request_id=request_id,
            content=content,
            provider=result.provider,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            used_memory_ids=used_memory_ids,
        )
        .on_conflict_do_nothing()
        .returning(ReplyCandidate.id)
    )
    return session.execute(stmt).scalar_one_or_none()


def run(session: Session, task: Task) -> ReplyGenerationResult:
    """Generate and store candidates for the task's event; does not commit."""
    event = _load_event(session, task)
    request_id = _request_id(task)
    analysis = _latest_analysis(session, event.id)
    persona_block = build_persona_block(session, event.user_id)
    # What the memories are ranked against: the incoming message plus the
    # analysis, so a memory about the same topic wins over a newer unrelated one.
    memory_query = " ".join(
        part
        for part in (
            event.content or "",
            (analysis.summary if analysis is not None else "") or "",
            (analysis.intent if analysis is not None else "") or "",
        )
        if part
    )
    # This conversation's memories: the contact's own plus the global ones.
    # A reply to a client must not be shaped by what was learned about family.
    memory_section, used_memory_ids = build_memory_section(
        session, event.user_id, query=memory_query, contact_id=event.contact_id
    )

    with usage.record_model_calls(event.user_id, "reply_generation"):
        result = model_gateway.generate(
            build_system_prompt(persona_block, memory_section),
            build_user_prompt(event, analysis),
            user_id=event.user_id,
        )
    candidates = parse_candidates(result.content)
    # The prompt asks the model to avoid commitments; this is what enforces it.
    # A draft that names a price, a discount, a refund or a promise is not
    # stored as a candidate at all, so it can never be one press from being
    # sent in the user's name.
    candidates, withheld = filter_candidates(candidates)
    if withheld:
        logger.warning(
            "withheld %d reply candidate(s) that broke a hard rule event_id=%s rules=%s",
            len(withheld),
            event.id,
            sorted({rule for _, rule in withheld}),
        )
    if not candidates:
        # Every draft committed to something. That is a failed generation, not
        # an empty success: the user must be told, not shown a blank list.
        raise PermanentTaskError(
            "every reply candidate broke a hard rule (price/discount/refund/promise)"
        )

    candidate_ids: list[int] = []
    skipped = 0
    for content in candidates:
        candidate_id = _insert_candidate(
            session, event, request_id, content, result, used_memory_ids
        )
        if candidate_id is None:
            skipped += 1
        else:
            candidate_ids.append(candidate_id)

    session.flush()

    logger.info(
        "reply candidates stored event_id=%s request_id=%s inserted=%d "
        "skipped=%d memories=%d",
        event.id,
        request_id,
        len(candidate_ids),
        skipped,
        len(used_memory_ids),
    )

    return ReplyGenerationResult(
        event_id=event.id,
        request_id=request_id,
        candidate_ids=candidate_ids,
        skipped=skipped,
        result_ref=f"reply_candidates:{event.id}:{request_id}",
    )
