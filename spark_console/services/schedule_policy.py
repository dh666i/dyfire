"""Optional schedule limits. Reads do not edit task dates or consume sends."""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from spark_console.db import session_scope
from spark_console.health_retry import WINDOW
from spark_console.models import (DouyinAccount, SparkTask, TaskRun, TaskSchedulePolicy,
                                  User, utc_now)
from spark_console.services import Conflict, NotFound, ValidationError
from spark_console.services.audits import AuditService


SHANGHAI = ZoneInfo("Asia/Shanghai")


def view(policy):
    return {
        "pause_start": policy.pause_start if policy else None,
        "pause_end": policy.pause_end if policy else None,
        "window_minutes": policy.window_minutes if policy else None,
        "preflight": bool(policy and policy.preflight),
        "maximum": int(WINDOW.total_seconds() // 60),
    }


def policies(db, task_ids):
    return {p.task_id: view(p) for p in db.scalars(select(TaskSchedulePolicy)
        .where(TaskSchedulePolicy.task_id.in_(task_ids)))} if task_ids else {}


def save(db, owner, identifier, value):
    task = db.scalar(select(SparkTask).where(SparkTask.id == identifier,
        SparkTask.owner_user_id == owner.id).with_for_update())
    if not task:
        raise NotFound("任务不存在")
    start, end = value.pause_start, value.pause_end
    if bool(start) != bool(end) or (start and (start > end or (end-start).days > 365)):
        raise ValidationError("请完整选择起止日期，暂停范围最多 366 天")
    if value.window_minutes is not None and value.window_minutes > view(None)["maximum"]:
        raise ValidationError("不能超过系统允许的最长发送窗口")
    if db.scalar(select(TaskRun.id).where(TaskRun.task_id == identifier,
            TaskRun.status == "running").limit(1)):
        raise Conflict("本次任务正在执行，请稍后修改")
    policy = db.get(TaskSchedulePolicy, identifier)
    if not policy:
        policy = TaskSchedulePolicy(task_id=identifier)
        db.add(policy)
    if not policy.preflight or (policy.pause_start, policy.pause_end) != (str(start) if start else None, str(end) if end else None):
        policy.checked_for = None
    policy.pause_start = start.isoformat() if start else None
    policy.pause_end = end.isoformat() if end else None
    policy.window_minutes = value.window_minutes
    policy.preflight = value.preflight
    AuditService(db).write(owner.id, "task.schedule_policy", "spark_task", identifier)
    db.flush()
    return view(policy)


def utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def blocked(policy, scheduled, now):
    if not policy:
        return None
    scheduled = utc(scheduled)
    local_day = scheduled.astimezone(SHANGHAI).date().isoformat()
    actual_day = max(utc(now), scheduled).astimezone(SHANGHAI).date().isoformat()
    if policy.pause_start and policy.pause_end and any(
        policy.pause_start <= day <= policy.pause_end for day in (local_day, actual_day)
    ):
        return "calendar_pause", "已按暂停日期跳过，不会补发"
    if policy.window_minutes and utc(now) > scheduled + timedelta(minutes=policy.window_minutes):
        return "personal_window", "已超过设置的发送窗口，不会补发"
    return None


def blocked_for_run(db, run, now):
    from spark_console.health_retry import original_schedule
    policy = db.get(TaskSchedulePolicy, run.task_id)
    if not policy and run.attempt == 1:
        return None
    origin = original_schedule(db, run)
    skip = blocked(policy, origin, now)
    if not skip and origin < utc(run.scheduled_for) and utc(now) > origin + WINDOW:
        return "missed_window", "已超过原计划的发送窗口，不会补发"
    return skip


def enqueue_preflight(engine, now=None):
    """Schedule at most one opt-in check per tick; give real sends priority."""
    from spark_console.services.probes import queue
    from spark_console.services.account_health import is_relogging
    from spark_console.services.subscriptions import SubscriptionService
    now = now or utc_now()
    with session_scope(engine) as db:
        query = (select(TaskSchedulePolicy, SparkTask, User)
            .join(SparkTask, SparkTask.id == TaskSchedulePolicy.task_id)
            .join(User, User.id == SparkTask.owner_user_id)
            .join(DouyinAccount, DouyinAccount.id == SparkTask.douyin_account_id)
            .where(TaskSchedulePolicy.preflight.is_(True), SparkTask.enabled.is_(True),
                   SparkTask.next_run_at.between(now+timedelta(minutes=10), now+timedelta(minutes=30)),
                   or_(TaskSchedulePolicy.checked_for.is_(None), TaskSchedulePolicy.checked_for != SparkTask.next_run_at),
                   DouyinAccount.validation_state == "valid", User.status == "active")
            .order_by(SparkTask.next_run_at, SparkTask.id).limit(20)
            .with_for_update(of=TaskSchedulePolicy, skip_locked=True))
        for policy, task, user in db.execute(query):
            if blocked(policy, task.next_run_at, now):
                policy.checked_for = task.next_run_at
                continue
            if is_relogging(db, task.douyin_account_id):
                continue
            if user.role != "admin" and not SubscriptionService(db, AuditService(db), now=lambda:now).can_execute_task(user.id,task.id):
                continue
            try:
                queue(db, user, task.id)
            except (Conflict, ValidationError, NotFound):
                continue
            policy.checked_for = task.next_run_at
            return True
    return False
