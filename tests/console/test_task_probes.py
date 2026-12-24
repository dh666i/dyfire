"""Exercise the asynchronous probe processor, not just queue endpoints."""
import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from spark_console.config import Settings
from spark_console.crypto import CookieCipher
from spark_console.db import create_engine_for, create_schema, session_scope
from spark_console.models import AccountOperation, DouyinAccount, DouyinAccountIdentity, SparkTask, SparkTaskTargetIdentity, TaskProbe, TaskRun, User, utc_now
from spark_console.services import Conflict, ValidationError
from spark_console.services import probes
from spark_console.services.account_health import acquire


@pytest.fixture
def fixture(tmp_path):
    settings=Settings(tmp_path,f'sqlite:///{tmp_path / "probe.db"}',tmp_path/'cookie',tmp_path/'session')
    engine=create_engine_for(settings);create_schema(engine)
    cipher=CookieCipher(b'c'*32);sealed=cipher.encrypt(b'fixture-credentials')
    with session_scope(engine) as db:
        user=User(username='probe-owner',password_hash='unused',must_change_password=False)
        db.add(user);db.flush()
        account=DouyinAccount(owner_user_id=user.id,display_name='fixture',encrypted_cookies=sealed.ciphertext,cookie_nonce=sealed.nonce,cookie_version=1,validation_state='valid')
        db.add(account);db.flush()
        db.add(DouyinAccountIdentity(account_id=account.id,douyin_user_id='123456'))
        task=SparkTask(owner_user_id=user.id,douyin_account_id=account.id,target_name='fixture-friend',send_time='09:30',message_template='fixture',next_run_at=utc_now()+timedelta(days=1))
        db.add(task);db.flush();db.add(SparkTaskTargetIdentity(task_id=task.id,sec_uid='stable-friend'))
        ids=user.id,account.id,task.id
    yield engine,cipher,ids
    engine.dispose()


def enqueue(fixture,run_id=None):
    engine,cipher,(user_id,_,task_id)=fixture
    with session_scope(engine) as db:
        return probes.queue(db,db.get(User,user_id),task_id,run_id=run_id).id


def test_processor_checks_without_send_and_erases_raw_bytes(fixture):
    engine,cipher,(_,account_id,_)=fixture;identifier=enqueue(fixture);raw_refs=[]
    async def reader(raw,*args,**kwargs):
        raw_refs.append(raw)
        assert args[1:] == ('fixture-friend','stable-friend','text')
        with session_scope(engine) as db:
            lease=db.get(AccountOperation,account_id)
            assert lease.token==identifier and lease.kind=='probe'
        return {'summary':'read only','checks':{'identity':True,'stable_target':True}}
    assert asyncio.run(probes.process(engine,cipher,reader))
    assert raw_refs[0]==bytearray()
    with session_scope(engine) as db:
        assert db.get(TaskProbe,identifier).status=='succeeded'
        assert db.get(AccountOperation,account_id) is None
        assert list(db.scalars(select(TaskRun)))==[]


def test_decrypt_failure_finishes_instead_of_poisoning_queue(fixture):
    engine,_,(_,account_id,_)=fixture;identifier=enqueue(fixture)
    with session_scope(engine) as db:db.get(DouyinAccount,account_id).encrypted_cookies=b'broken'
    async def reader(*args,**kwargs):raise AssertionError('must not launch browser')
    assert asyncio.run(probes.process(engine,CookieCipher(b'c'*32),reader))
    with session_scope(engine) as db:
        row=db.get(TaskProbe,identifier)
        assert row.status=='failed' and json.loads(row.result_json)['error_code']=='credential_unavailable'
        assert db.get(AccountOperation,account_id) is None


def test_reconciliation_requires_original_receipt_identity_and_unchanged_task(fixture):
    engine,cipher,(_,_,task_id)=fixture
    with session_scope(engine) as db:
        run=TaskRun(task_id=task_id,scheduled_for=utc_now(),status='submitted_unconfirmed',submitted_at=utc_now())
        db.add(run);db.flush();run_id=run.id
        run.receipt_json=json.dumps({'run_id':run.id,'task_id':task_id,'message_id':'platform-unique-123'})
    identifier=enqueue(fixture,run_id)
    async def reader(raw,*args,**kwargs):
        assert kwargs['message_id']=='platform-unique-123'
        with session_scope(engine) as db:db.get(SparkTask,task_id).send_time='11:45'
        return {'delivery':'message_id_found','checks':{'stable_target':True,'identity':True}}
    asyncio.run(probes.process(engine,cipher,reader))
    with session_scope(engine) as db:
        assert db.get(TaskRun,run_id).status=='submitted_unconfirmed'
        assert json.loads(db.get(TaskProbe,identifier).result_json)['error_code']=='context_changed'


def test_no_receipt_never_turns_uncertainty_into_success(fixture):
    engine,cipher,(_,_,task_id)=fixture
    with session_scope(engine) as db:
        run=TaskRun(task_id=task_id,scheduled_for=utc_now(),status='submitted_unconfirmed',submitted_at=utc_now())
        db.add(run);db.flush();run_id=run.id
    enqueue(fixture,run_id)
    async def reader(*args,**kwargs):
        assert kwargs['message_id'] is None
        return {'delivery':'message_id_found','checks':{'identity':True,'stable_target':True}}
    asyncio.run(probes.process(engine,cipher,reader))
    with session_scope(engine) as db:assert db.get(TaskRun,run_id).status=='submitted_unconfirmed'


@pytest.mark.parametrize("change", ["none", "target", "account", "missing_target", "malformed", "during"])
def test_pending_worker_receipt_can_only_reconcile_unchanged_target(fixture, tmp_path, change):
    from spark_console.executor import DouyinExecutor, ExecutionResult, ExecutionStage
    from spark_console.worker import Worker

    engine, cipher, (_, account_id, task_id) = fixture
    settings = Settings(tmp_path, str(engine.url), tmp_path / "cookie", tmp_path / "session")
    settings.cookie_key_file.write_bytes(b"c" * 32)
    now = utc_now()
    with session_scope(engine) as db:
        db.get(SparkTask, task_id).next_run_at = now
    calls = []

    class Sender(DouyinExecutor):
        async def execute(self, *args, on_submitted, on_receipt, **kwargs):
            on_submitted()
            calls.append("submitted")
            on_receipt({"source": "native_sticker", "message_id": "data-msg-id:77", "confirmed": False})
            return ExecutionResult(True, ExecutionStage.SUBMITTED)

    worker = Worker(settings, engine, executor=Sender(), clock=lambda: now)
    run = asyncio.run(worker.run_once(now))
    assert run.status == "submitted_unconfirmed"
    with session_scope(engine) as db:
        saved = db.get(TaskRun, run.id)
        receipt = json.loads(saved.receipt_json)
        assert receipt["account_id"] == account_id and receipt["target_uid"] == "stable-friend"
        assert receipt["message_id"] == "77" and "observed_at" in receipt and "confirmed_at" not in receipt
        if change == "target":
            db.get(SparkTaskTargetIdentity, task_id).sec_uid = "different-friend"
        if change == "account":
            receipt["account_id"] = "different-account"
        if change == "missing_target":
            del receipt["target_uid"]
        saved.receipt_json = json.dumps(receipt) if change != "malformed" else "{"
        db.get(SparkTask, task_id).next_run_at = now + timedelta(days=1)
    identifier = enqueue(fixture, run.id)

    async def reader(*args, **kwargs):
        calls.append(kwargs["message_id"])
        if change == "during":
            with session_scope(engine) as db:
                db.get(SparkTaskTargetIdentity, task_id).sec_uid = "different-friend"
        return {"delivery": "message_id_found", "checks": {"stable_target": True, "identity": True}}

    assert asyncio.run(probes.process(engine, cipher, reader))
    assert calls == ["submitted", "77" if change in ("none", "during") else None]
    with session_scope(engine) as db:
        assert db.get(TaskRun, run.id).status == ("success" if change == "none" else "submitted_unconfirmed")
        assert db.get(TaskProbe, identifier).status == ("failed" if change == "during" else "succeeded")
        assert len(list(db.scalars(select(TaskRun)))) == 1
        assert db.get(AccountOperation, account_id) is None


def test_successful_readonly_reconciliation_does_not_create_another_run(fixture):
    engine,cipher,(_,_,task_id)=fixture
    with session_scope(engine) as db:
        run=TaskRun(task_id=task_id,scheduled_for=utc_now(),status='submitted_unconfirmed',submitted_at=utc_now())
        db.add(run);db.flush();run_id=run.id
        run.receipt_json=json.dumps({'run_id':run.id,'task_id':task_id,'message_id':'platform-unique-123'})
    enqueue(fixture,run_id)
    async def reader(*args,**kwargs):return {'delivery':'message_id_found','checks':{'identity':True,'stable_target':True}}
    asyncio.run(probes.process(engine,cipher,reader))
    with session_scope(engine) as db:
        assert db.get(TaskRun,run_id).status=='success'
        assert len(list(db.scalars(select(TaskRun))))==1


def test_busy_lease_defers_probe_and_bad_run_is_validated_before_cooldown(fixture):
    engine,cipher,(user_id,account_id,task_id)=fixture;identifier=enqueue(fixture)
    with session_scope(engine) as db:
        acquire(db,account_id,'sending-token','send')
        with pytest.raises(ValidationError):probes.queue(db,db.get(User,user_id),task_id,run_id='unknown')
    async def reader(*args,**kwargs):raise AssertionError('busy account cannot be opened')
    assert not asyncio.run(probes.process(engine,cipher,reader))
    with session_scope(engine) as db:assert db.get(TaskProbe,identifier).status=='queued'


def test_account_patrol_checks_one_bounded_batch_without_creating_runs(fixture):
    engine,cipher,(user_id,account_id,first_task_id)=fixture
    with session_scope(engine) as db:
        user=db.get(User,user_id)
        for index in range(2):
            task=SparkTask(owner_user_id=user_id,douyin_account_id=account_id,target_name=f'friend-{index}',send_time=f'10:{index}0',message_template='fixture',next_run_at=utc_now()+timedelta(days=1))
            db.add(task);db.flush();db.add(SparkTaskTargetIdentity(task_id=task.id,sec_uid=f'stable-{index}'))
        row=probes.queue_account_patrol(db,user,account_id)
        identifier=row.id
        payload=json.loads(row.result_json)
        assert payload['total']==3 and len(payload['targets'])==3 and not payload['cursor']
    async def reader(raw,version,targets,*,expected_user_id):
        assert len(targets)==3 and expected_user_id=='123456'
        assert {item['sec_uid'] for item in targets}=={'stable-friend','stable-0','stable-1'}
        return {'summary':'3 checked','items':[{'task_id':item['task_id'],'name':item['name'],'state':'ready','summary':'ready'} for item in targets]}
    assert asyncio.run(probes.process(engine,cipher,reader))
    with session_scope(engine) as db:
        row=db.get(TaskProbe,identifier);result=json.loads(row.result_json)
        assert row.kind=='patrol' and row.status=='succeeded', result
        assert len(result['items'])==3 and result['has_more'] is False
        assert db.get(AccountOperation,account_id) is None
        assert len(list(db.scalars(select(TaskRun))))==0


def test_patrol_waits_for_due_send_and_discards_changes_during_check(fixture):
    engine,cipher,(owner,account_id,task_id)=fixture
    with session_scope(engine) as db:
        db.get(SparkTask,task_id).next_run_at=utc_now()+timedelta(minutes=2)
        identifier=probes.queue_account_patrol(db,db.get(User,owner),account_id).id
    assert not asyncio.run(probes.process(engine,cipher))
    with session_scope(engine) as db:
        assert db.get(TaskProbe,identifier).status=='queued'
        assert db.get(AccountOperation,account_id) is None
        db.delete(db.get(TaskProbe,identifier))
        db.get(SparkTask,task_id).next_run_at=utc_now()+timedelta(hours=2)
        db.flush()
        identifier=probes.queue_account_patrol(db,db.get(User,owner),account_id).id
    async def inspect(*args,**kwargs):
        with session_scope(engine) as db:
            db.get(SparkTaskTargetIdentity,task_id).sec_uid='changed-friend'
        return {'items':[{'task_id':task_id,'state':'ready'}]}
    assert asyncio.run(probes.process(engine,cipher,inspect))
    with session_scope(engine) as db:
        row=db.get(TaskProbe,identifier)
        assert row.status=='failed' and json.loads(row.result_json)['error_code']=='context_changed'
        assert db.get(AccountOperation,account_id) is None


@pytest.mark.parametrize('legacy',[False,True])
def test_patrol_history_resumes_exact_round_across_sessions(fixture, legacy):
    engine,cipher,(owner,account_id,_) = fixture
    with session_scope(engine) as db:
        user=db.get(User,owner)
        db.add(SparkTask(owner_user_id=owner,douyin_account_id=account_id,target_name='另一个好友',
                         send_time='16:00',message_template='fixture',next_run_at=utc_now()+timedelta(days=1)))
        db.flush()
        first=probes.queue_account_patrol(db,user,account_id,batch_size=1)
        first_id=first.id
    async def inspect(raw,version,targets,**kwargs):
        return {'items':[{'task_id':t['task_id'],'name':t['name'],'state':'ready','match':'identity'} for t in targets]}
    assert asyncio.run(probes.process(engine,cipher,inspect))
    with session_scope(engine) as db:
        user=db.get(User,owner)
        if legacy:
            previous = db.get(TaskProbe,first_id)
            previous.patrol_id = previous.patrol_account_id = None
            result = json.loads(previous.result_json)
            result['items'][0].pop('match')
            previous.result_json = json.dumps(result)
            db.flush()
        initial=probes.patrol_history(db,user,account_id)
        assert initial['latest']['id']==first_id and initial['checked']==1 and initial['remaining']==1
        assert initial['items'][0]['state'] == ('attention' if legacy else 'ready')
        second=probes.queue_account_patrol(db,user,account_id,cursor=initial['next_cursor'],patrol_id=initial['patrol_id'],batch_size=1)
        assert second.patrol_id==(first_id if legacy else initial['patrol_id'])
    with session_scope(engine) as db:
        pending=probes.patrol_history(db,db.get(User,owner),account_id)
        assert pending['latest']['status']=='queued' and pending['items']==initial['items']
    assert asyncio.run(probes.process(engine,cipher,inspect))
    with session_scope(engine) as db:
        user=db.get(User,owner)
        complete=probes.patrol_history(db,user,account_id)
        assert complete['checked']==2 and complete['remaining']==0
        assert len({i['task_id'] for i in complete['items']})==2
        with pytest.raises(Conflict):probes.queue_account_patrol(db,user,account_id,cursor=initial['next_cursor'],patrol_id=initial['patrol_id'])
        probes.queue_account_patrol(db,user,account_id)
        assert probes.patrol_history(db,user,account_id)['items']==[]


def test_deferred_receipt_runs_once_and_never_sends(fixture, monkeypatch):
    engine, cipher, (_, account_id, task_id) = fixture
    now = utc_now()
    with session_scope(engine) as db:
        run = TaskRun(task_id=task_id, scheduled_for=now, status='submitted_unconfirmed', submitted_at=now)
        db.add(run)
        db.flush()
        run_id=run.id
        run.receipt_json=json.dumps(dict(schema=2,run_id=run.id, task_id=task_id,account_id=account_id,
            message_id="original",target_uid="stable-friend",observed_at=now.isoformat()))
        task = db.get(SparkTask,task_id)
        assert probes.queue_receipt_check(db,run,task,now)
        assert not probes.queue_receipt_check(db,run,task,now)
    calls=[]
    async def reader(*args, **kwargs):
        calls.append(kwargs['message_id'])
        return {'delivery':'message_id_found','checks':{'identity':True,'stable_target':True}}
    monkeypatch.setattr(probes,'utc_now',lambda:now)
    assert not asyncio.run(probes.process(engine,cipher,reader))
    monkeypatch.setattr(probes,'utc_now',lambda:now+timedelta(seconds=61))
    assert asyncio.run(probes.process(engine,cipher,reader))
    assert not asyncio.run(probes.process(engine,cipher,reader))
    assert calls==['original']
    with session_scope(engine) as db:
        assert db.get(TaskRun,run_id).status=='success'
        assert len(list(db.scalars(select(TaskRun))))==1
