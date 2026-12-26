"""Aggregate delivery quality without exposing user, account or message data."""
from datetime import timedelta

from sqlalchemy import and_, case, func, select

from spark_console.models import (
    DouyinStreakSnapshot, MailPreference, MailSettings, SparkTask,
    SparkTaskTargetIdentity, TaskRun, utc_now,
)


MIN_DELIVERY_SAMPLE = 5


def monitoring_state(quality):
    """Keep readiness compatible while withholding recovery on empty windows."""
    if quality['status'] == 'ready' and quality['sample'] < MIN_DELIVERY_SAMPLE:
        return 'observing'
    return quality['status']


def delivery_result():
    # Keep the attempt in the audit trail, but count the follow-up outcome only.
    return TaskRun.error_code.is_distinct_from("retry_superseded")


def summary(db, now=None, *, detailed=False):
    from spark_console.version import VERSION
    now = now or utc_now()
    recent = now - timedelta(hours=24)
    # Leave the deferred check time to complete before alerting.
    end = now - timedelta(minutes=5)
    start = recent - timedelta(days=7) if detailed else recent
    version = TaskRun.execution_version
    period = case((TaskRun.scheduled_for >= recent, 1), else_=0)
    rows = db.execute(select(version, period, TaskRun.status, func.count(TaskRun.id))
        .where(delivery_result(), TaskRun.scheduled_for.between(start, end),
               TaskRun.status.in_(('success', 'submitted_unconfirmed', 'failed')))
        .group_by(version, period, TaskRun.status))
    counts = {'success': 0, 'submitted_unconfirmed': 0, 'failed': 0}
    versions = {}
    for label, current, status, count in rows:
        if current:
            counts[status] += count
        key = (label or '未知', bool(current))
        versions.setdefault(key, dict.fromkeys(counts, 0))[status] += count
    total = sum(counts.values())
    pending = counts['submitted_unconfirmed']
    alarm = total >= MIN_DELIVERY_SAMPLE and (pending >= 3 and pending * 4 >= total or counts['failed'] * 2 >= total)
    # A large volume from the previous release must not conceal a new regression.
    last = db.scalars(select(TaskRun.status).where(
        delivery_result(), TaskRun.scheduled_for.between(recent, end),
        TaskRun.execution_version == VERSION,
        TaskRun.status.in_(tuple(counts))
    ).order_by(TaskRun.scheduled_for.desc(), TaskRun.id.desc()).limit(MIN_DELIVERY_SAMPLE)).all()
    burst = len(last) == MIN_DELIVERY_SAMPLE and last.count("success") <= 2
    result = {'status': 'degraded' if alarm or burst else 'ready', 'sample':total,
              'unconfirmed':pending,'failed':counts['failed'],'success':counts['success']}
    if detailed:
        result['release'] = dict(version=VERSION, sample=len(last), success=last.count('success'),
                                 status='degraded' if burst else 'observing' if len(last) < MIN_DELIVERY_SAMPLE else 'ready')
        result['versions'] = [
            {'version':label,'current':current, 'total':sum(group.values()),
             'unconfirmed':group['submitted_unconfirmed'],'success':group['success'],'failed':group['failed']}
            for (label, current), group in sorted(versions.items(),key=lambda row:(row[0][1],sum(row[1].values())),reverse=True)
        ][:10]
        active, linked, seen, fresh = db.execute(select(
            func.count(SparkTask.id), func.count(SparkTaskTargetIdentity.sec_uid),
            func.count(DouyinStreakSnapshot.observed_at),
            func.count(case((DouyinStreakSnapshot.observed_at >= recent, 1))))
            .select_from(SparkTask)
            .outerjoin(SparkTaskTargetIdentity, SparkTaskTargetIdentity.task_id == SparkTask.id)
            .outerjoin(DouyinStreakSnapshot, and_(
                DouyinStreakSnapshot.account_id == SparkTask.douyin_account_id,
                DouyinStreakSnapshot.sec_uid == SparkTaskTargetIdentity.sec_uid))
            .where(SparkTask.enabled.is_(True))).one()
        result['coverage'] = dict(active=active, linked=linked, seen=seen, fresh=fresh)
        result['mail_configured'] = bool(db.scalar(select(MailSettings.id).limit(1)))
        result['mail_recipients'] = db.scalar(select(func.count()).select_from(MailPreference)
            .where(MailPreference.enabled.is_(True), MailPreference.verified.is_(True)))
    return result
