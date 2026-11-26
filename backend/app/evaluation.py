"""Is the output worth having? Metrics from what the user already told us.

Every other number in this system describes the pipeline: tasks succeeded,
candidates exist, messages were stored. None of them says whether a drafted
reply was usable. The honest signal is the disposition already recorded for
every draft — accepted, edited, rejected, or "give me another".

Four decisions worth stating, because each one changes what the number means:

* **Only judged drafts enter the denominator.** A draft produced at 2am and
  never opened is not a rejection, and counting it as one would punish the
  system for the user's absence.
* **``regenerated`` is not a judgement.** Asking for another draft is a request
  for more, not a verdict on the one shown; counting it as neutral would still
  dilute the rate with something it never measured.
* **Silence is reported, not hidden.** Drafts with no disposition are returned
  as ``unreviewed``. Without it, a system that produces drafts nobody reads
  shows a flawless acceptance rate among the handful that were read — the
  most flattering possible lie.
* **Small samples are labelled.** ``sample`` is ``none``, ``insufficient`` or
  ``ok``, so a caller cannot print "100% accepted" over two drafts as if it
  were a rate.

The window is per account and in days, defaulting to 30: a lifetime average
mixes a prompt from six weeks ago with today's.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.event import Event
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback

#: Below this many judged drafts a rate is noise. Ten is not statistically
#: meaningful either; it is the point below which showing a percentage is
#: actively misleading rather than merely imprecise.
MIN_SAMPLE = 10

#: Judgements that count. ``regenerated`` is excluded on purpose — see the
#: module docstring.
_JUDGED = ("accepted", "edited", "rejected")


def reply_metrics(session: Session, user_id: int, days: int = 30) -> dict[str, object]:
    """Reply dispositions for one account over the last ``days`` days.

    Returns counts and rates, plus ``sample`` describing how much to trust
    them. Rates are ``None`` when there is nothing to divide by — a zero would
    read as "0% acceptance" instead of "no data".
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)

    # Candidates are the base for "unreviewed": a draft with no feedback row.
    candidate_count = session.execute(
        select(func.count())
        .select_from(ReplyCandidate)
        .join(Event, Event.id == ReplyCandidate.event_id)
        .where(Event.user_id == user_id, ReplyCandidate.created_at >= since)
    ).scalar_one()

    rows = session.execute(
        select(ReplyFeedback.action, func.count())
        .join(Event, Event.id == ReplyFeedback.event_id)
        .where(Event.user_id == user_id, ReplyFeedback.created_at >= since)
        .group_by(ReplyFeedback.action)
    ).all()
    by_action = {action: int(count) for action, count in rows}

    # A candidate can carry more than one feedback row only if it was reviewed
    # twice, which the endpoint refuses; the feedback count is the disposition
    # count.
    accepted = by_action.get("accepted", 0)
    edited = by_action.get("edited", 0)
    rejected = by_action.get("rejected", 0)
    regenerated = by_action.get("regenerated", 0)
    judged = accepted + edited + rejected

    judged_total = accepted + edited + rejected + regenerated
    unreviewed = max(0, candidate_count - judged_total)

    def rate(part: int) -> float | None:
        return round(part / judged, 4) if judged else None

    if judged == 0:
        sample = "none"
    elif judged < MIN_SAMPLE:
        sample = "insufficient"
    else:
        sample = "ok"

    return {
        "days": days,
        "candidates": candidate_count,
        "judged": judged,
        "accepted": accepted,
        "edited": edited,
        "rejected": rejected,
        "regenerated": regenerated,
        "unreviewed": unreviewed,
        "rate_accepted": rate(accepted),
        "rate_edited": rate(edited),
        "rate_rejected": rate(rejected),
        #: none | insufficient | ok — how much weight the rates can carry.
        "sample": sample,
        "min_sample": MIN_SAMPLE,
    }