"""Usage reporting: how many model calls, and how many tokens, in a range.

``GET /api/usage?user_id=&from=&to=`` returns totals, a per-day breakdown and
a per-``task_type`` breakdown for one user. ``from`` and ``to`` are both
required (a missing one is a 422, never a silent default), the range is
inclusive of both dates, and days are UTC days.

The unit is the **call**. That is why this endpoint reads ``model_calls``
(written once per answered provider call by :mod:`app.usage`) instead of
summing the business tables: a reply-generation call stores up to three
``reply_candidates`` rows that each carry the whole call's tokens, and persona
distillation stores no tokens in a business table at all.

How distillation appears in the report: one build runs four dimension passes
plus one conflict pass (only when the build produced claims) — 4 or 5 calls,
each counted once. A retried build counts its calls again, because those calls
really were made. The same rule holds for every task type: ``total_calls`` is
provider calls, not tasks and not business rows.

Days with no calls are present with zeros, so a consumer plotting the range
never has to guess whether a gap means "no data" or "no calls".

Accounting starts at migration ``0007`` (``model_calls``); business rows
written before that migration are not reflected. The report also carries this
process's ``recording_failures`` / ``uncounted_calls`` counters so a total that
is known to be incomplete is visibly flagged instead of looking clean (the
counters are per process: a worker's failures are in the worker's logs).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import usage
from app.db import get_session
from app.models.model_call import ModelCall

router = APIRouter(prefix="/api/usage", tags=["usage"])

#: A longer span would build one ``by_day`` entry per day — a response-size
#: hazard, not a use case. One year plus a day covers "this month/last year".
MAX_RANGE_DAYS = 366


def _utc_day_start(value: date) -> datetime:
    return datetime.combine(value, time.min, tzinfo=timezone.utc)


@router.get("")
def get_usage(
    user_id: int,
    from_: date = Query(..., alias="from"),
    to: date = Query(...),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Counts and token totals for ``user_id`` between ``from`` and ``to``.

    ``from`` and ``to`` are required dates (``YYYY-MM-DD``); either missing is
    a 422, an inverted range is a 422 and a span longer than
    :data:`MAX_RANGE_DAYS` is a 422. Only this user's calls are counted — V1
    has no auth, so the caller states the user explicitly, exactly like the
    other ``/api/*`` endpoints.
    """
    if from_ > to:
        raise HTTPException(
            status_code=422, detail="'from' must not be after 'to'"
        )
    span_days = (to - from_).days + 1
    if span_days > MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=422,
            detail=f"range must not exceed {MAX_RANGE_DAYS} days",
        )

    start = _utc_day_start(from_)
    # End of the *last* day, inclusive. ``to + timedelta(days=1)`` overflows
    # for date.max (9999-12-31) and would turn a valid query into a 500.
    end = datetime.combine(to, time.max, tzinfo=timezone.utc)

    # Created-at is TIMESTAMPTZ. Convert explicitly to UTC before taking the
    # date so a server/session timezone cannot shift a call into another day.
    day = func.date(func.timezone("UTC", ModelCall.created_at))

    rows = session.execute(
        select(
            day.label("day"),
            ModelCall.task_type,
            func.count().label("calls"),
            func.coalesce(func.sum(ModelCall.input_tokens), 0).label(
                "input_tokens"
            ),
            func.coalesce(func.sum(ModelCall.output_tokens), 0).label(
                "output_tokens"
            ),
        )
        .where(
            ModelCall.user_id == user_id,
            ModelCall.created_at >= start,
            ModelCall.created_at <= end,
        )
        .group_by(day, ModelCall.task_type)
    ).all()

    # Every day in the range starts at zero; days with calls are filled in.
    by_day: dict[date, dict[str, int]] = {
        from_ + timedelta(days=offset): {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }
        for offset in range(span_days)
    }
    by_type: dict[str, dict[str, int]] = {}

    total_calls = 0
    total_input = 0
    total_output = 0

    for row in rows:
        calls = int(row.calls)
        input_tokens = int(row.input_tokens)
        output_tokens = int(row.output_tokens)

        bucket = by_day[row.day]
        bucket["calls"] += calls
        bucket["input_tokens"] += input_tokens
        bucket["output_tokens"] += output_tokens

        type_bucket = by_type.setdefault(
            row.task_type,
            {"calls": 0, "input_tokens": 0, "output_tokens": 0},
        )
        type_bucket["calls"] += calls
        type_bucket["input_tokens"] += input_tokens
        type_bucket["output_tokens"] += output_tokens

        total_calls += calls
        total_input += input_tokens
        total_output += output_tokens

    from app.config import settings

    estimated: float | None = None
    pricing: dict[str, object] | None = None
    if (
        settings.model_input_price_per_m is not None
        and settings.model_output_price_per_m is not None
    ):
        estimated = round(
            total_input / 1_000_000 * settings.model_input_price_per_m
            + total_output / 1_000_000 * settings.model_output_price_per_m,
            6,
        )
        pricing = {
            "input_per_m": settings.model_input_price_per_m,
            "output_per_m": settings.model_output_price_per_m,
            "currency": settings.model_price_currency,
        }

    return {
        "user_id": user_id,
        "from": from_.isoformat(),
        "to": to.isoformat(),
        "total_calls": total_calls,
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        # An estimate, not a bill: prices are whatever the operator configured
        # (per 1M tokens) and none of the provider's other charges are known.
        "estimated_cost": estimated,
        "pricing": pricing,
        # Process-local accounting health: non-zero means the totals above are
        # known to be incomplete (failure to insert, or a call with no owner).
        **usage.recording_stats(),
        "by_day": [
            {"date": day_value.isoformat(), **counts}
            for day_value, counts in by_day.items()
        ],
        "by_type": by_type,
    }
