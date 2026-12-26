"""Read-only site checks and alert transitions. Default CLI is strict."""
import argparse
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError
import urllib.request
from http.client import HTTPException


SITE = ('/health/ready', '/health/execution', '/api/version')
DELIVERY = '/health/delivery'
SCOPES = {'site': SITE, 'delivery': (DELIVERY,), 'all': (*SITE, DELIVERY)}
LABELS = {
    '/health/ready': '网站就绪',
    '/health/execution': '任务执行心跳',
    '/api/version': '版本接口',
    DELIVERY: '发送质量',
    'delivery_probe': '发送质量接口不可用',
}


def probe(base, path):
    request = urllib.request.Request(base.rstrip('/') + path, headers={
        'User-Agent': 'dyfire-availability/2', 'Cache-Control': 'no-cache',
    })
    code = None
    try:
        try:
            response = urllib.request.urlopen(request, timeout=12)
        except HTTPError as error:
            response = error
        with response:
            code = response.status
            if response.geturl() != request.full_url:
                return code, 'unavailable'
            value = json.loads(response.read(4096))
            if isinstance(value, dict):
                if path == DELIVERY and code == 503 and value.get('status') == 'degraded':
                    return code, 'degraded'
                if code == 200:
                    if path == '/api/version':
                        if isinstance(value.get('version'), str) and value['version'].strip():
                            return code, 'ready'
                    elif value.get('status') == 'ready':
                        if path == DELIVERY and response.headers.get('X-Dyfire-Delivery') == 'observing':
                            return code, 'observing'
                        return code, 'ready'
            return code, 'unavailable'
    except (OSError, HTTPException, ValueError, RecursionError):
        return code, 'unavailable'


def check(base='https://dyfire.cn', scope='all'):
    results = []
    for path in SCOPES[scope]:
        started = time.monotonic()
        for attempt in range(3):
            code, state = probe(base, path)
            if state != 'unavailable':
                break
            if attempt < 2:
                time.sleep(2)
        results.append(dict(endpoint=path, healthy=state in ('ready', 'observing'),
                            state=state, http=code, seconds=round(time.monotonic()-started, 2)))
    return results


def transitions(checks, previous):
    """An unobservable check can neither confirm recovery nor erase an alert."""
    active = set(previous)
    for row in checks:
        path, state = row['endpoint'], row['state']
        if path == DELIVERY:
            if state == 'unavailable':
                active.add('delivery_probe')
                continue
            active.discard('delivery_probe')
            if state == 'observing':
                continue
        if state == 'ready':
            active.discard(path)
        else:
            active.add(path)
    return active, active - previous, previous - active


def read_state(path, scope):
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding='utf-8'))
    allowed = set(SCOPES[scope])
    if DELIVERY in allowed:
        allowed.add('delivery_probe')
    if (not isinstance(data, dict) or data.get('scope') != scope or
            not isinstance(data.get('active'), list) or not set(data['active']) <= allowed):
        raise ValueError('Invalid monitor state')
    return set(data['active'])


def describe(keys):
    return '、'.join(LABELS[key] for key in sorted(keys)) or '无'


def report(checks, active, opened, closed):
    lines = ['## 监测结果', '', '| 检查 | 状态 | HTTP |', '|---|---|---|']
    for row in checks:
        lines.append(f"| {LABELS[row['endpoint']]} | {row['state']} | {row['http'] or '—'} |")
    lines.extend(['', '新增异常：' + describe(opened), '', '持续异常：' + describe(active-opened),
                  '', '已恢复：' + describe(closed)])
    if opened:
        print('::error title=新增异常::' + describe(opened))
    if active - opened:
        print('::warning title=异常持续，已合并提醒::' + describe(active-opened))
    if closed:
        print('::notice title=已恢复::' + describe(closed))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write('\n'.join(lines) + '\n')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            print('alert=' + str(bool(opened)).lower(), file=stream)
            print('changed=' + str(bool(opened or closed)).lower(), file=stream)
            print('ongoing=' + str(bool(active - opened)).lower(), file=stream)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--scope', choices=SCOPES, default='all')
    parser.add_argument('--state-file', type=Path, help='Report only new failures across scheduled checks')
    args = parser.parse_args(argv)
    results = check(scope=args.scope)
    print(json.dumps({'checks': results}, indent=2))
    path = args.state_file
    previous = read_state(path, args.scope) if path else set()
    active, opened, closed = transitions(results, previous)
    if path and active != previous:
        data = {'scope': args.scope, 'active': sorted(active)}
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data), encoding='utf-8')
        tmp.replace(path)
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        report(results, active, opened, closed)
    elif path:
        print(json.dumps({'opened': sorted(opened), 'active': sorted(active), 'closed': sorted(closed)}))
    return int(bool(opened))


if __name__ == '__main__':
    raise SystemExit(main())
