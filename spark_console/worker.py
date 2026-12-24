from __future__ import annotations

import asyncio
import inspect
import logging
import os
import signal
import socket
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidTag
from sqlalchemy import exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from spark_console.config import Settings
from spark_console.browser_capacity import BrowserBudget
from spark_console.crypto import CookieCipher
from spark_console.db import create_engine_for, create_schema, session_scope
from spark_console.executor import DouyinExecutor, ExecutionResult, ExecutionStage
from spark_console.models import (
    AccountOperation,
    DouyinAccount,
    SparkTask,
    SparkTaskTargetIdentity,
    TaskRun,
    TaskHealthRetry,
    User,
    WorkerLock,
    DouyinContactIdentity,
)
from spark_console.health_retry import WINDOW
from spark_console.scheduler import RUN_LEASE, claim_next_due_task, finish_run
from spark_console.services.accounts import AccountService
from spark_console.services.audits import AuditService
from spark_console.services.subscriptions import SubscriptionService
from spark_console.run_events import record as record_event
from spark_console.receipts import platform_message_id
from spark_console.task_targets import task_target_key


logger = logging.getLogger(__name__)


class _CredentialLoadInvalid(RuntimeError):
    pass


class _LeaseOwnershipLost(RuntimeError):
    pass


class Worker:
    STARTUP_GRACE = timedelta(minutes=5)
    RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))
    # Target selection is a pre-send browser transition. It is safe to retry
    # more patiently than a generic failure because no message has crossed the
    # submission checkpoint yet. Keep the total window bounded at 20 minutes.
    TARGET_RETRY_DELAYS = (
        timedelta(minutes=1),
        timedelta(minutes=2),
        timedelta(minutes=4),
        timedelta(minutes=6),
        timedelta(minutes=7),
    )
    WORKER_LEASE = timedelta(seconds=30)
    HEARTBEAT_INTERVAL_SECONDS = 10

    def __init__(
        self,
        settings: Settings,
        engine,
        executor=None,
        clock_offset_seconds=0.0,
        started_at: datetime | None = None,
        clock=None,
    ):
        self.settings = settings
        self.worker_lock_id = settings.worker_shard + 1
        self.engine = engine
        self.executor = executor or DouyinExecutor()
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.clock_offset_seconds = clock_offset_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._custom_clock = clock is not None
        self.started_at = started_at or self._clock()
        self.cipher = CookieCipher(settings.cookie_key_file.read_bytes())
        self._account_last_started: dict[str, datetime] = {}
        self.account_task_gap_seconds = max(0, int(os.environ.get("SPARK_ACCOUNT_TASK_GAP_SECONDS", "8")))

    async def run_once(self, now: datetime | None = None, *, executor=None):
        executor = executor if executor is not None else self.executor
        close_idle = getattr(executor, 'close_idle_session', None)
        if close_idle is not None:
            await close_idle()
        current_time = now or self._clock()
        if not self._acquire_worker_lock(current_time):
            return None
        with session_scope(self.engine) as db:
            run = claim_next_due_task(
                db,
                current_time,
                self.worker_id,
                shard=self.settings.worker_shard,
                shards=self.settings.worker_shards,
            )
            if run is None:
                return None
            run_id = run.id
            from spark_console.version import VERSION
            if run.execution_version is None:
                run.execution_version = VERSION
            record_event(run, "claimed", "claimed", "Worker 已领取任务", current_time)
            reclaimed = run.stage in ("reclaimed", "health_retry")
            scheduled = (
                run.scheduled_for
                if run.scheduled_for.tzinfo
                else run.scheduled_for.replace(tzinfo=timezone.utc)
            )

        if abs(self.clock_offset_seconds) > self.settings.clock_offset_limit_seconds:
            return self._finish_claimed(
                run_id,
                "failed",
                "clock_check",
                current_time,
                "system_time_unhealthy",
                "服务器时间未同步",
            )
        if (
            not reclaimed
            and scheduled < self.started_at
            and current_time - scheduled > self.STARTUP_GRACE
        ):
            return self._finish_claimed(
                run_id,
                "skipped",
                "missed_startup",
                current_time,
                "worker_was_offline",
                "执行器离线期间任务已错过，未补发",
            )
        if not reclaimed and current_time - scheduled > WINDOW:
            minutes = int(WINDOW.total_seconds() // 60)
            return self._finish_claimed(
                run_id,
                "skipped",
                "late",
                current_time,
                "missed_window",
                f"任务已超过 {minutes} 分钟发送窗口",
            )

        cookies = None
        account_id = None
        credential_snapshot = None
        try:
            with session_scope(self.engine) as db:
                run = db.get(TaskRun, run_id)
                if run is None or run.worker_id != self.worker_id:
                    return None
                task = db.get(SparkTask, run.task_id)
                if task is None or not task.enabled:
                    return finish_run(
                        run,
                        "skipped",
                        "entitlement_check",
                        current_time,
                        "task_inactive",
                        "任务已暂停或不存在",
                    )
                from spark_console.services.schedule_policy import blocked_for_run
                skip = blocked_for_run(db, run, current_time)
                if skip:
                    return finish_run(run, "skipped", "user_skip", current_time, *skip)
                owner = db.get(User, task.owner_user_id)
                if owner is None or owner.status != "active":
                    return finish_run(
                        run,
                        "skipped",
                        "entitlement_check",
                        current_time,
                        "user_inactive",
                        "用户账号已停用",
                    )
                subscriptions = SubscriptionService(
                    db, AuditService(db), now=lambda: current_time
                )
                if owner.role != "admin" and not subscriptions.has_task_access(owner.id):
                    return finish_run(
                        run,
                        "skipped",
                        "entitlement_check",
                        current_time,
                        "subscription_inactive",
                        "会员未开通或已过期",
                    )
                if owner.role != "admin" and not subscriptions.can_execute_task(
                    owner.id, task.id
                ):
                    return finish_run(
                        run,
                        "skipped",
                        "entitlement_check",
                        current_time,
                        "free_task_slot_unavailable",
                        "免费版仅执行一个好友任务，其他任务已保留但暂不执行",
                    )
                account = db.scalar(
                    select(DouyinAccount).where(
                        DouyinAccount.id == task.douyin_account_id,
                        DouyinAccount.owner_user_id == task.owner_user_id,
                    )
                )
                if account is None:
                    return finish_run(
                        run,
                        "failed",
                        "entitlement_check",
                        current_time,
                        "account_unavailable",
                        "发送账号不存在或归属异常",
                    )
                if account.validation_state in ("invalid", "temporary", "verification"):
                    return finish_run(
                        run,
                        "skipped",
                        "credential_load",
                        current_time,
                        "account_health_blocked",
                        "等待账号恢复，任务开关保持不变",
                    )
                account_service = AccountService(db, self.cipher, AuditService(db))
                account_id = account.id
                credential_version = account.cookie_version
                credential_snapshot = (
                    bytes(account.encrypted_cookies),
                    bytes(account.cookie_nonce),
                    account.cookie_version,
                )
                target_identity = db.get(SparkTaskTargetIdentity, task.id)
                target_sec_uid = target_identity.sec_uid if target_identity else None
                target_name = task.target_name
                if not target_sec_uid:
                    # Legacy tasks may only have a display name. Upgrade to a
                    # stable identity when the synced directory has exactly
                    # one match; never guess when duplicate names exist.
                    candidates = db.scalars(
                        select(DouyinContactIdentity).where(
                            DouyinContactIdentity.account_id == account.id,
                            or_(
                                DouyinContactIdentity.nickname == target_name,
                                DouyinContactIdentity.remark_name == target_name,
                                DouyinContactIdentity.unique_id == target_name,
                                DouyinContactIdentity.short_id == target_name,
                            ),
                        )
                    ).all()
                    if len(candidates) == 1:
                        target_sec_uid = candidates[0].sec_uid
                        db.add(SparkTaskTargetIdentity(task_id=task.id, sec_uid=target_sec_uid))
                        task.target_key = task_target_key(target_name, target_sec_uid)
                        record_event(run, "target_bound", "selecting_target", "已将旧任务绑定到好友稳定身份", current_time)
                    elif len(candidates) > 1:
                        return finish_run(
                            run,
                            "failed",
                            "selecting_target",
                            current_time,
                            "target_ambiguous",
                            "同步好友中存在多个同名目标，请编辑任务后重新选择具体好友",
                        )
                message_template = task.message_template
                message_kind = getattr(task, "message_kind", "text") or "text"
                record_event(run, "account_ready", "authenticating", "账号健康状态已通过", current_time)
                try:
                    cookies = account_service.decrypt_for_worker(
                        task.douyin_account_id
                    )
                except (InvalidTag, ValueError) as error:
                    raise _CredentialLoadInvalid from error
        except _CredentialLoadInvalid:
            return self._persist_result(
                run_id,
                ExecutionResult(
                    False,
                    ExecutionStage.AUTHENTICATING,
                    "cookie_invalid",
                    "账号凭据格式无效，请重新登录",
                    retryable=False,
                    health_state='invalid', health_reason='保存的登录资料无法解密，需要重新登录',
                ),
                self._event_time(current_time, now is not None),
                account_id=account_id,
                credential_snapshot=credential_snapshot,
            )
        except Exception:
            self._clear_cookie_payload(cookies)
            return self._persist_result(
                run_id,
                ExecutionResult(
                    False,
                    "credential_load",
                    "credential_unavailable",
                    "账号凭据暂时无法读取，Worker 已继续运行",
                    retryable=True,
                ),
                self._event_time(current_time, now is not None),
                account_id=account_id,
                credential_snapshot=credential_snapshot,
            )

        from spark_console.services.account_health import acquire, release, is_relogging
        try:
            with session_scope(self.engine) as db:
                admitted = acquire(db, account_id, run_id, 'send', current_time, 1200)
                current = db.execute(select(DouyinAccount.validation_state, DouyinAccount.encrypted_cookies,
                    DouyinAccount.cookie_nonce, DouyinAccount.cookie_version).where(DouyinAccount.id == account_id)).first()
                if current is None or current[0] in ('temporary','verification','invalid'):
                    release(db, account_id, run_id)
                    self._clear_cookie_payload(cookies)
                    return finish_run(db.get(TaskRun, run_id), 'skipped', 'credential_load', current_time,
                        'account_health_blocked', '账号暂缓发送，等待健康状态恢复')
                if is_relogging(db, account_id) or not admitted or tuple(current[1:]) != credential_snapshot:
                    release(db, account_id, run_id)
                    self._clear_cookie_payload(cookies)
                    run = db.get(TaskRun, run_id)
                    task = db.get(SparkTask, run.task_id)
                    retry_at = current_time + timedelta(seconds=30)
                    if db.get(TaskHealthRetry, run.id) is None:
                        task.next_run_at = retry_at
                    return finish_run(run, 'retrying', 'account_queue', current_time, 'account_busy', '等待该账号的云端操作完成', retry_after=retry_at)
        except BaseException:
            self._clear_cookie_payload(cookies)
            raise
        heartbeat_stop = asyncio.Event()
        lease_lost = asyncio.Event()
        execution = None
        heartbeat = None
        try:
            # Keep jobs for one Douyin account gently serialized.  The account
            # lock prevents overlap across workers; this small gap also avoids
            # hammering the chat page when several friends share a schedule.
            previous = self._account_last_started.get(account_id)
            if previous is not None and self.account_task_gap_seconds:
                elapsed = (self._clock() - previous).total_seconds()
                remaining = self.account_task_gap_seconds - elapsed
                if remaining > 0:
                    await asyncio.sleep(remaining)
            self._account_last_started[account_id] = self._clock()
            with session_scope(self.engine) as db:
                current_run = db.get(TaskRun, run_id)
                if current_run is not None:
                    record_event(current_run, "target_search", "selecting_target", f"查找好友：{target_name}")
            kwargs = dict(
                credential_version=credential_version,
                target_sec_uid=target_sec_uid,
            )
            if self._supports(executor, "message_kind"):
                kwargs["message_kind"] = message_kind
            if self._supports(executor, "session_key"):
                kwargs["session_key"] = account_id
            if self._supports(executor, "on_submitted"):
                kwargs["on_submitted"] = lambda: self._mark_submitted(
                    run_id,
                    self._event_time(current_time, now is not None),
                )
            if isinstance(executor, DouyinExecutor):
                kwargs["on_receipt"] = lambda value: self._record_receipt(
                    run_id, value, account_id=account_id, target_uid=target_sec_uid)
                kwargs["on_authenticated"] = lambda uid: self._record_authenticated_identity(
                    run_id, account_id, credential_snapshot, uid,
                    self._event_time(current_time, now is not None),
                )
            execution = asyncio.create_task(
                executor.execute(
                    cookies, target_name, message_template, **kwargs
                )
            )
            heartbeat = asyncio.create_task(
                self._heartbeat(run_id, heartbeat_stop, lease_lost, execution)
            )
            try:
                result = await execution
            except asyncio.CancelledError:
                if lease_lost.is_set():
                    return None
                raise
            except Exception as error:
                # Keep the worker alive, but retain the concrete exception
                # class in server logs. Previously this branch collapsed every
                # browser/network failure into the same generic status, which
                # made it impossible to distinguish a page timeout from a
                # session or selector regression.
                logger.warning(
                    "task execution raised run_id=%s account_id=%s exception=%s",
                    run_id,
                    account_id,
                    type(error).__name__,
                )
                result = ExecutionResult(
                    False,
                    "worker_error",
                    "unexpected_error",
                    f"任务执行发生意外异常（{type(error).__name__}），Worker 已继续运行",
                    retryable=True,
                )
        finally:
            heartbeat_stop.set()
            if heartbeat is not None:
                await heartbeat
            self._clear_cookie_payload(cookies)
            if execution is None or execution.cancelled():
                with session_scope(self.engine) as db:
                    release(db, account_id, run_id)

        finished_at = self._event_time(current_time, now is not None)
        try:
            return self._persist_result(run_id, result, finished_at,
                account_id=account_id, credential_snapshot=credential_snapshot)
        finally:
            with session_scope(self.engine) as db:
                release(db, account_id, run_id)

    def _event_time(
        self, deterministic_fallback: datetime, explicit_now: bool
    ) -> datetime:
        if explicit_now and not self._custom_clock:
            return deterministic_fallback
        return self._clock()

    def _acquire_worker_lock(self, now: datetime) -> bool:
        with session_scope(self.engine) as db:
            insert_factory = (
                sqlite_insert
                if db.get_bind().dialect.name == "sqlite"
                else pg_insert
            )
            db.execute(
                insert_factory(WorkerLock)
                .values(id=self.worker_lock_id, worker_id=None, lease_until=None)
                .on_conflict_do_nothing(index_elements=[WorkerLock.id])
            )
            claimed = db.execute(
                update(WorkerLock)
                .where(
                    WorkerLock.id == self.worker_lock_id,
                    or_(
                        WorkerLock.worker_id == self.worker_id,
                        WorkerLock.worker_id.is_(None),
                        WorkerLock.lease_until.is_(None),
                        WorkerLock.lease_until <= now,
                    ),
                )
                .values(
                    worker_id=self.worker_id,
                    lease_until=now + self.WORKER_LEASE,
                )
            )
            return claimed.rowcount == 1

    def _has_valid_worker_lock(self, now: datetime):
        return exists().where(
            WorkerLock.id == self.worker_lock_id,
            WorkerLock.worker_id == self.worker_id,
            WorkerLock.lease_until.is_not(None),
            WorkerLock.lease_until > now,
        )

    def _renew_leases_in_session(self, db, run_id: str, now: datetime, *, require_operation=False) -> bool:
        # Credential failures may finish before obtaining an account lease.
        # During execution a late heartbeat must not revive a lost lease.
        operation = db.execute(
            update(AccountOperation)
            .where(AccountOperation.token == run_id, AccountOperation.kind == 'send',
                   AccountOperation.expires_at > now, self._has_valid_worker_lock(now))
            .values(expires_at=now + RUN_LEASE)
            .execution_options(synchronize_session=False)
        )
        if require_operation and operation.rowcount != 1:
            return False
        run = db.execute(
            update(TaskRun)
            .where(
                TaskRun.id == run_id,
                TaskRun.status == "running",
                TaskRun.worker_id == self.worker_id,
                self._has_valid_worker_lock(now),
            )
            .values(lease_until=now + RUN_LEASE)
            .execution_options(synchronize_session=False)
        )
        if run.rowcount != 1:
            return False
        worker = db.execute(
            update(WorkerLock)
            .where(
                WorkerLock.id == self.worker_lock_id,
                WorkerLock.worker_id == self.worker_id,
                WorkerLock.lease_until.is_not(None),
                WorkerLock.lease_until > now,
            )
            .values(lease_until=now + self.WORKER_LEASE)
            .execution_options(synchronize_session=False)
        )
        if worker.rowcount != 1:
            raise _LeaseOwnershipLost("global worker lease no longer owned")
        return True

    def _renew_leases(self, run_id: str, now: datetime) -> bool:
        try:
            with session_scope(self.engine) as db:
                return self._renew_leases_in_session(db, run_id, now, require_operation=True)
        except _LeaseOwnershipLost:
            return False

    async def _heartbeat(
        self,
        run_id: str,
        stopping: asyncio.Event,
        lease_lost: asyncio.Event,
        execution: asyncio.Task,
    ) -> None:
        while not stopping.is_set():
            try:
                await asyncio.wait_for(
                    stopping.wait(), timeout=self.HEARTBEAT_INTERVAL_SECONDS
                )
            except TimeoutError:
                try:
                    renewed = self._renew_leases(run_id, self._clock())
                except Exception:
                    logger.warning("worker lease heartbeat failed")
                    renewed = False
                if not renewed:
                    lease_lost.set()
                    if not execution.done():
                        execution.cancel()
                    return

    @staticmethod
    def _supports(executor, keyword):
        try:
            parameters = inspect.signature(executor.execute).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(p.name == keyword or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)

    def _record_receipt(self, run_id, value, *, account_id, target_uid):
        import json
        identifier = platform_message_id(value.get('message_id'))
        if not identifier and not value.get("confirmed", True):
            return
        with session_scope(self.engine) as db:
            run = db.get(TaskRun, run_id)
            if (run is None or run.worker_id != self.worker_id
                    or run.status != 'running' or run.submitted_at is None):
                return
            if not self._renew_leases_in_session(db, run_id, self._clock(), require_operation=True):
                return
            confirmed = value.get('confirmed', True)
            receipt = {'schema': 2, 'run_id': run.id, 'task_id': run.task_id,
                       'message_id': identifier, 'source': str(value.get('source', ''))[:32],
                       'confirmed_at' if confirmed else 'observed_at': self._clock().isoformat()}
            receipt.update(account_id=account_id, target_uid=target_uid)
            run.receipt_json = json.dumps(receipt, separators=(',', ':'))
            record_event(run, 'receipt', 'confirming',
                         '页面已显示发出，未取得可关联的消息编号' if not identifier else
                         '已取得可关联的平台消息回执' if confirmed else '已记录消息编号，等待核实发送结果')

    def _record_authenticated_identity(self, run_id, account_id, expected, uid, now):
        with session_scope(self.engine) as db:
            run = db.get(TaskRun, run_id)
            if run is None or run.status != "running" or run.worker_id != self.worker_id:
                raise _LeaseOwnershipLost()
            if run.lease_until is None or run.lease_until.replace(tzinfo=now.tzinfo) <= now:
                raise _LeaseOwnershipLost()
            AccountService(db, self.cipher, AuditService(db)).record_identity_if_current(account_id, expected, uid)

    def _mark_submitted(
        self, run_id: str, submitted_at: datetime | None = None
    ) -> None:
        checkpoint_time = submitted_at or self._clock()
        try:
            with session_scope(self.engine) as db:
                from spark_console.services.schedule_policy import blocked_for_run
                current = db.get(TaskRun, run_id)
                if current and blocked_for_run(db, current, checkpoint_time):
                    raise RuntimeError("schedule window closed")
                pending = db.get(TaskHealthRetry, run_id)
                if pending is not None:
                    from spark_console.health_retry import invalid_reason
                    retry_run = db.get(TaskRun, run_id)
                    if invalid_reason(db, retry_run, pending, checkpoint_time, require_valid=True):
                        raise RuntimeError("health retry is no longer eligible")
                updated = db.execute(
                    update(TaskRun)
                    .where(
                        TaskRun.id == run_id,
                        TaskRun.status == "running",
                        TaskRun.worker_id == self.worker_id,
                        self._has_valid_worker_lock(checkpoint_time),
                        exists().where(AccountOperation.token == run_id,
                            AccountOperation.kind == 'send', AccountOperation.expires_at > checkpoint_time),
                    )
                    .values(
                        stage="submitted",
                        submitted_at=checkpoint_time,
                        lease_until=checkpoint_time + RUN_LEASE,
                    )
                    .execution_options(synchronize_session=False)
                )
                if updated.rowcount != 1:
                    raise _LeaseOwnershipLost("task run lease no longer owned")
                current_run = db.get(TaskRun, run_id)
                if current_run is not None:
                    record_event(current_run, "submitted", "submitted", "消息已进入发送步骤", checkpoint_time)
                worker = db.execute(
                    update(WorkerLock)
                    .where(
                        WorkerLock.id == self.worker_lock_id,
                        WorkerLock.worker_id == self.worker_id,
                        WorkerLock.lease_until.is_not(None),
                        WorkerLock.lease_until > checkpoint_time,
                    )
                    .values(lease_until=checkpoint_time + self.WORKER_LEASE)
                    .execution_options(synchronize_session=False)
                )
                if worker.rowcount != 1:
                    raise _LeaseOwnershipLost("global worker lease no longer owned")
        except _LeaseOwnershipLost as error:
            raise RuntimeError("task run lease no longer owned") from error

    def _persist_result(
        self,
        run_id: str,
        result: ExecutionResult,
        finished_at: datetime,
        *,
        account_id: str | None = None,
        credential_snapshot: tuple[bytes, bytes, int] | None = None,
    ):
        try:
            with session_scope(self.engine) as db:
                if not self._renew_leases_in_session(db, run_id, finished_at):
                    return None
                run = db.get(TaskRun, run_id)
                if (
                    run is None
                    or run.worker_id != self.worker_id
                    or run.status != "running"
                ):
                    return None
                task = db.get(SparkTask, run.task_id)
                if task is None:
                    return finish_run(
                        run,
                        "failed",
                        result.stage,
                        finished_at,
                        "task_deleted_during_run",
                        "任务执行期间已被删除",
                    )
                if getattr(result, 'diagnostics', None):
                    from spark_console.execution_diagnostics import encode
                    from spark_console.run_events import record
                    record(run, 'diagnostic', result.stage, encode(result.diagnostics), now=finished_at)
                account_service = AccountService(db, self.cipher, AuditService(db))
                avatars = getattr(result, "contact_avatars", {})
                contacts = getattr(result, "contacts", ())
                streaks = getattr(result, "streaks", ())
                if result.success and (avatars or contacts or streaks) and account_id and credential_snapshot:
                    current_account = db.get(DouyinAccount, account_id)
                    if (
                        current_account is not None
                        and task.douyin_account_id == account_id
                        and (current_account.encrypted_cookies, current_account.cookie_nonce,
                             current_account.cookie_version) == credential_snapshot
                    ):
                        try:
                            with db.begin_nested():
                                if avatars:
                                    account_service.sync_contact_avatars(account_id, avatars)
                                if (contacts or streaks) and result.stage in (ExecutionStage.COMPLETE, ExecutionStage.SUBMITTED):
                                    from spark_console.services.directory import refresh_known_contacts
                                    refresh_known_contacts(db, account_id, contacts, streaks)
                        except Exception:
                            logger.warning("optional directory refresh was not persisted")
                refreshed_state = getattr(result, "refreshed_storage_state", None)
                if (
                    result.success
                    and account_id
                    and credential_snapshot
                    and isinstance(refreshed_state, dict)
                ):
                    try:
                        account_service.record_verified(
                            account_id,
                            expected_ciphertext=credential_snapshot[0],
                            expected_nonce=credential_snapshot[1],
                            expected_version=credential_snapshot[2],
                            storage_state=refreshed_state,
                        )
                    except Exception:
                        logger.warning(
                            "successful send credential refresh was not persisted"
                        )
                    finally:
                        refreshed_state.clear()

                crossed_submit_boundary = (
                    run.submitted_at is not None or result.stage == "submitted"
                )
                if crossed_submit_boundary and (
                    not result.success or result.stage == "submitted"
                ):
                    if result.stage == "submitted":
                        error_code = (
                            result.error_code
                            or "delivery_confirmation_unavailable"
                        )
                        error_summary = (
                            result.error_summary
                            or "消息已提交，但页面未能二次确认"
                        )
                    else:
                        error_code = "delivery_confirmation_unavailable"
                        error_summary = "消息已提交，但执行器中断，未自动重复发送"
                    finished_run = finish_run(
                        run,
                        "submitted_unconfirmed",
                        "submitted",
                        finished_at,
                        error_code,
                        error_summary,
                    )

                    if run.receipt_json:
                        try:
                            with db.begin_nested():
                                from spark_console.services.probes import queue_receipt_check
                                queue_receipt_check(db, run, task, finished_at)
                        except Exception:
                            logger.warning("optional read-only receipt check not queued")
                    return finished_run

                if not crossed_submit_boundary and not result.success:
                    from spark_console.services.schedule_policy import blocked_for_run
                    skip = blocked_for_run(db, run, finished_at)
                    if skip:
                        return finish_run(run, "skipped", "user_skip", finished_at, *skip)
                from spark_console.run_attempts import save as save_attempt
                save_attempt(run, "success" if result.success else "failed", result.stage,
                             finished_at, result.error_summary)
                health_recorded = False
                if (
                    (result.health_state or result.error_code == "cookie_invalid")
                    and account_id
                    and credential_snapshot
                ):
                    from spark_console.services.account_health import record
                    health_recorded = record(db, account_id, credential_snapshot, result.health_state or 'temporary',
                        result.health_reason or '登录检测报告异常，尚未复核', now=finished_at)
                if (not result.success and result.stage == "authenticating"
                    and result.error_code == "account_health_pending"
                    and result.health_state == "temporary" and health_recorded):
                    from spark_console.health_retry import queue
                    return queue(db, task, run, finished_at, result.error_summary or "临时登录检测异常")
                pending = db.get(TaskHealthRetry, run.id)
                if pending is not None and not result.success:
                    from spark_console.health_retry import invalid_reason
                    invalid = invalid_reason(db, run, pending, finished_at)
                    if invalid:
                        return finish_run(run, "failed", result.stage, finished_at, *invalid)
                if not result.success and result.retryable and pending is None:
                    retry = self._schedule_retry(
                        db,
                        task,
                        run,
                        finished_at,
                        result.stage,
                        error_code=result.error_code,
                    )
                    if retry is not None:
                        return retry
                return finish_run(
                    run,
                    "success" if result.success else "failed",
                    result.stage,
                    finished_at,
                    result.error_code,
                    result.error_summary,
                )
        except _LeaseOwnershipLost:
            return None

    def _finish_claimed(
        self,
        run_id: str,
        status: str,
        stage: str,
        now: datetime,
        error_code: str | None = None,
        error_summary: str | None = None,
    ):
        try:
            with session_scope(self.engine) as db:
                if not self._renew_leases_in_session(db, run_id, now):
                    return None
                run = db.get(TaskRun, run_id)
                if (
                    run is None
                    or run.worker_id != self.worker_id
                    or run.status != "running"
                ):
                    return None
                return finish_run(
                    run,
                    status,
                    stage,
                    now,
                    error_code,
                    error_summary,
                )
        except _LeaseOwnershipLost:
            return None

    @staticmethod
    def _clear_cookie_payload(cookies: bytearray | None) -> None:
        if cookies is None:
            return
        cookies[:] = b"\0" * len(cookies)
        cookies.clear()

    def _schedule_retry(self, db, task, run, now, stage, error_code=None):
        delays = (
            self.TARGET_RETRY_DELAYS
            if error_code in {"target_not_found", "conversation_not_opened"}
            else self.RETRY_DELAYS
        )
        if run.attempt > len(delays):
            return None
        delay = delays[run.attempt - 1]
        retry_after = now + delay
        from spark_console.services.schedule_policy import blocked_for_run
        if blocked_for_run(db, run, retry_after):
            return None
        minutes = int(delay.total_seconds() // 60)
        task.next_run_at = retry_after
        if error_code in {"target_not_found", "conversation_not_opened"}:
            error_code_value = f"target_retry_scheduled_{minutes}m"
            summary = f"好友聊天窗口暂时未就绪，已安排 {minutes} 分钟后重试（仍未发送消息）"
        else:
            error_code_value = f"retry_scheduled_{minutes}m"
            summary = f"发送前遇到临时故障，已安排 {minutes} 分钟后重试"
        return finish_run(
            run,
            "retrying",
            stage,
            now,
            error_code_value,
            summary,
            retry_after=retry_after,
        )


async def run_loop() -> None:
    settings = Settings.from_env(os.environ, service='worker')
    engine = create_engine_for(settings)
    create_schema(engine)
    worker = Worker(settings, engine, clock_offset_seconds=float(os.environ.get("SPARK_CLOCK_OFFSET_SECONDS", "0")))
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stopping.set)
        except NotImplementedError:
            pass
    await dispatch_sends(worker, stopping)


async def dispatch_sends(worker, stopping, *, budget=None, executor_factory=DouyinExecutor):
    """One shard owner, one executor per slot, one DB operation lease per account."""
    maximum = worker.settings.worker_concurrency
    budget = budget or BrowserBudget(maximum, sending=True)
    slots = [worker.executor] + [executor_factory() for _ in range(maximum - 1)]
    active = {}
    shutdown = asyncio.create_task(stopping.wait())
    next_poll = 0.0
    previous_limit = None
    loop = asyncio.get_running_loop()
    try:
        while not stopping.is_set():
            for index, job in list(active.items()):
                if not job.done():
                    continue
                del active[index]
                try:
                    processed = job.result()
                except asyncio.CancelledError:
                    processed = None
                except Exception as error:
                    logger.error("worker iteration failed exception=%s", type(error).__name__)
                    processed = None
                if processed is not None:
                    next_poll = 0.0
                elif next_poll != 0.0:
                    next_poll = loop.time() + worker.settings.worker_poll_seconds

            limit = budget.limit()
            if limit != previous_limit:
                logger.info("worker browser limit=%d maximum=%d active=%d", limit, maximum, len(active))
                previous_limit = limit
            idle = [i for i in range(maximum) if i not in active]
            keep = max(0, limit - len(active))
            for index in idle[:keep]:
                await slots[index].close_idle_session()
            # An active send can occupy a high-numbered slot when the limit
            # falls. Release spare browsers regardless of their slot number.
            for index in idle[keep:]:
                await slots[index].close_session()
            now = loop.time()
            if len(active) < limit and now >= next_poll and not stopping.is_set():
                index = idle[0]
                # Ramp up one at a time. run_once acquires the per-account lease
                # before its first browser await, so a sibling cannot race it.
                active[index] = asyncio.create_task(worker.run_once(executor=slots[index]))
                next_poll = now + 1
            wait = min(1.0, max(0.05, next_poll - loop.time())) if len(active) < limit else 1.0
            await asyncio.wait([shutdown, *active.values()], timeout=wait, return_when=asyncio.FIRST_COMPLETED)
    finally:
        shutdown.cancel()
        # SIGTERM stops admission while letting a dispatched send finish its receipt.
        await asyncio.gather(shutdown, *active.values(), return_exceptions=True)
        await asyncio.gather(*(executor.close_session() for executor in slots))


if __name__ == "__main__":
    asyncio.run(run_loop())
