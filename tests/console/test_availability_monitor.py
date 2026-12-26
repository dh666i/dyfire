"""Offline probes and the administrator's delivery incident lifecycle."""
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from sqlalchemy import select

from scripts import check_availability as monitor
from spark_console.db import session_scope
from spark_console.models import DouyinAccount, SparkTask, TaskRun, User, utc_now
from spark_console.ops_history import (
    collect_delivery_state, delivery_incident, history_path, record_delivery_state,
)
from tests.console.test_studio_api import site


@pytest.fixture(autouse=True)
def isolate_actions_environment(monkeypatch):
    """Simulated incidents must not affect the workflow running these tests."""
    for key in ('GITHUB_ACTIONS', 'GITHUB_STEP_SUMMARY', 'GITHUB_OUTPUT'):
        monkeypatch.delenv(key, raising=False)


class Response(BytesIO):
    def __init__(self, url, body, headers=None):
        super().__init__(body)
        self.url = url
        self.status = 200
        self.headers = headers or {}

    def geturl(self):
        return self.url


def test_real_http_errors_have_distinct_meanings(monkeypatch):
    calls = []

    def read(req, timeout):
        calls.append(req.selector)
        if req.selector == monitor.DELIVERY:
            raise HTTPError(req.full_url, 503, 'bad', {}, BytesIO(b'{"status":"degraded","request_id":"private"}'))
        return Response(req.full_url, b'{"version":"1.0"}' if req.selector == '/api/version' else b'{"status":"ready"}')

    monkeypatch.setattr(monitor.urllib.request, 'urlopen', read)
    assert monitor.main(['--scope', 'site']) == 0
    assert calls == list(monitor.SITE)
    assert monitor.main(['--scope', 'delivery']) == 1
    assert calls.count(monitor.DELIVERY) == 1
    result = monitor.check()[-1]
    assert result['http'] == 503 and result['state'] == 'degraded' and not result['healthy']
    assert 'private' not in str(result)


@pytest.mark.parametrize('failure', ['timeout', 'redirect', 'invalid', 'gateway', 'unexpected'])
def test_unreadable_check_never_means_recovery(monkeypatch, failure):
    calls = []

    def read(req, timeout):
        calls.append(req.selector)
        if failure == 'timeout':
            raise TimeoutError
        if failure == 'redirect':
            return Response('https://other.invalid/', b'{"status":"ready"}')
        if failure == 'invalid':
            return Response(req.full_url, b'null')
        if failure == 'gateway':
            raise HTTPError(req.full_url, 503, 'gateway', {}, BytesIO(b'<html>not ready</html>'))
        raise HTTPError(req.full_url, 500, 'bad', {}, BytesIO(b'{"status":"degraded"}'))

    monkeypatch.setattr(monitor.urllib.request, 'urlopen', read)
    monkeypatch.setattr(monitor.time, 'sleep', lambda *_: None)
    results = monitor.check(scope='delivery')
    assert len(calls) == 3 and results[0]['state'] == 'unavailable'
    assert monitor.transitions(results, {monitor.DELIVERY}) == (
        {monitor.DELIVERY, 'delivery_probe'}, {'delivery_probe'}, set())


def test_scheduled_transitions_persist_and_manual_check_stays_strict(tmp_path, monkeypatch, capsys):
    state = tmp_path / 'monitor.json'
    summary = tmp_path / 'summary'
    output = tmp_path / 'output'
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    argv = ['--scope', 'delivery', '--state-file', str(state)]
    monkeypatch.setattr(monitor, 'probe', lambda *_: (503, 'degraded'))
    assert monitor.main(argv) == 1
    assert '::error' in capsys.readouterr().out
    assert output.read_text().splitlines() == ['alert=true', 'changed=true', 'ongoing=false']
    before = state.read_bytes()
    assert monitor.main(argv) == 0
    assert '::warning' in capsys.readouterr().out
    assert monitor.main(['--scope','delivery']) == 1
    assert state.read_bytes() == before
    capsys.readouterr()
    monkeypatch.setattr(monitor, 'probe', lambda *_: (200, 'observing'))
    assert monitor.main(argv) == 0
    assert '::notice' not in capsys.readouterr().out
    assert state.read_bytes() == before
    monkeypatch.setattr(monitor, 'probe', lambda *_: (200, 'ready'))
    assert monitor.main(argv) == 0
    assert '::notice' in capsys.readouterr().out
    assert monitor.read_state(state, 'delivery') == set()
    assert monitor.main(argv) == 0
    assert '::notice' not in capsys.readouterr().out
    monkeypatch.setattr(monitor, 'probe', lambda *_: (503, 'degraded'))
    assert monitor.main(argv) == 1
    assert '持续异常' in summary.read_text(encoding='utf-8')
    with pytest.raises(ValueError):
        monitor.read_state(state, 'site')


def test_new_outage_not_hidden_by_current_alert():
    ready, execution, version = monitor.SITE
    checks = [dict(endpoint=p, state='ready' if p == version else 'unavailable') for p in monitor.SITE]
    assert monitor.transitions(checks, {ready}) == ({ready, execution}, {execution}, set())
    assert monitor.transitions(checks, {ready,execution}) == ({ready, execution}, set(), set())


def test_small_sample_not_sent_as_recovery(monkeypatch, site):
    client, _ = site
    r = client.get('/health/delivery')
    assert r.json() == {'status':'ready'}
    assert r.headers['X-Dyfire-Delivery'] == 'observing'
    monkeypatch.setattr(monitor.urllib.request, 'urlopen',
                        lambda req, timeout: Response(req.full_url, r.content, r.headers))
    assert monitor.check(scope='delivery')[0]['state'] == 'observing'


def test_admin_incident_survives_midnight_read_and_reopens(site):
    client, (account, other) = site
    engine = client.app.state.engine
    now = utc_now()
    path = history_path(client.app.state.settings)
    with session_scope(engine) as db:
        owner = db.get(DouyinAccount, account).owner_user_id
        task = SparkTask(owner_user_id=db.get(DouyinAccount, other).owner_user_id,
                         douyin_account_id=other, target_name='fixture',send_time='09:30',message_template='test')
        db.add(task)
        db.flush()
        for i in range(5):
            db.add(TaskRun(task_id=task.id,scheduled_for=now-timedelta(minutes=10+i),
                           status='submitted_unconfirmed',execution_version='fixture'))
    assert not any(i['title'].startswith('发送质量') for i in client.get('/api/attention').json()['items'])
    with session_scope(engine) as db:
        db.get(User, owner).role = 'admin'

    def item():
        items = [i for i in client.get('/api/attention').json()['items'] if i['title'].startswith('发送质量')]
        assert len(items) == 1
        return items[0]

    initial = item()
    assert initial['title'] == '发送质量异常'
    record_delivery_state(path, {'status':'degraded','sample':5},now-timedelta(days=1))
    collect_delivery_state(engine,path,now)
    assert delivery_incident(path) == (1,int((now-timedelta(days=1)).timestamp()),None)
    assert item()['id'] == initial['id']
    response = client.post('/api/attention/read',json={
        'csrf_token':client.get('/api/attention').json()['csrf'], 'item_id':initial['id']})
    assert response.status_code == 200
    assert item()['read']
    record_delivery_state(path,{'status':'ready','sample':0},now)
    assert delivery_incident(path)[2] is None
    with session_scope(engine) as db:
        for run in db.scalars(select(TaskRun)):
            run.status = 'success'
    collect_delivery_state(engine,path,now)
    recovered = item()
    assert recovered['title'] == '发送质量已恢复' and recovered['category'] == 'account_recovered'
    assert recovered['id'] != initial['id'] and not recovered['read']
    collect_delivery_state(engine,path,now+timedelta(minutes=1))
    assert item()['id'] == recovered['id']
    with session_scope(engine) as db:
        for run in db.scalars(select(TaskRun)):
            run.status = 'submitted_unconfirmed'
    collect_delivery_state(engine,path,now+timedelta(minutes=2))
    assert delivery_incident(path)[0] == 2
    assert item()['id'] != initial['id'] and not item()['read']
    with session_scope(engine) as db:
        db.get(User,owner).role = 'user'
    assert not any(i['title'].startswith('发送质量') for i in client.get('/api/attention').json()['items'])


def test_workflows_use_distinct_scopes_and_save_after_failure():
    for name, scope in [('availability','site'), ('delivery-quality','delivery')]:
        source = Path(f'.github/workflows/{name}.yml').read_text(encoding='utf-8')
        assert f'--scope {scope} --state-file' in source
        assert f'dyfire-monitor-{scope}-' in source
        assert 'always() && steps.probe.outputs.changed' in source
        assert 'persist-credentials: false' in source
        assert 'continue-on-error' not in source
