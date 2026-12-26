"""User-scoped inbox derived from existing facts, without external delivery."""
import hashlib
from urllib.parse import quote
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select,func,or_,and_
from spark_console.delivery_health import delivery_result
from spark_console.models import AuditEvent,DouyinAccount,DouyinContactIdentity,DouyinStreakMilestone,SparkTask,TaskRun,UserSubscription

INBOX_ACCOUNT_LIMIT = 100
INBOX_READ_EVENT_LIMIT = 1000

def entries(db,user_id, *, history=None):
    since=datetime.now(timezone.utc)-timedelta(days=7)
    result=[]
    def add(key,title,detail,url,at,tone='warning',priority=3):
        category = {'account':'account_alert', 'recovered':'account_recovered', 'expiry':'expiry',
                    'delivery-quality':'account_recovered' if tone=='success' else 'account_alert',
                    'run':'task_failed' if tone!='success' else None}.get(key.split(':',1)[0])
        result.append(dict(category=category, id=hashlib.sha256(key.encode()).hexdigest()[:36],title=title,detail=detail,url=url,at=at,tone=tone,priority=priority))
    from spark_console.models import User, TaskRunEvent
    if db.scalar(select(User.role).where(User.id == user_id)) == 'admin':
        from spark_console.delivery_health import monitoring_state, summary
        from spark_console.ops_history import delivery_incident
        quality = summary(db)
        generation, opened, resolved = delivery_incident(history) or (0, None, None)
        active = opened is not None and resolved is None
        observing = monitoring_state(quality) == 'observing'
        if quality['status'] == 'degraded' or (active and observing):
            if not active:
                # The UI may see the first bad result before the next monitor tick.
                generation += 1
                opened = int(datetime.now(timezone.utc).timestamp())
            detail = ("近期样本不足，继续观察。已有待核实消息请勿重复发送。" if observing else
                      f"近 24 小时有 {quality['unconfirmed']} 条待核实，{quality['failed']} 条明确失败。请查看业务概览。")
            add(f'delivery-quality:open:{generation}', '发送质量观察中' if observing else '发送质量异常',
                detail, '/admin/overview', datetime.fromtimestamp(opened, timezone.utc), priority=0)
        elif not observing and resolved is not None and resolved >= since.timestamp():
            add(f'delivery-quality:resolved:{generation}', '发送质量已恢复',
                '发送质量已回到正常范围。此前待核实的消息仍需单独核对。',
                '/admin/overview', datetime.fromtimestamp(resolved, timezone.utc), 'success', priority=2)
    accounts=db.scalars(select(DouyinAccount).where(
        DouyinAccount.owner_user_id==user_id,
        DouyinAccount.validation_state.in_(('temporary','verification','invalid')),
    ).order_by(DouyinAccount.updated_at.desc(), DouyinAccount.id)
        .limit(INBOX_ACCOUNT_LIMIT)).all()
    account_impacts=dict(db.execute(select(SparkTask.douyin_account_id,func.count(SparkTask.id)).where(
        SparkTask.douyin_account_id.in_([a.id for a in accounts]),SparkTask.enabled.is_(True)
    ).group_by(SparkTask.douyin_account_id)).all()) if accounts else {}
    for a in accounts:
        if a.validation_state in ('temporary','verification','invalid'):
            label={'temporary':'暂时无法确认','verification':'需要本人验证','invalid':'需要重新登录'}[a.validation_state]
            detail=f"{account_impacts.get(a.id,0)} 个启用任务受影响。相关计划等待账号恢复；系统不会代填密码或验证码。"
            add('account:'+a.id+':'+a.validation_state+':'+str(a.last_verified_at),a.display_name+' · '+label,detail,'/accounts#account-'+quote(a.id,safe=''),a.updated_at,priority=0)
    events=db.scalars(select(AuditEvent).where(AuditEvent.actor_user_id==user_id,AuditEvent.action.like('account.health.%'),AuditEvent.created_at>=since).order_by(AuditEvent.created_at.desc()).limit(500)).all()
    previous={}; recovered={}
    for event in reversed(events):
        state=event.action.rsplit('.',1)[-1]
        if state=='valid' and previous.get(event.resource_id) in ('temporary','verification','invalid'):recovered[event.resource_id]=event
        previous[event.resource_id]=state
    recovered_ids = list(recovered)[:INBOX_ACCOUNT_LIMIT]
    if recovered_ids:
        recovered_accounts = db.scalars(select(DouyinAccount).where(
            DouyinAccount.owner_user_id==user_id,
            DouyinAccount.validation_state=='valid',
            DouyinAccount.id.in_(recovered_ids),
        )).all()
        for a in recovered_accounts:
            e=recovered[a.id];add('recovered:'+str(e.id),a.display_name+' · 已恢复','账号已恢复正常，后续计划继续执行，不补发历史消息。','/accounts#account-'+quote(a.id,safe=''),e.created_at,'success',priority=4)
    rows=db.execute(select(TaskRun,SparkTask,DouyinAccount.display_name).select_from(TaskRun)
        .join(SparkTask,SparkTask.id==TaskRun.task_id).outerjoin(DouyinAccount,DouyinAccount.id==SparkTask.douyin_account_id)
        .where(delivery_result(), SparkTask.owner_user_id==user_id,TaskRun.scheduled_for>=since,
               or_(TaskRun.status.in_(['failed','submitted_unconfirmed']),
                   and_(TaskRun.status=='success',TaskRun.stage=='reconciled')))
        .order_by(TaskRun.scheduled_for.desc(),TaskRun.id.desc()).limit(500)).all()
    pending_ids = [run.id for run, _, _ in rows if run.status == 'submitted_unconfirmed']
    latest = dict(db.execute(select(TaskRunEvent.run_id, TaskRunEvent.event)
        .where(TaskRunEvent.run_id.in_(pending_ids), TaskRunEvent.event.in_(('owner_checked','owner_unchecked')))
        .order_by(TaskRunEvent.sequence)).all()) if pending_ids else {}
    groups={}
    for run,task,account_name in rows:
        if latest.get(run.id) == 'owner_checked':
            continue
        key=(task.id,run.status)
        if key not in groups:groups[key]=[run,task,account_name,0]
        groups[key][3]+=1
    for run,task,account_name,count in groups.values():
        pending=run.status=='submitted_unconfirmed'
        scheduled=run.scheduled_for
        if scheduled.tzinfo is None:
            scheduled=scheduled.replace(tzinfo=timezone.utc)
        local_day=scheduled.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        run_url='/runs?run_id='+quote(run.id,safe='')
        account_label=(account_name+' · ') if account_name else ''
        title=account_label+task.target_name+(' · 发送待确认' if pending else ' · 执行异常')
        detail=f"{local_day} 北京时间 · 最近七天同类记录 {count} 条。"+('先查看这次执行明细并核对聊天记录，不要直接重发。' if pending else '打开这次执行明细查看失败原因和下一步。')
        if run.status=='success':
            add('run:'+run.id,account_label+task.target_name+' · 已核实 · 已发出',
                '已在原目标会话核对到这次发送。',run_url,run.scheduled_for,'success',priority=4)
        else:
            add('run:'+run.id,title,detail,run_url,run.scheduled_for,priority=1 if pending else 2)
    milestone_rows=db.execute(select(DouyinStreakMilestone,DouyinAccount,DouyinContactIdentity).join(
        DouyinAccount,DouyinAccount.id==DouyinStreakMilestone.account_id
    ).outerjoin(DouyinContactIdentity,(DouyinContactIdentity.account_id==DouyinStreakMilestone.account_id)&
        (DouyinContactIdentity.sec_uid==DouyinStreakMilestone.sec_uid)
    ).where(DouyinAccount.owner_user_id==user_id,DouyinStreakMilestone.observed_at>=since
    ).order_by(DouyinStreakMilestone.observed_at.desc(),DouyinStreakMilestone.days.desc()).limit(200)).all()
    by_relationship={}
    for milestone,account,contact in milestone_rows:
        key=(account.id,milestone.sec_uid)
        by_relationship.setdefault(key,[]).append((milestone,account,contact))
    for values in by_relationship.values():
        crossed=[item for item in values if item[0].kind=='crossed']
        selected=crossed or [max(values,key=lambda item:item[0].days)]
        for milestone,account,contact in selected:
            name=(contact.remark_name or contact.nickname) if contact else None
            name=name or '好友'
            observed=milestone.kind=='first_observed'
            title=f'{name} · {milestone.days} 天火花里程碑'
            detail=(f'抖音平台首次读取到 {milestone.days} 天；实际达到日期未知。' if observed
                    else f'抖音平台观测到火花天数跨过 {milestone.days} 天。')
            url='/studio?'+ 'account='+quote(account.id,safe='')+'&spark='+quote(milestone.sec_uid,safe='')
            add(f'spark-milestone:{account.id}:{milestone.sec_uid}:{milestone.days}',title,detail,url,milestone.observed_at,'success',priority=5)
    sub=db.get(UserSubscription,user_id)
    if sub and sub.valid_until and sub.valid_until.replace(tzinfo=timezone.utc)<datetime.now(timezone.utc)+timedelta(days=3):
        add('expiry:'+sub.valid_until.isoformat(),'会员到期提醒','请查看有效期与额度；到期后保留 1 个好友任务，其余任务暂不执行。','/subscription',sub.valid_until,priority=6)
    notification_ids = [item['id'] for item in result]
    read = set()
    if notification_ids:
        read=set(db.scalars(select(AuditEvent.resource_id).where(
            AuditEvent.actor_user_id==user_id,
            AuditEvent.action=='inbox.read',
            or_(AuditEvent.created_at>=since, AuditEvent.resource_id.in_(
                [item['id'] for item in result if item['url']=='/admin/overview'])),
            AuditEvent.resource_id.in_(notification_ids),
        ).order_by(AuditEvent.created_at.desc()).limit(INBOX_READ_EVENT_LIMIT)).all())
    for item in result:item['read']=item['id'] in read
    ordered=sorted(result,key=lambda e:(e['read'],e['priority'],-e['at'].replace(tzinfo=timezone.utc).timestamp()))
    for item in ordered:item.pop('priority',None)
    return ordered
