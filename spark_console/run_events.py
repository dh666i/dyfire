"""Small persistence helper for the user-facing execution timeline."""

from sqlalchemy import and_, func, select
from sqlalchemy.orm import object_session

from spark_console.models import TaskRun, TaskRunEvent, utc_now

_CHECK_EVENTS = ('owner_checked', 'owner_unchecked')


def owner_checked():
    """Owner's latest decision for this run. Keep delivery metrics untouched."""
    last = (select(TaskRunEvent.event)
            .where(TaskRunEvent.run_id == TaskRun.id, TaskRunEvent.event.in_(_CHECK_EVENTS))
            .order_by(TaskRunEvent.sequence.desc()).limit(1).correlate(TaskRun).scalar_subquery())
    return and_(TaskRun.status == 'submitted_unconfirmed', func.coalesce(last, '') == 'owner_checked')


def is_checked(run, events):
    return run.status == 'submitted_unconfirmed' and next(
        (e.event for e in reversed(events) if e.event in _CHECK_EVENTS), None
    ) == 'owner_checked'


def record(run, event: str, stage: str | None = None, detail: str | None = None, now=None):
    db = object_session(run)
    if db is None or not run.id:
        return None
    next_sequence = (db.scalar(
        select(func.coalesce(func.max(TaskRunEvent.sequence), 0) + 1).where(
            TaskRunEvent.run_id == run.id
        )
    ) or 1)
    item = TaskRunEvent(
        run_id=run.id,
        sequence=int(next_sequence),
        occurred_at=now or utc_now(),
        event=str(event)[:32],
        stage=str(stage or getattr(run, "stage", "queued"))[:24],
        detail=(str(detail)[:240] if detail else None),
    )
    db.add(item)
    db.flush()
    return item


def for_runs(db, ids):
    result = {}
    if ids:
        for row in db.scalars(
            select(TaskRunEvent)
            .where(TaskRunEvent.run_id.in_(ids))
            .order_by(TaskRunEvent.run_id, TaskRunEvent.sequence)
        ):
            result.setdefault(row.run_id, []).append(row)
    return result
