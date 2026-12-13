"""Offline checks for the public mirror and the updater's registry boundaries."""
import base64
import hashlib
import io
import json
from urllib.error import HTTPError
from zipfile import ZipFile

import pytest

from deploy import cnb, image_pull, updater
from scripts import cnb_export, cnb_sync


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def release(version='0.4.17', mirrored=True):
    components = {}
    for name in ('web', 'browser'):
        ref = cnb.GHCR + '@' + digest((name + version).encode())
        components[name] = {'image': ref, 'index_image': ref}
    data = dict(version=version, manifest_version=2, schema=2,
                compatibility={'api': 1, 'database': 1, 'browser': 1}, components=components,
                image=components['web']['image'])
    url = cnb.SITE + '/-/releases/tag/' if mirrored else 'https://github.com/dh666i/dyfire/releases/tag/'
    return dict(tag_name='v' + version, draft=False, prerelease=False, mirrored=mirrored,
                name='Dyfire ' + version, id=17, published_at='2026-12-13T08:06:35Z',
                html_url=url + 'v' + version, body='<!-- dyfire-manifest ' + json.dumps(data) + ' -->')


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(updater, '_RELEASE_CACHE', {})
    monkeypatch.setattr(updater, '_LAYER_CACHE', {})
    monkeypatch.setattr(updater, 'write_state', lambda **kw: None)
    monkeypatch.setattr(updater, 'github_api', lambda *_: pytest.fail('Unexpected GitHub request'))


def test_anonymous_feed_and_registry_only_change_runtime_origin(monkeypatch):
    rows = [release(), release('0.4.16', False)]
    calls = []
    def fetch(req, timeout):
        calls.append(req.full_url)
        assert not req.has_header('Authorization')
        return io.BytesIO(json.dumps({'format': 1, 'releases': rows}).encode())
    monkeypatch.setattr(cnb, 'urlopen', fetch)
    latest = updater.latest(force=True)
    assert len(calls) == 1 and calls[0] == cnb.SITE + '/-/releases/latest/download/' + cnb.FEED
    assert latest['image'].startswith(cnb.IMAGE + '@')
    assert latest['components']['browser']['index_image'].startswith(cnb.GHCR + '@')
    assert updater.release_metadata('0.4.17') == latest
    assert updater.rollback_versions('0.4.17')[0]['image'].startswith(cnb.GHCR + '@')
    assert len(calls) == 1
    old = updater._release_from_payload(release(mirrored=False))
    assert not updater.component_status(latest, old, old)['component_update_available']
    assert updater._image_matches({'image': old['image']}, latest['image'])
    assert not updater._image_matches({'image': 'example.org/other@' + cnb.digest_of(old['image'])}, latest['image'])
    assert not updater._image_matches({'image': cnb.IMAGE + '@' + digest(b'other')}, latest['image'])
    monkeypatch.setattr(cnb, 'manifest', lambda key: (key, {'layers': [{'digest': digest(b'layer'), 'size': 5}]}))
    monkeypatch.setattr(updater, 'registry', lambda *a, **k: pytest.fail('GHCR credentials not needed'))
    assert updater.image_layers(old['image']) == updater.image_layers(latest['image'])


@pytest.mark.parametrize('bad', ['order', 'url', 'draft', 'schema', 'digest', 'offline'])
def test_invalid_or_unavailable_feed_falls_back_to_github(bad, monkeypatch):
    row = release()
    rows = [row]
    if bad == 'order':
        rows.append(release('0.4.18'))
    if bad == 'url':
        row['html_url'] = 'https://example.org'
    if bad == 'draft':
        row['draft'] = True
    if bad == 'schema':
        row['body'] = '{}'
    if bad == 'digest':
        row['body'] = row['body'].replace(cnb.GHCR, 'example.org/other')
    def feed(*args, **kwargs):
        if bad == 'offline':
            raise TimeoutError()
        return io.BytesIO(json.dumps({'format': 1, 'releases': rows}).encode())
    monkeypatch.setattr(cnb, 'urlopen', feed)
    monkeypatch.setattr(updater, 'github_api', lambda _: release(mirrored=False))
    assert updater.latest()['image'].startswith(cnb.GHCR + '@')


@pytest.mark.parametrize('web_only', [False, True])
def test_pull_falls_back_by_digest_and_checkpoints_actual_source(web_only, monkeypatch):
    item = updater._release_from_payload(release())
    web = item['image']
    browser = item['components']['browser']['image']
    fallback = cnb.GHCR + '@' + cnb.digest_of(web)
    calls, saved = [], []
    def pull(ref, layers, publish, *, timeout):
        calls.append(ref)
        if ref == web:
            raise RuntimeError('unavailable')
    monkeypatch.setattr(image_pull, 'pull', pull)
    monkeypatch.setattr(updater, 'image_layers', lambda _: {})
    monkeypatch.setattr(updater, 'checkpoint', lambda op, **fields: saved.append(fields['release']))
    selected = updater.pull_release(item, 'op', web_only=web_only)
    assert calls == [web, fallback] + ([] if web_only else [browser])
    assert saved == [selected]
    assert selected['image'] == selected['release_image'] == selected['components']['web']['image'] == fallback
    assert selected['components']['browser']['image'] == browser
    assert item['image'] == web


def test_cnb_docker_request_never_reads_ghcr_auth(monkeypatch):
    ref = cnb.IMAGE + '@' + digest(b'web')
    headers = []
    class Connection:
        def __init__(self, *args, **kwargs):
            pass
        def request(self, method, path, **kw):
            self.method = method
            if method == 'POST':
                headers.append(kw['headers']['X-Registry-Auth'])
        def getresponse(self):
            body = json.dumps({'RepoDigests': [ref]}).encode() if self.method == 'GET' else b''
            stream = io.BytesIO(body)
            stream.status = 200
            return stream
        def close(self):
            pass
    monkeypatch.setattr(image_pull, 'DockerConnection', Connection)
    monkeypatch.setattr(image_pull, 'registry_auth', lambda: pytest.fail('Unexpected credentials'))
    image_pull._pull_once(ref, {}, lambda _: None, timeout=4)
    assert [json.loads(base64.urlsafe_b64decode(h)) for h in headers] == [{}]


def test_only_missing_layers_and_all_configs_are_exported(tmp_path, monkeypatch):
    objects, components = {}, {}
    def part(raw):
        objects[digest(raw)] = raw
        return {'digest': digest(raw), 'size': len(raw)}
    present, new = part(b'present'), part(b'new')
    for name in ('web', 'browser'):
        config = part(name.encode())
        raw = json.dumps({'config': config, 'layers': [present, new]}).encode()
        components[name] = {'image': cnb.GHCR + '@' + part(raw)['digest']}
    record = {'components': components}
    monkeypatch.setattr(cnb_export, 'ghcr_token', lambda: 'github')
    monkeypatch.setattr(cnb, 'anonymous_token', lambda: 'anonymous')
    monkeypatch.setattr(cnb, 'exists', lambda key, token: key != new['digest'])
    monkeypatch.setattr(cnb_export, 'source', lambda kind, key, token: io.BytesIO(objects[key]))
    file = tmp_path / 'export.zip'
    cnb_export.export(record, file)
    with ZipFile(file) as z:
        assert set(z.namelist()) == {'web.json', 'browser.json', digest(b'web')[7:],
                                     digest(b'browser')[7:], digest(b'new')[7:]}
    assert cnb_sync.validate_bundle(file, record) == hashlib.sha256(file.read_bytes()).hexdigest()
    with ZipFile(file, 'a') as z:
        z.writestr('unrelated', 'must not be published')
    with pytest.raises(ValueError, match='Unexpected files'):
        cnb_sync.validate_bundle(file, record)


def test_existing_tag_conflict_is_never_treated_as_missing(monkeypatch):
    record = updater._manifest(release()['body'])
    monkeypatch.setattr(cnb, 'anonymous_token', lambda: 'anonymous')
    monkeypatch.setattr(cnb, 'manifest', lambda *_: (digest(b'other'), {}))
    with pytest.raises(ValueError, match='another digest'):
        cnb_sync.mirrored(record)
    def missing(*args):
        raise HTTPError('', 404, 'Not Found', {}, None)
    monkeypatch.setattr(cnb, 'manifest', missing)
    assert not cnb_sync.mirrored(record)
