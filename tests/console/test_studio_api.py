from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from spark_console.config import Settings
from spark_console.db import create_schema, session_scope
from spark_console.models import User, DouyinAccount, UserSubscription
from spark_console.security import PasswordService, SessionService
from spark_console.web.app import create_app


@pytest.fixture
def site(tmp_path):
    cookie = tmp_path/'cookie.key'; cookie.write_bytes(b'c'*32)
    key = tmp_path/'session.key'; key.write_bytes(b's'*32)
    settings=Settings(tmp_path,f'sqlite:///{tmp_path}/test.db',cookie,key)
    engine=create_engine(settings.database_url,connect_args={'check_same_thread':False})
    create_schema(engine)
    with session_scope(engine) as db:
        user=User(username='fixture',password_hash=PasswordService().hash('test-only'),role='user',must_change_password=False)
        other=User(username='other',password_hash='unused',role='user',must_change_password=False)
        db.add_all([user,other]);db.flush()
        now=datetime.now(timezone.utc)
        db.add(UserSubscription(user_id=user.id,valid_from=now-timedelta(days=1),valid_until=now+timedelta(days=1),max_accounts=2,max_tasks=3))
        owned=DouyinAccount(owner_user_id=user.id,display_name='Owned',encrypted_cookies=b'fixture',cookie_nonce=b'fixture',validation_state='valid')
        foreign=DouyinAccount(owner_user_id=other.id,display_name='Foreign',encrypted_cookies=b'fixture',cookie_nonce=b'fixture',validation_state='valid')
        db.add_all([owned,foreign]);db.flush()
        ids=(owned.id,foreign.id)
        token,record=SessionService(key.read_bytes()).create_record(user.id);db.add(record)
    with TestClient(create_app(settings,engine),base_url='https://testserver') as client:
        client.cookies.set('spark_session',token)
        yield client,ids
    engine.dispose()


@pytest.fixture
def free_site(tmp_path):
    """Authenticated user with one valid Douyin account and no subscription."""
    cookie = tmp_path / 'cookie.key'; cookie.write_bytes(b'c' * 32)
    key = tmp_path / 'session.key'; key.write_bytes(b's' * 32)
    settings = Settings(tmp_path, f'sqlite:///{tmp_path / "free.db"}', cookie, key)
    engine = create_engine(settings.database_url, connect_args={'check_same_thread': False})
    create_schema(engine)
    with session_scope(engine) as db:
        user = User(username='free-user', password_hash='unused', role='user', must_change_password=False)
        db.add(user); db.flush()
        account = DouyinAccount(owner_user_id=user.id, display_name='Free account',
                                encrypted_cookies=b'fixture', cookie_nonce=b'fixture', validation_state='valid')
        db.add(account); db.flush()
        token, record = SessionService(key.read_bytes()).create_record(user.id); db.add(record)
        account_id = account.id
    with TestClient(create_app(settings, engine), base_url='https://testserver') as client:
        client.cookies.set('spark_session', token)
        yield client, account_id
    engine.dispose()


def test_create_owned_and_idempotent_enabled(site):
    client,(owned,foreign)=site
    data=client.get('/api/studio').json()
    assert [a['id'] for a in data['accounts']]==[owned]
    headers={'X-CSRF-Token':data['csrf']}
    payload={'account_id':owned,'targets':[{'name':'Friend'}],'send_time':'09:30'}
    assert client.post('/api/studio/tasks',json=payload).status_code==403
    assert client.post('/api/studio/tasks',json={**payload,'account_id':foreign},headers=headers).status_code==404
    created=client.post('/api/studio/tasks',json=payload,headers=headers)
    assert created.status_code==200,created.text
    assert created.json()['times']==['09:30']
    assert client.post('/api/studio/tasks',json=payload,headers=headers).status_code==409
    task_id=created.json()['ids'][0]
    for _ in range(2):
        assert client.post(f'/api/studio/tasks/{task_id}/enabled',json={'enabled':False},headers=headers).status_code==200
    assert client.get('/api/studio').json()['tasks'][0]['enabled'] is False
    assert client.get('/api/admin/updates').status_code==404
    runs=client.get('/api/studio/runs').json()
    assert runs['total']==0 and runs['items']==[]
    assert client.get('/api/studio/runs?page=0').status_code==422
    assert client.get('/api/studio/runs?status=bogus').status_code==400


def test_daily_runs_match_beijing_date_across_pages_and_overview_cap(site):
    from spark_console.models import TaskRun
    from spark_console.today_sends import SHANGHAI, day_bounds

    client, (owned, _) = site
    headers = {'X-CSRF-Token': client.get('/api/studio').json()['csrf']}
    task_id = client.post('/api/studio/tasks', headers=headers, json={
        'account_id': owned, 'targets': [{'name': '午夜好友'}], 'send_time': '09:30',
    }).json()['ids'][0]
    start, end = day_bounds()
    day = start.astimezone(SHANGHAI).date().isoformat()
    with session_scope(client.app.state.engine) as db:
        rows = [(start-timedelta(microseconds=1),'failed'), (end,'failed'),
                (end-timedelta(microseconds=1),'failed'), (start,'skipped')]
        rows.extend((start+timedelta(seconds=i),'failed') for i in range(1,82))
        for i,(scheduled,status) in enumerate(rows):
            db.add(TaskRun(id=f'day-{i}', task_id=task_id, scheduled_for=scheduled, status=status, stage='complete'))
    bootstrap = client.get('/api/app/bootstrap').json()
    assert bootstrap['runs_date'] == day
    assert bootstrap['daily_run_counts'] == {'failed': 82, 'skipped': 1}
    assert len(bootstrap['runs']) == 80
    filters = {'day': day,'status':'failed','q':'午夜'}
    first = client.get('/api/studio/runs', params=filters).json()
    assert (first['total'], first['pages'], first['items'][0]['id']) == (82,7,'day-2')
    last = client.get('/api/studio/runs', params={**filters,'page':7}).json()
    assert last['items'][-1]['id'] == 'day-4'
    assert client.get('/api/studio/runs',params={'day':day,'status':'other'}).json()['items'][0]['id'] == 'day-3'
    assert client.get('/api/studio/runs',params={'status':'failed'}).json()['total'] == 84
    assert client.get('/api/studio/runs?day=2026-02-30').status_code == 422


def test_skip_only_confirmed_slot_with_replay_and_next_day_dispatch(site):
    from concurrent.futures import ThreadPoolExecutor
    from zoneinfo import ZoneInfo
    from spark_console.models import SparkTask, TaskRun
    from spark_console.scheduler import claim_next_due_task, compute_next_run

    client,(owned,foreign)=site
    headers={'X-CSRF-Token':client.get('/api/studio').json()['csrf']}
    engine=client.app.state.engine
    slot=compute_next_run('00:01',datetime.now(timezone.utc)+timedelta(days=1))
    with session_scope(engine) as db:
        def make(account):
            obj=SparkTask(owner_user_id=db.get(DouyinAccount,account).owner_user_id,douyin_account_id=account,
                          target_name='same',send_time='00:01',message_template='test',next_run_at=slot)
            db.add(obj);db.flush()
            return obj.id
        task_id,other=make(owned),make(foreign)
        # The other account cannot dispatch during this scheduler exercise.
        db.get(SparkTask,other).enabled=False
    url=f'/api/studio/tasks/{task_id}/skip-next'
    payload={'scheduled_for':slot.isoformat()}
    assert client.post(url,json=payload).status_code==403
    assert client.post(f'/api/studio/tasks/{other}/skip-next',headers=headers,json=payload).status_code==404
    assert client.post(url,headers=headers,json={'scheduled_for':(slot+timedelta(minutes=1)).isoformat()}).status_code==409
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(lambda _:client.post(url,headers=headers,json=payload),range(2)))
    assert [r.status_code for r in responses]==[200,200]
    assert responses[0].json()==responses[1].json()
    resume=datetime.fromisoformat(responses[0].json()['next_run_at'])
    assert resume==slot+timedelta(days=1)
    assert resume.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%H:%M')=='00:01'
    edited = client.post(f'/tasks/{task_id}/edit', data={
        'csrf_token': headers['X-CSRF-Token'], 'account_id': owned, 'target_name': 'same',
        'send_time': '00:01', 'message_kind': 'text', 'message_template': 'after skip',
    }, follow_redirects=False)
    assert edited.status_code == 303, edited.text
    reloaded = client.get(f'/api/app/tasks/{task_id}').json()
    assert reloaded['message'] == 'after skip'
    assert datetime.fromisoformat(reloaded['next_run_at']) == resume
    with session_scope(engine) as db:
        assert db.get(SparkTask,task_id).enabled
        saved=db.scalars(select(TaskRun).where(TaskRun.task_id==task_id)).one()
        assert saved.status=='skipped' and saved.attempt==0 and saved.submitted_at is None
        assert claim_next_due_task(db,slot,'test') is None
        dispatched=claim_next_due_task(db,resume,'test')
        assert dispatched.task_id==task_id and dispatched.status=='running'
        dispatched.status='submitted_unconfirmed';dispatched.submitted_at=resume
    assert client.post(url,headers=headers,json={'scheduled_for':resume.isoformat()}).status_code==409


def test_notice_id_opens_current_result_and_home_prioritises_beyond_first_page(site):
    from spark_console.models import SparkTask, TaskRun
    from spark_console.today_sends import day_bounds

    client,(owned,foreign)=site
    start,_=day_bounds()
    with session_scope(client.app.state.engine) as db:
        owner=db.get(DouyinAccount,owned).owner_user_id
        tasks=[SparkTask(owner_user_id=owner,douyin_account_id=owned,target_name=f'好友{i:03}',
                         send_time='09:30',message_template='test') for i in range(113)]
        db.add_all(tasks); db.flush()
        for i,t in enumerate(tasks[:-1]):
            db.add(TaskRun(task_id=t.id,scheduled_for=start+timedelta(minutes=600+i),status='success'))
        issue=TaskRun(task_id=tasks[-1].id,status='submitted_unconfirmed',scheduled_for=start+timedelta(minutes=1))
        db.add(issue);db.flush()
        run_id,task_id=issue.id,issue.task_id
    dashboard=client.get('/api/app/bootstrap').json()
    assert task_id not in [task['id'] for task in dashboard['tasks']]
    assert run_id not in [run['id'] for run in dashboard['runs']]
    assert len(dashboard['home_tasks'])==9 and dashboard['home_tasks'][0]['today_run']['id']==run_id
    url=next(item['url'] for item in client.get('/api/attention').json()['items'] if '发送待确认' in item['title'])
    assert url=='/runs?run_id='+run_id
    with session_scope(client.app.state.engine) as db:
        run=db.get(TaskRun,run_id);run.status='success';run.stage='reconciled'
        other_task=SparkTask(owner_user_id=db.get(DouyinAccount,foreign).owner_user_id,douyin_account_id=foreign,
            target_name='好友112',send_time='09:30',message_template='test')
        db.add(other_task);db.flush()
        other_run=TaskRun(task_id=other_task.id,scheduled_for=start,status='failed')
        db.add(other_run);db.flush();foreign_id=other_run.id
    old_url={'run_id':run_id,'status':'submitted_unconfirmed','q':'旧名称','day':'2020-01-01'}
    item=client.get('/api/studio/runs',params=old_url).json()['items'][0]
    assert item['id']==run_id and item['status']=='success' and item['reconciled']
    assert client.get('/api/studio/runs',params={'run_id':foreign_id}).json()['items']==[]
    assert any(i['url']==url and '已核实' in i['title'] for i in client.get('/api/attention').json()['items'])


def test_free_user_can_create_one_task_but_second_and_batch_are_blocked(free_site):
    client, account_id = free_site
    state = client.get('/api/studio').json()
    assert state['subscription']['free_tier'] is True
    assert state['subscription']['max_tasks'] == 1
    headers = {'X-CSRF-Token': state['csrf']}
    first = client.post('/api/studio/tasks', json={
        'account_id': account_id, 'targets': [{'name': '免费好友一'}], 'send_time': '09:30',
    }, headers=headers)
    assert first.status_code == 200, first.text
    second = client.post('/api/studio/tasks', json={
        'account_id': account_id, 'targets': [{'name': '免费好友二'}], 'send_time': '09:35',
    }, headers=headers)
    assert second.status_code == 409
    assert '免费额度' in second.json()['detail']
    batch = client.post('/api/studio/tasks', json={
        'account_id': account_id, 'targets': [{'name': '免费好友三'}, {'name': '免费好友四'}], 'send_time': '10:00',
    }, headers=headers)
    assert batch.status_code == 409
    assert '免费额度' in batch.json()['detail']


def test_free_user_pause_releases_slot_and_resume_rechecks_capacity(free_site):
    client, account_id = free_site
    state = client.get('/api/studio').json()
    headers = {'X-CSRF-Token': state['csrf']}
    first = client.post('/api/studio/tasks', json={
        'account_id': account_id, 'targets': [{'name': '免费可暂停'}], 'send_time': '09:30',
    }, headers=headers)
    assert first.status_code == 200, first.text
    task_id = first.json()['ids'][0]
    assert client.post(f'/api/studio/tasks/{task_id}/enabled', json={'enabled': False}, headers=headers).status_code == 200
    second = client.post('/api/studio/tasks', json={
        'account_id': account_id, 'targets': [{'name': '免费新好友'}], 'send_time': '09:35',
    }, headers=headers)
    assert second.status_code == 200, second.text
    assert client.post(f'/api/studio/tasks/{task_id}/enabled', json={'enabled': True}, headers=headers).status_code == 409


def test_delete_task_releases_friend_for_selection_and_recreation(site):
    client, (owned, _) = site
    state = client.get('/api/studio').json()
    headers = {'X-CSRF-Token': state['csrf']}
    payload = {
        'account_id': owned,
        'targets': [{'name': '可重新选择的好友'}],
        'send_time': '09:30',
    }
    created = client.post('/api/studio/tasks', json=payload, headers=headers)
    assert created.status_code == 200, created.text
    task_id = created.json()['ids'][0]

    deleted = client.request(
        'DELETE',
        f'/api/studio/tasks/{task_id}',
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {'deleted': True, 'id': task_id}
    assert client.get('/api/studio').json()['tasks'] == []

    recreated = client.post('/api/studio/tasks', json=payload, headers=headers)
    assert recreated.status_code == 200, recreated.text
    assert recreated.json()['count'] == 1


def test_delete_running_task_is_rejected_by_studio_api(site):
    from spark_console.models import TaskRun

    client, (owned, _) = site
    state = client.get('/api/studio').json()
    headers = {'X-CSRF-Token': state['csrf']}
    created = client.post('/api/studio/tasks', json={
        'account_id': owned,
        'targets': [{'name': '执行中的好友'}],
        'send_time': '09:30',
    }, headers=headers)
    task_id = created.json()['ids'][0]
    with session_scope(client.app.state.engine) as db:
        db.add(TaskRun(task_id=task_id, scheduled_for=datetime.now(timezone.utc), status='running', stage='sending'))

    deleted = client.request(
        'DELETE',
        f'/api/studio/tasks/{task_id}',
        headers=headers,
    )
    assert deleted.status_code == 409
    assert '正在执行' in deleted.json()['detail']
    assert client.get('/api/studio').json()['tasks'][0]['id'] == task_id


def test_paused_tasks_do_not_consume_capacity_and_resume_checks_it(site):
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    created=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':[{'name':'保留任务'}],'send_time':'09:30',
    },headers=headers)
    assert created.status_code==200
    paused_id=created.json()['ids'][0]
    assert client.post(f'/api/studio/tasks/{paused_id}/enabled',json={'enabled':False},headers=headers).status_code==200

    # Three enabled tasks fit the fixture's limit even though a fourth paused
    # task remains stored and visible to the user.
    batch=client.post('/api/studio/tasks',json={
        'account_id':owned,
        'targets':[{'name':'新任务甲'},{'name':'新任务乙'},{'name':'新任务丙'}],
        'send_time':'10:00',
    },headers=headers)
    assert batch.status_code==200, batch.text
    blocked=client.post(f'/api/studio/tasks/{paused_id}/enabled',json={'enabled':True},headers=headers)
    assert blocked.status_code==409
    assert '套餐上限' in blocked.json()['detail']

    enabled_id=batch.json()['ids'][0]
    assert client.post(f'/api/studio/tasks/{enabled_id}/enabled',json={'enabled':False},headers=headers).status_code==200
    assert client.post(f'/api/studio/tasks/{paused_id}/enabled',json={'enabled':True},headers=headers).status_code==200


def test_downgrade_overage_keeps_tasks_but_blocks_create_and_resume(site):
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    created=client.post('/api/studio/tasks',json={
        'account_id':owned,
        'targets':[{'name':'继续运行甲'},{'name':'继续运行乙'}],
        'send_time':'09:30',
    },headers=headers)
    assert created.status_code==200, created.text
    task_ids=created.json()['ids']

    with session_scope(client.app.state.engine) as db:
        user=db.scalar(select(User).where(User.username=='fixture'))
        subscription=db.get(UserSubscription,user.id)
        subscription.max_tasks=1

    current=client.get('/api/studio').json()
    assert current['subscription']['enabled_task_count']==2
    assert current['subscription']['task_overage']==1
    assert current['subscription']['can_add_task'] is False
    assert len(current['tasks'])==2
    assert all(task['enabled'] for task in current['tasks'])

    denied=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':[{'name':'不能新增'}],'send_time':'11:00',
    },headers=headers)
    assert denied.status_code==409
    assert '套餐上限' in denied.json()['detail']

    assert client.post(f'/api/studio/tasks/{task_ids[0]}/enabled',json={'enabled':False},headers=headers).status_code==200
    restored=client.get('/api/studio').json()
    assert restored['subscription']['task_overage']==0
    assert restored['subscription']['can_add_task'] is False
    resumed=client.post(f'/api/studio/tasks/{task_ids[0]}/enabled',json={'enabled':True},headers=headers)
    assert resumed.status_code==409
    assert len(client.get('/api/studio').json()['tasks'])==2


def test_expired_auth_returns_json(site):
    client,_=site
    client.cookies.clear()
    response=client.get('/api/studio')
    assert response.status_code==401
    assert response.headers['content-type'].startswith('application/json')

def test_existing_recipient_is_fixed_and_cannot_be_created_again(site):
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    payload={'account_id':owned,'targets':[{'name':'Friend'}],'send_time':'09:30'}
    task_id=client.post('/api/studio/tasks',json=payload,headers=headers).json()['ids'][0]
    client.post(f'/api/studio/tasks/{task_id}/enabled',json={'enabled':False},headers=headers)
    duplicate=client.post('/api/studio/tasks',json={**payload,'send_time':'11:00'},headers=headers)
    assert duplicate.status_code==409
    assert len(client.get('/api/studio').json()['tasks'])==1
    page=client.get(f'/tasks/{task_id}/edit').text
    # Authenticated task routes are served by the single React console. The
    # task-specific controls are rendered after bootstrap, so this response
    # intentionally contains the shell rather than the retired Jinja page.
    assert '<div id="app"></div>' in page
    assert 'id="refresh-targets"' not in page
    assert 'id="task-target"' not in page
    result=client.post(f'/tasks/{task_id}/edit',data={'csrf_token':state['csrf'],'account_id':owned,'target_name':'Changed','send_time':'12:00','message_kind':'douyin_sticker','message_template':'续火花'},follow_redirects=False)
    assert result.status_code==303
    assert result.headers['location']=='/studio?notice=task-updated'
    assert 'href="/tasks"' not in page
    saved=client.get('/api/studio').json()['tasks'][0]
    assert saved['name']=='Friend' and saved['time']=='12:00' and saved['enabled'] is False


def test_batch_create_staggers_and_schedule_avoids_busy_hour(site):
    client,(owned,foreign)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    from spark_console.db import session_scope
    from spark_console.models import SparkTask, DouyinAccount
    engine=client.app.state.engine
    with session_scope(engine) as db:
        other=db.get(DouyinAccount, foreign)
        for minute in range(3):
            db.add(SparkTask(owner_user_id=other.owner_user_id, douyin_account_id=other.id,
                target_name=f'Busy{minute}', send_time=f'09:{30+minute:02d}',
                message_template='续火花', enabled=True,
                next_run_at=datetime.now(timezone.utc)+timedelta(days=1)))
    preview=client.post('/tasks/preview',json={
        'csrf_token':state['csrf'],'account_id':owned,'time':'09:30',
        'targets':[{'name':'甲'},{'name':'乙'},{'name':'丙'}],
    })
    assert preview.status_code==200, preview.text
    body=preview.json()
    assert body['times']==['09:30','09:37','09:42']
    assert body['suggested']
    assert body['suggested'][0]['start']!='09:30'
    created=client.post('/api/studio/tasks',json={
        'account_id':owned,
        'targets':[{'name':'甲'},{'name':'乙'},{'name':'丙'}],
        'send_time':'09:30',
    },headers=headers)
    assert created.status_code==200, created.text
    assert created.json()['times']==body['times']
    times=sorted(item['time'] for item in client.get('/api/studio').json()['tasks'])
    assert times==['09:30','09:37','09:42']
    schedule=client.get('/api/studio/schedule',params={'account_id':owned,'count':1,'preferred':'09:30'})
    assert schedule.status_code==200
    assert schedule.json()['times'][0]=='09:47'


def test_unsubmitted_failure_can_retry_once(site):
    from spark_console.db import session_scope
    from spark_console.models import SparkTask, TaskRun
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    task_id=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':[{'name':'补发好友'}],'send_time':'18:00',
    },headers=headers).json()['ids'][0]
    now=datetime.now(timezone.utc)
    with session_scope(client.app.state.engine) as db:
        run=TaskRun(task_id=task_id, scheduled_for=now-timedelta(hours=2),
                    status='failed', stage='authenticating',
                    error_code='health_retry_exhausted', submitted_at=None)
        db.add(run)
        db.flush()
        run_id=run.id
        submitted=TaskRun(task_id=task_id, scheduled_for=now-timedelta(hours=3),
                          status='submitted_unconfirmed', stage='submitted',
                          submitted_at=now-timedelta(hours=3))
        db.add(submitted)
        db.flush()
        submitted_id=submitted.id
    page=client.get('/runs')
    assert '<div id="app"></div>' in page.text
    # Retry is an API-backed action in the React execution log. Keep the
    # behavior assertion below instead of coupling the test to rendered HTML.
    first=client.post(f'/runs/{run_id}/retry', data={'csrf_token':state['csrf']}, follow_redirects=False)
    assert first.status_code==303
    assert 'retry-queued' in first.headers['location']
    with session_scope(client.app.state.engine) as db:
        task=db.get(SparkTask, task_id)
        queued=task.next_run_at
        if queued.tzinfo is None:
            queued=queued.replace(tzinfo=timezone.utc)
        assert queued <= datetime.now(timezone.utc)+timedelta(seconds=3)
    second=client.post(f'/runs/{run_id}/retry', data={'csrf_token':state['csrf']}, follow_redirects=False)
    assert second.status_code==303
    assert 'retry-busy' in second.headers['location']
    blocked=client.post(f'/runs/{submitted_id}/retry', data={'csrf_token':state['csrf']}, follow_redirects=False)
    assert blocked.status_code==303
    assert 'retry-rejected' in blocked.headers['location']


def test_preview_create_agree_and_return_new_items_without_refresh(site, monkeypatch):
    from spark_console.schedule_slots import SHANGHAI
    client,(owned,_)=site
    monkeypatch.setattr('spark_console.schedule_slots._local_now', lambda now=None: datetime(2026,10,4,10,0,tzinfo=SHANGHAI))
    state=client.get('/api/studio').json()
    targets=[{'name':'预览好友甲'},{'name':'预览好友乙'}]
    preview=client.post('/tasks/preview',json={
        'csrf_token':state['csrf'],'account_id':owned,'time':'09:30',
        'targets':targets,'mode':'auto',
    })
    assert preview.status_code==200,preview.text
    planned=preview.json()
    assert planned['status']=='ready' and planned['count']==2
    assert planned['targets']==[{'name':'预览好友甲','sec_uid':''},{'name':'预览好友乙','sec_uid':''}]
    created=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':planned['targets'],'send_time':planned['times'][0],
        'schedule_mode':'auto','expected_times':planned['times'],
        'expected_next_runs':[entry['next_run_at'] for entry in planned['entries']],
    },headers={'X-CSRF-Token':state['csrf']})
    assert created.status_code==200,created.text
    body=created.json()
    assert body['times']==planned['times']
    assert [entry['next_run_at'] for entry in body['entries']]==[entry['next_run_at'] for entry in planned['entries']]
    assert [item['name'] for item in body['items']]==['预览好友甲','预览好友乙']
    assert [item['time'] for item in body['items']]==planned['times']
    assert body['count']==2 and all(item['enabled'] for item in body['items'])


def test_automatic_preview_does_not_require_a_user_time(site):
    client, (owned, _) = site
    state = client.get('/api/studio').json()
    preview = client.post('/tasks/preview', json={
        'csrf_token': state['csrf'],
        'account_id': owned,
        'targets': [{'name': '自动安排好友'}],
        'mode': 'auto',
        'time': '',
    })
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body['mode'] == 'auto'
    assert body['status'] == 'ready'
    assert len(body['times']) == 1


def test_changed_load_rejects_preview_atomically_and_returns_updated_plan(site):
    from spark_console.models import SparkTask
    client,(owned,foreign)=site
    state=client.get('/api/studio').json()
    targets=[{'name':'先核对甲'},{'name':'先核对乙'}]
    planned=client.post('/tasks/preview',json={
        'csrf_token':state['csrf'],'account_id':owned,'time':'10:00','targets':targets,
    }).json()
    assert planned['times']==['10:00','10:05']
    with session_scope(client.app.state.engine) as db:
        account=db.get(DouyinAccount,foreign)
        db.add(SparkTask(owner_user_id=account.owner_user_id,douyin_account_id=foreign,
            target_name='刚新增的全站负载',send_time='10:05',message_template='续火',enabled=True,
            next_run_at=datetime.now(timezone.utc)+timedelta(days=1)))
    rejected=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':targets,'send_time':'10:00',
        'expected_times':planned['times'],
    },headers={'X-CSRF-Token':state['csrf']})
    assert rejected.status_code==409,rejected.text
    detail=rejected.json()['detail']
    assert detail['code']=='schedule_changed'
    assert detail['plan']['times']==['10:00','10:10']
    assert client.get('/api/studio').json()['tasks']==[]


def test_paused_global_tasks_do_not_affect_automatic_suggestion(site, monkeypatch):
    from spark_console.models import SparkTask
    from spark_console.schedule_slots import SHANGHAI
    client,(owned,foreign)=site
    monkeypatch.setattr('spark_console.schedule_slots._local_now',lambda now=None: datetime(2026,10,4,9,25,tzinfo=SHANGHAI))
    with session_scope(client.app.state.engine) as db:
        account=db.get(DouyinAccount,foreign)
        db.add(SparkTask(owner_user_id=account.owner_user_id,douyin_account_id=foreign,
            target_name='暂停负载',send_time='09:30',message_template='续火',enabled=False,
            next_run_at=datetime.now(timezone.utc)+timedelta(days=1)))
    planned=client.get('/api/studio/schedule',params={'account_id':owned,'mode':'auto'}).json()
    assert planned['times']==['09:30'] and planned['nearby_load']==0


def test_preview_normalizes_aliases_before_planning_and_creation(site):
    from spark_console.models import DouyinContactIdentity
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    with session_scope(client.app.state.engine) as db:
        db.add(DouyinContactIdentity(account_id=owned,sec_uid='same-friend',nickname='同一好友'))
    planned=client.post('/tasks/preview',json={
        'csrf_token':state['csrf'],'account_id':owned,'time':'12:00',
        'targets':[{'name':'同一好友'},{'name':'同一好友','sec_uid':'same-friend'},
                   {'name':'另一个昵称','sec_uid':'same-friend'}],
    }).json()
    assert planned['count']==1 and planned['times']==['12:00']
    assert planned['targets']==[{'name':'同一好友','sec_uid':'same-friend'}]
    created=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':planned['targets'],'send_time':'12:00',
        'expected_times':planned['times'],
    },headers={'X-CSRF-Token':state['csrf']})
    assert created.status_code==200,created.text
    assert created.json()['count']==1


def test_concurrent_confirmations_do_not_create_overlapping_account_times(site):
    from concurrent.futures import ThreadPoolExecutor
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    headers={'X-CSRF-Token':state['csrf']}
    def submit(name):
        return client.post('/api/studio/tasks',json={
            'account_id':owned,'targets':[{'name':name}],'send_time':'12:00',
            'expected_times':['12:00'],
        },headers=headers)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(submit,['并发甲','并发乙']))
    assert sorted(response.status_code for response in responses)==[200,409]
    rejected=next(response for response in responses if response.status_code==409)
    assert rejected.json()['detail']['code']=='schedule_changed'
    assert rejected.json()['detail']['plan']['times']==['12:05']
    assert len(client.get('/api/studio').json()['tasks'])==1


def test_first_run_date_changed_requires_reconfirmation_and_no_partial_tasks(site):
    client,(owned,_)=site
    state=client.get('/api/studio').json()
    rejected=client.post('/api/studio/tasks',json={
        'account_id':owned,'targets':[{'name':'日期已变'}],'send_time':'12:00',
        'expected_times':['12:00'],'expected_next_runs':['2020-01-01T04:00:00+00:00'],
    },headers={'X-CSRF-Token':state['csrf']})
    assert rejected.status_code==409
    assert rejected.json()['detail']['code']=='schedule_changed'
    assert client.get('/api/studio').json()['tasks']==[]


def test_delivery_health_and_owner_mark_are_separate(site):
    from spark_console.models import SparkTask, TaskRun, TaskRunEvent, TaskProbe, utc_now
    from spark_console.delivery_health import summary
    client, (owned, foreign) = site
    now = utc_now()
    with session_scope(client.app.state.engine) as db:
        assert summary(db, now)['status'] == 'ready'
        run_ids = []
        for account_id in (owned, foreign):
            task = SparkTask(owner_user_id=db.get(DouyinAccount, account_id).owner_user_id,
                 douyin_account_id=account_id, target_name='test', send_time='09:30', message_template='hi')
            db.add(task)
            db.flush()
            for index in range(4):
                run = TaskRun(task_id=task.id, scheduled_for=now-timedelta(minutes=index+10),
                              status='submitted_unconfirmed', execution_version='v2')
                db.add(run)
            db.flush()
            run_ids.append(run.id)
        old = TaskRun(task_id=task.id, scheduled_for=now-timedelta(days=2),status='success', execution_version='v1')
        db.add(old)
        db.flush()
        counts = summary(db, now, detailed=True)
        assert counts['unconfirmed'] == 8 and counts['success'] == 0
        assert counts['versions'][1]['success'] == 1 and counts['coverage']['linked'] == 0
    public = client.get('/health/delivery')
    assert public.status_code == 503 and public.json()['status'] == 'degraded'
    assert set(public.json()) <= {'status', 'error_code', 'request_id'}
    url = '/api/runs/'+run_ids[0]+'/acknowledge'
    body = {'csrf_token':client.get('/api/studio').json()['csrf'], 'confirmed':True}
    assert client.post(url,json={'confirmed':True}).status_code == 403
    assert client.post(url.replace(run_ids[0],run_ids[1]),json=body).status_code == 404
    assert client.post(url.replace('acknowledge','reconcile'),json=body).status_code == 409
    for checked in (True, True, False):
        body['confirmed'] = checked
        assert client.post(url,json=body).status_code == 200
        row = client.get('/api/studio/runs',params={'run_id':run_ids[0]}).json()['items'][0]
        assert not row['can_reconcile'] and row['acknowledged'] == checked
        assert row['status']=='submitted_unconfirmed'
    with session_scope(client.app.state.engine) as db:
        assert len(list(db.scalars(select(TaskRunEvent)))) == 2
        assert not db.scalar(select(TaskProbe))
        assert summary(db, now)['success'] == 0


def test_personal_schedule_policy_and_readonly_preflight(site):
    from spark_console.models import SparkTask, TaskRun, TaskProbe, TaskSchedulePolicy, utc_now
    from spark_console.services.schedule_policy import blocked, enqueue_preflight
    from zoneinfo import ZoneInfo
    client, (owned, foreign) = site
    now = utc_now()
    local_day = (now+timedelta(minutes=15)).astimezone(ZoneInfo('Asia/Shanghai')).date()
    headers = {'X-CSRF-Token':client.get('/api/studio').json()['csrf']}
    with session_scope(client.app.state.engine) as db:
        ids=[]
        for account_id in (owned, foreign):
            task = SparkTask(owner_user_id=db.get(DouyinAccount,account_id).owner_user_id,
                douyin_account_id=account_id,target_name='buddy',send_time='09:30',
                next_run_at=now+timedelta(minutes=15),message_template='hello')
            db.add(task)
            db.flush()
            ids.append(task.id)
    url = '/api/studio/tasks/'+ids[0]+'/policy'
    values = dict(pause_start=str(local_day),pause_end=str(local_day),window_minutes=5,preflight=True)
    assert client.put(url,json=values).status_code == 403
    assert client.put(url.replace(ids[0],ids[1]),headers=headers,json=values).status_code == 404
    for invalid in (dict(pause_start=str(local_day)),dict(window_minutes=99999),dict(window_minutes=0)):
        assert client.put(url,headers=headers,json=invalid).status_code == 422
    assert client.put(url,headers=headers,json=values).status_code == 200
    with session_scope(client.app.state.engine) as db:
        p=db.get(TaskSchedulePolicy,ids[0])
        assert blocked(p, now+timedelta(minutes=15), now)[0]=='calendar_pause'
        assert not blocked(p, now+timedelta(days=1,minutes=15), now)
    assert not enqueue_preflight(client.app.state.engine,now)
    assert client.put(url,headers=headers,json=dict(window_minutes=3,preflight=True)).status_code == 200
    with session_scope(client.app.state.engine) as db:
        p=db.get(TaskSchedulePolicy,ids[0])
        assert blocked(p, now, now+timedelta(minutes=4))[0]=='personal_window'
        assert not blocked(p, now, now+timedelta(minutes=3))
    assert enqueue_preflight(client.app.state.engine,now)
    assert not enqueue_preflight(client.app.state.engine,now)
    with session_scope(client.app.state.engine) as db:
        assert db.scalar(select(TaskProbe)).kind=='selfcheck'
        assert not db.scalar(select(TaskRun))
    assert client.get('/api/app/bootstrap').json()['tasks'][0]['policy']['preflight']


def test_calendar_only_shows_observed_dates(site):
    from spark_console.models import DouyinStreakSnapshot, utc_now
    client, (owned, _) = site
    with session_scope(client.app.state.engine) as db:
        db.add(DouyinStreakSnapshot(account_id=owned,sec_uid="fixture",days=42,
            state="active",source="chat",observed_at=utc_now()))
    rows=client.get('/api/streaks/history', params={'account_id':owned,'sec_uid':'fixture'}).json()['calendar']
    assert len(rows)==28 and rows[-1]['days']==42 and rows[-1]['observed_at']
    assert all(row['state']=='unknown' and row['days'] is None for row in rows[:-1])


def test_release_regression_surfaces_with_mostly_healthy_previous_version(site):
    from spark_console.models import SparkTask, TaskRun, utc_now
    from spark_console.delivery_health import summary
    from spark_console.version import VERSION

    client, (owned, _) = site
    now = utc_now()
    with session_scope(client.app.state.engine) as db:
        task = SparkTask(owner_user_id=db.get(DouyinAccount, owned).owner_user_id,
            douyin_account_id=owned, target_name='test', send_time='09:30', message_template='hi')
        db.add(task)
        db.flush()
        for i in range(50):
            db.add(TaskRun(task_id=task.id, scheduled_for=now-timedelta(minutes=60+i),
                           status='success', execution_version='older'))
        db.add(TaskRun(task_id=task.id, scheduled_for=now-timedelta(minutes=6),
                       status='failed', error_code='retry_superseded', execution_version=VERSION))
        db.flush()
        assert summary(db,now,detailed=True)['release']['status']=='observing'
        for i in range(5):
            db.add(TaskRun(task_id=task.id, scheduled_for=now-timedelta(minutes=10+i),
                status='success' if i<2 else 'submitted_unconfirmed', execution_version=VERSION))
        db.flush()
        stats=summary(db,now,detailed=True)
        assert stats['failed']==0 and stats['sample']==55 and stats['status']=='degraded'
        assert stats['release']==dict(version=VERSION,sample=5,success=2,status='degraded')
    assert client.get('/health/delivery').status_code==503


def test_device_notices_are_scoped_and_respect_quiet_hours(site):
    from spark_console.models import NotificationPolicy
    from zoneinfo import ZoneInfo
    client,(owned,foreign)=site
    path='/api/attention/device'
    assert client.get(path).json()['items']==[]
    with session_scope(client.app.state.engine) as db:
        owner=db.get(DouyinAccount,owned).owner_user_id
        db.get(DouyinAccount,foreign).validation_state='invalid'
        db.add(NotificationPolicy(user_id=owner,events='account_alert'))
    assert client.get(path).json()['items']==[]
    with session_scope(client.app.state.engine) as db:
        db.get(DouyinAccount,owned).validation_state='verification'
    reply=client.get(path)
    assert reply.headers['cache-control']=='no-store'
    assert len(reply.json()['items'])==1 and 'Owned' not in reply.text
    with session_scope(client.app.state.engine) as db:
        policy=db.get(NotificationPolicy,owner)
        hour=datetime.now(ZoneInfo('Asia/Shanghai')).hour
        policy.quiet_enabled=True
        policy.quiet_start=(hour-1)%24
        policy.quiet_end=(hour+2)%24
    assert client.get(path).json()['items']==[]


@pytest.mark.parametrize("size", [1, 82])
def test_owner_check_is_consistent_across_views_and_reversible(site, size):
    from spark_console.models import SparkTask, TaskRun
    from spark_console.today_sends import day_bounds
    from spark_console.web.inbox import entries

    client, (owned, _) = site
    start, _ = day_bounds()
    with session_scope(client.app.state.engine) as db:
        owner = db.get(DouyinAccount, owned).owner_user_id
        task = SparkTask(owner_user_id=owner, douyin_account_id=owned, target_name='fixture',
                         send_time='09:30', message_template='hi')
        db.add(task)
        db.flush()
        for i in range(size):
            db.add(TaskRun(id=f'case-{i}', task_id=task.id, scheduled_for=start+timedelta(seconds=i),
                           status='submitted_unconfirmed' if i == size-1 else 'success', stage='submitted'))
    rid = f'case-{size-1}'
    csrf = client.get('/api/app/bootstrap').json()['csrf']
    for checked in (True, False):
        assert client.post(f'/api/runs/{rid}/acknowledge',
                           json={'csrf_token': csrf, 'confirmed': checked}).is_success
        data = client.get('/api/app/bootstrap').json()
        paged = client.get('/api/app/tasks').json()['items'][0]
        for today in (data['runs'][0], data['recentRuns'][0], data['home_tasks'][0]['today_run'],
                      data['tasks'][0]['today_run'], paged['today_run']):
            assert today['id'] == rid and today['status'] == 'submitted_unconfirmed'
            assert today['acknowledged'] == checked
            assert (today['label'] == '本人已确认') == checked
        if size >= 80:
            key = 'acknowledged' if checked else 'submitted_unconfirmed'
            assert data['daily_run_counts'] == {'success': size-1, key: 1}
        for key, total in [('acknowledged', int(checked)), ('submitted_unconfirmed', int(not checked)),
                           ('success', size-1), ('other', 0)]:
            page = client.get('/api/studio/runs', params={'status': key}).json()
            assert page['total'] == total
        with session_scope(client.app.state.engine) as db:
            assert (rid in str(entries(db, owner))) == (not checked)
            run = db.get(TaskRun, rid)
            assert run.status == 'submitted_unconfirmed' and not run.receipt_json and not run.retry_after
