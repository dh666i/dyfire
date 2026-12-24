import asyncio,json
from datetime import timedelta,timezone
from uuid import uuid4
from sqlalchemy import select,update,delete,func,or_,and_
from spark_console.models import (TaskProbe,SparkTask,SparkTaskTargetIdentity,TaskRun,DouyinAccount,DouyinAccountIdentity,User,AccountOperation,utc_now)
from spark_console.db import session_scope
from spark_console.services import NotFound,Conflict,ValidationError
from spark_console.services.audits import AuditService
from spark_console.receipts import platform_message_id
from spark_console.services.accounts import AccountService
from spark_console.services.account_health import acquire,release,snapshot,is_relogging


def patrol_revision(stamp):
    # SQLite returns UTC timestamps without an offset after a reload.
    return stamp.replace(tzinfo=timezone.utc).isoformat() if stamp.tzinfo is None else stamp.astimezone(timezone.utc).isoformat()


def patrol_targets_current(db, account_id, targets):
    ids = [item['task_id'] for item in targets]
    rows = db.execute(select(SparkTask, SparkTaskTargetIdentity.sec_uid)
                      .outerjoin(SparkTaskTargetIdentity, SparkTaskTargetIdentity.task_id == SparkTask.id)
                      .where(SparkTask.id.in_(ids), SparkTask.enabled.is_(True),
                             SparkTask.douyin_account_id == account_id))
    current = {task.id: (patrol_revision(task.updated_at), uid or '') for task, uid in rows}
    return all(current.get(item['task_id']) == (item['revision'], item['sec_uid']) for item in targets)


def view(row):
    result=json.loads(row.result_json) if row.result_json and row.status not in ('queued','running') else None
    return {'id':row.id,'task_id':row.task_id,'run_id':row.run_id,'kind':row.kind,'status':row.status,'result':result,
            'created_at':row.created_at.replace(tzinfo=timezone.utc).isoformat(),
            'status_url':'/api/task-probes/'+row.id}


def queue(db,user,task_id,*,run_id=None):
    task=db.get(SparkTask,task_id)
    if task is None or (user.role!='admin' and task.owner_user_id!=user.id):raise NotFound('任务不存在')
    account=db.get(DouyinAccount,task.douyin_account_id) if task.douyin_account_id else None
    if account is None or account.owner_user_id!=task.owner_user_id:raise ValidationError('请先绑定发送账号')
    if run_id:
        run=db.get(TaskRun,run_id)
        if run is None or run.task_id!=task.id or run.status!='submitted_unconfirmed':raise ValidationError('此记录无需结果核对')
    recent=db.scalar(select(TaskProbe).where(TaskProbe.kind==('reconcile' if run_id else 'selfcheck'),TaskProbe.task_id==task.id,TaskProbe.run_id==run_id,TaskProbe.created_at>utc_now()-timedelta(minutes=2)).order_by(TaskProbe.created_at.desc()).limit(1))
    if recent:
        if run_id and recent.status == 'queued':
            payload = json.loads(recent.result_json or '{}')
            if payload.pop('automatic', False):
                payload.pop('not_before', None)
                payload['revision'] = task.updated_at.isoformat()
                recent.actor_id = user.id
                recent.result_json = json.dumps(payload)
                AuditService(db).write(user.id, 'run.check_requested', 'task_run', run_id)
        return recent
    active=db.scalar(select(TaskProbe.id).join(SparkTask,TaskProbe.task_id==SparkTask.id).where(
        SparkTask.douyin_account_id==account.id,TaskProbe.status.in_(('queued','running'))).limit(1))
    if active:raise Conflict('该账号已有检查正在等待或执行，请先查看检查结果')
    row=TaskProbe(task_id=task.id,owner_id=task.owner_user_id,actor_id=user.id,run_id=run_id,
        kind='reconcile' if run_id else 'selfcheck',result_json=json.dumps({'revision':task.updated_at.isoformat()}))
    db.add(row);db.flush();AuditService(db).write(user.id,'task.probe_requested','task_probe',row.id)
    return row


def _account_patrols(owner_id, account_id):
    return select(TaskProbe).join(SparkTask,SparkTask.id==TaskProbe.task_id).where(
        TaskProbe.kind=='patrol', TaskProbe.owner_id==owner_id, SparkTask.owner_user_id==owner_id,
        or_(TaskProbe.patrol_account_id==account_id,and_(TaskProbe.patrol_account_id.is_(None),SparkTask.douyin_account_id==account_id)))


def patrol_history(db,user,account_id):
    account=db.get(DouyinAccount,account_id)
    if account is None or account.owner_user_id!=user.id:
        raise NotFound('抖音账号不存在')
    statement = _account_patrols(user.id, account_id)
    latest = db.scalar(statement.order_by(TaskProbe.created_at.desc(),TaskProbe.id.desc()).limit(1))
    if latest is None:
        return {'latest':None,'items':[]}
    batches = db.scalars(statement.where(TaskProbe.patrol_id==latest.patrol_id).order_by(
        TaskProbe.created_at,TaskProbe.id)) if latest.patrol_id else [latest]
    checked = {}
    last_result = {}
    timestamp = None
    for batch in batches:
        if batch.status != 'succeeded':
            continue
        last_result = json.loads(batch.result_json or '{}')
        timestamp = batch.finished_at
        for item in last_result.get('items', []):
            if item.get('state')=='ready' and item.get('match')!='identity':
                item = {**item,'state':'attention','summary':'历史巡查未记录匹配方式，请重新核对'}
            checked[item['task_id']] = item
    items=list(checked.values())
    newest=view(latest)
    # Older clients use the batch poll endpoint; this overview only needs its status.
    newest.pop('result', None)
    error=json.loads(latest.result_json or '{}').get('summary') if latest.status=='failed' else ''
    return {'latest':newest,'patrol_id':latest.patrol_id,'items':items,'checked':len(items),
            'checked_at':patrol_revision(timestamp) if timestamp else None,'error':error,
            'remaining':last_result.get('remaining',0),'next_cursor':last_result.get('next_cursor','')}


def queue_account_patrol(db,user,account_id,*,cursor='',batch_size=10,patrol_id=None):
    account=db.scalar(select(DouyinAccount).where(DouyinAccount.id==account_id,DouyinAccount.owner_user_id==user.id).with_for_update())
    if account is None or account.owner_user_id!=user.id:raise NotFound('抖音账号不存在')
    if account.validation_state!='valid' or is_relogging(db,account.id):raise Conflict('账号需要先恢复正常登录状态')
    active=db.scalar(select(TaskProbe.id).join(SparkTask,TaskProbe.task_id==SparkTask.id).where(
        SparkTask.douyin_account_id==account.id,TaskProbe.status.in_(('queued','running'))).limit(1))
    if active:raise Conflict('该账号已有自检或巡查正在等待或执行，请先查看结果')
    if cursor:
        history=patrol_history(db,user,account_id)
        if (not history.get('latest') or history['next_cursor']!=cursor or not history['remaining']
                or (patrol_id and history['patrol_id']!=patrol_id)):
            raise Conflict('巡查进度已变化，请刷新后继续')
        patrol_id=history['patrol_id']
        if not patrol_id:
            previous = db.get(TaskProbe, history['latest']['id'])
            patrol_id = previous.patrol_id = previous.id
            previous.patrol_account_id = account.id
    else:
        patrol_id=str(uuid4())
    criteria=[SparkTask.owner_user_id==user.id,SparkTask.douyin_account_id==account.id,SparkTask.enabled.is_(True)]
    total=db.scalar(select(func.count()).select_from(SparkTask).where(*criteria))
    batch_query=select(SparkTask).where(*criteria)
    checked_before=0
    if cursor:
        batch_query=batch_query.where(SparkTask.id>cursor)
        checked_before=db.scalar(select(func.count(SparkTask.id)).where(*criteria,SparkTask.id<=cursor)) or 0
    batch=db.scalars(batch_query.order_by(SparkTask.id).limit(batch_size)).all()
    if not batch:raise ValidationError('该账号没有待巡查的启用任务')
    targets=[]
    for task in batch:
        binding=db.get(SparkTaskTargetIdentity,task.id)
        targets.append({'task_id':task.id,'revision':patrol_revision(task.updated_at),
            'name':task.target_name,'sec_uid':binding.sec_uid if binding else '',
            'kind':task.message_kind})
    row=TaskProbe(task_id=batch[0].id,owner_id=user.id,actor_id=user.id,kind='patrol',
        patrol_id=patrol_id,patrol_account_id=account.id,
        result_json=json.dumps({'revision':batch[0].updated_at.isoformat(),'targets':targets,
            'cursor':cursor,'next_cursor':batch[-1].id,'total':total,'checked_before':checked_before,
            'has_more':checked_before+len(batch)<total},ensure_ascii=False))
    db.add(row);db.flush();AuditService(db).write(user.id,'account.preflight_requested','douyin_account',account.id,
        detail=f'count={len(batch)},total={total}')
    return row


def can_reconcile(db, run, task):
    if not run or run.status != 'submitted_unconfirmed' or not run.receipt_json or not task:
        return False
    binding = db.get(SparkTaskTargetIdentity, task.id)
    return bool(binding and _receipt_id(run, task, binding.sec_uid))


def queue_receipt_check(db, run, task, now):
    """One deferred read for a fresh, identity-bound receipt. No retries."""
    if not can_reconcile(db, run, task):
        return False
    receipt = json.loads(run.receipt_json)
    if receipt.get('schema') != 2 or not receipt.get('observed_at'):
        return False
    if db.scalar(select(TaskProbe.id).where(TaskProbe.run_id == run.id).limit(1)):
        return False
    account = db.get(DouyinAccount, task.douyin_account_id)
    identity = db.get(DouyinAccountIdentity, task.douyin_account_id)
    if not account or account.validation_state != 'valid' or not identity or not identity.douyin_user_id:
        return False
    db.add(TaskProbe(task_id=task.id, run_id=run.id, owner_id=task.owner_user_id, kind='reconcile',
                     created_at=now, result_json=json.dumps({'revision':patrol_revision(task.updated_at),
                     'automatic': True, 'not_before':(now+timedelta(seconds=60)).timestamp()})))
    return True


def _receipt_id(run, task, uid):
    if not run or run.task_id != task.id or not uid or not run.receipt_json:
        return None
    try:
        receipt = json.loads(run.receipt_json)
    except (TypeError, ValueError):
        return None
    if (not isinstance(receipt, dict) or receipt.get('run_id') != run.id
            or receipt.get('task_id') != task.id or receipt.get('schema', 1) not in (1, 2)):
        return None
    # Existing v1 records have no account/target binding. Never downgrade
    # a partially written v2 receipt to the v1 rules.
    if receipt.get('schema') == 2 or 'target_uid' in receipt or 'account_id' in receipt:
        if receipt.get('account_id') != task.douyin_account_id or receipt.get('target_uid') != uid:
            return None
    return platform_message_id(receipt.get('message_id'))


async def process(engine,cipher,reader=None):
    from spark_console.read_only_probe import inspect_task
    now=utc_now();raw=None;identifier=None;account_id=None
    with session_scope(engine) as db:
        db.execute(update(TaskProbe).where(TaskProbe.status=='queued',TaskProbe.created_at<now-timedelta(minutes=15)).values(status='failed',finished_at=now,result_json=json.dumps({'summary':'账号忙碌，自检等待已结束；可在任务空闲时重新发起，未发送消息'})))
        db.execute(update(TaskProbe).where(TaskProbe.status=='running',TaskProbe.started_at<now-timedelta(minutes=4)).values(status='failed',finished_at=now,result_json=json.dumps({'summary':'自检进程已中断，未发送消息'})))
        db.execute(delete(TaskProbe).where(TaskProbe.finished_at<now-timedelta(days=30)))
        candidates=db.scalars(select(TaskProbe).where(TaskProbe.status=='queued').order_by(TaskProbe.created_at,TaskProbe.id).limit(100)).all()
        for row in candidates:
            task=db.get(SparkTask,row.task_id);account=db.get(DouyinAccount,task.douyin_account_id) if task and task.douyin_account_id else None
            user=db.get(User,row.owner_id)
            payload=json.loads(row.result_json or '{}')
            if payload.get('automatic') and payload.get('not_before', 0) > now.timestamp():
                continue
            patrol_targets=payload.get('targets',[]) if row.kind=='patrol' else []
            if not task or not account or account.owner_user_id!=task.owner_user_id or not user or user.status!='active' or (row.kind!='patrol' and payload.get('revision')!=(patrol_revision(task.updated_at) if payload.get('automatic') else task.updated_at.isoformat())) or (row.kind=='patrol' and not patrol_targets):
                row.status='failed';row.finished_at=now;row.result_json=json.dumps({'summary':'任务或账号已变化，请重新发起自检'});return True
            lease_seconds = 240 if row.kind == 'patrol' else 180
            imminent=db.scalar(select(SparkTask.id).where(SparkTask.douyin_account_id==account.id,SparkTask.enabled.is_(True),SparkTask.next_run_at<=now+timedelta(seconds=lease_seconds)).limit(1))
            if imminent or is_relogging(db,account.id):continue
            if row.kind == 'patrol' and (account.validation_state != 'valid' or not patrol_targets_current(db,account.id,patrol_targets)):
                row.status='failed';row.finished_at=now;row.result_json=json.dumps({'error_code':'context_changed','summary':'账号或任务已变化，请重新巡查'})
                return True
            if not acquire(db,account.id,row.id,'probe',now,lease_seconds):continue
            changed=db.execute(update(TaskProbe).where(TaskProbe.id==row.id,TaskProbe.status=='queued').values(status='running',started_at=now)).rowcount
            if not changed:release(db,account.id,row.id);return False
            break
        else:return False
        identifier,account_id=row.id,account.id;expected=snapshot(account)
        binding=db.get(SparkTaskTargetIdentity,task.id);uid=binding.sec_uid if binding else ''
        identity=db.get(DouyinAccountIdentity,account.id)
        run=db.get(TaskRun,row.run_id) if row.run_id else None
        msg_id = _receipt_id(run, task, uid)
        if payload.get("automatic") and row.kind == "reconcile" and (
                not msg_id or not run or run.status != "submitted_unconfirmed" or
                not identity or not identity.douyin_user_id or account.validation_state != "valid"):
            row.status = "failed"
            row.finished_at = now
            row.result_json = json.dumps({"error_code":"context_changed","summary":"账号、好友或回执已变化，未执行自动核对"})
            release(db, account_id, identifier)
            return True
        try:
            raw=AccountService(db,cipher,AuditService(db)).decrypt_for_worker(account.id)
        except Exception:
            row.status='failed';row.finished_at=utc_now()
            row.result_json=json.dumps({'error_code':'credential_unavailable','summary':'无法读取账号凭据，请在账号页面复核；未发送消息'})
            release(db,account_id,identifier)
            return True
        args=(account.cookie_version,task.target_name,uid,task.message_kind)
        task_revision=task.updated_at
        expected_uid=identity.douyin_user_id if identity else None
    try:
        if row.kind=='patrol':
            from spark_console.read_only_probe import inspect_account_tasks
            result=await asyncio.wait_for((reader or inspect_account_tasks)(raw,account.cookie_version,payload.get('targets',[]),expected_user_id=expected_uid),timeout=210)
        else:
            result=await asyncio.wait_for((reader or inspect_task)(raw,*args,message_id=msg_id,expected_user_id=expected_uid),timeout=150)
        with session_scope(engine) as db:
            row=db.get(TaskProbe,identifier);account=db.get(DouyinAccount,account_id)
            if row is None or row.status!='running':return True
            lease=db.get(AccountOperation,account_id)
            task=db.get(SparkTask,row.task_id)
            revisions_match=row.kind!='patrol' or (account is not None and account.validation_state=='valid' and patrol_targets_current(db,account_id,patrol_targets))
            if not task or (row.kind!='patrol' and task.updated_at!=task_revision) or not revisions_match or not account or snapshot(account)!=expected or lease is None or lease.token!=identifier or lease.expires_at.replace(tzinfo=timezone.utc)<=utc_now():
                result={'error_code':'context_changed','summary':'账号或操作已变化，自检结果未应用'}
            if row.kind=='patrol':
                checked=payload.get('checked_before',0)+len(payload.get('targets',[]))
                result.update(cursor=payload.get('cursor',''),next_cursor=payload.get('next_cursor',''),
                    total=payload.get('total',len(payload.get('targets',[]))),checked=checked,
                    remaining=max(0,payload.get('total',checked)-checked),has_more=payload.get('has_more',False))
            if row.kind=='reconcile':
                run=db.get(TaskRun,row.run_id)
                binding = db.get(SparkTaskTargetIdentity, row.task_id)
                if msg_id and (not task or task.douyin_account_id != account_id or not binding
                               or binding.sec_uid != uid or _receipt_id(run, task, uid) != msg_id):
                    result = {'error_code': 'context_changed', 'summary': '账号、好友或回执已变化，核对结果未应用'}
                if run and run.status=='submitted_unconfirmed' and msg_id and not result.get('error_code') and result.get('delivery')=='message_id_found' and result.get('checks',{}).get('identity') and result.get('checks',{}).get('stable_target'):
                    from spark_console.scheduler import finish_run
                    finish_run(run,'success','reconciled',utc_now());AuditService(db).write(row.actor_id,'run.reconciled','task_run',run.id)
                    result['summary']='已通过原目标会话中的平台消息编号核对，未重新发送消息'
                elif not result.get('error_code'):result['summary']='未取得足够的可关联证据，保留待核实；未重新发送消息'
            row.status='failed' if result.get('error_code') else 'succeeded';row.result_json=json.dumps(result,ensure_ascii=False);row.finished_at=utc_now()
    except asyncio.CancelledError:
        with session_scope(engine) as db:
            row=db.get(TaskProbe,identifier)
            if row and row.status=='running':
                row.status='failed';row.finished_at=utc_now()
                row.result_json=json.dumps({'error_code':'interrupted','summary':'检查进程中断，未发送消息，可重新发起检查'})
        raise
    except Exception as error:
        with session_scope(engine) as db:
            row=db.get(TaskProbe,identifier)
            if row:row.status='failed';row.result_json=json.dumps({'error_code':type(error).__name__,'summary':'自检未完成，未发送消息'});row.finished_at=utc_now()
    finally:
        if raw is not None:raw[:]=b'\0'*len(raw);raw.clear()
        with session_scope(engine) as db:release(db,account_id,identifier)
    return True
