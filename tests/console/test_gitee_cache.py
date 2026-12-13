import hashlib
import io
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag

from deploy import gitee_cache as cache, image_pull, snapshot_inventory, updater
from scripts import gitee_mirror as mirror


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def test_cache_pieces_bound_to_layer_index_and_recipient(monkeypatch):
    key = cache.X25519PrivateKey.generate()
    other = cache.X25519PrivateKey.generate()
    public = key.public_key()
    monkeypatch.setattr(cache, 'CHUNK', 4)
    data = b'123456789'
    parts = list(cache.pieces(public, digest(data), len(data)))
    assert [n for _, n in parts] == [4, 4, 1]
    name = parts[0][0]
    assert cache.NAME.fullmatch(name)
    sealed = cache.seal(public, name, data[:4])
    assert len(sealed) == 4 + cache.OVERHEAD
    assert cache.unseal(key, name, sealed) == b'1234'
    for who, label, value in [(key, parts[1][0], sealed), (other, name, sealed),
                              (key, name, sealed[:-1]+bytes([sealed[-1]^1]))]:
        with pytest.raises(InvalidTag):
            cache.unseal(who, label, value)


def test_ingest_checks_full_digest_before_ctr(monkeypatch):
    key = cache.X25519PrivateKey.generate()
    data = b'hello containerd'
    monkeypatch.setattr(cache, 'CHUNK', 5)
    imported = []
    def fetch(name, length, deadline, tick):
        offset = int(name[-7:-4])*cache.CHUNK
        return cache.seal(key.public_key(), name, data[offset:offset+cache.CHUNK])
    def run(args, stdin, **kwargs):
        imported.append((args, stdin.read()))
    monkeypatch.setattr(cache, 'fetch', fetch)
    monkeypatch.setattr(cache.subprocess, 'run', run)
    with pytest.raises(ValueError, match='match GHCR'):
        cache.ingest(key, digest(b'other'), len(data), time.monotonic()+5, lambda _: None)
    assert not imported
    cache.ingest(key, digest(data), len(data), time.monotonic()+5, lambda _: None)
    assert imported[0][1] == data
    assert digest(data) in imported[0][0]
    assert '--expected-size' in imported[0][0] and '--expected-digest' in imported[0][0]


def test_cache_fetch_length_deadline_and_origin(monkeypatch):
    name = next(cache.pieces(cache.X25519PrivateKey.generate().public_key(), digest(b'ab'), 2))[0]
    def response(*args, **kwargs):
        stream = io.BytesIO(b'ab')
        stream.status, stream.headers = 200, {}
        return stream
    monkeypatch.setattr(cache, 'build_opener', lambda *_: SimpleNamespace(open=response))
    for n in [1, 3]:
        with pytest.raises(ValueError):
            cache.fetch(name, n, time.monotonic()+10, lambda _: None)
    with pytest.raises(TimeoutError):
        cache.fetch(name, 2, 0, lambda _: None)
    with pytest.raises(ValueError):
        cache.fetch('../bad', 2, 0, lambda _: None)
    assert cache.fetch(name, 2, time.monotonic()+10, lambda _: None) == b'ab'
    for link in ['https://gitee.com.example.org/x', 'http://gitee.com/x',
                 'https://gitee.com:444/x', 'https://user@gitee.com/x']:
        with pytest.raises(ValueError):
            cache.CacheRedirect().redirect_request(None, None, 302, '', {}, link)


def test_manifest_verified_or_falls_back(monkeypatch, tmp_path):
    raw = b'{"layers":[]}'
    key = cache.X25519PrivateKey.generate()
    path = tmp_path/'secrets/gitee-cache.pem'
    path.parent.mkdir()
    path.touch()
    monkeypatch.setattr(updater, 'ROOT', tmp_path)
    monkeypatch.setattr(cache, 'load_key', lambda _: key)
    monkeypatch.setattr(cache, 'fetch', lambda name, *a, **kw: cache.seal(key.public_key(), name, raw))
    monkeypatch.setattr(updater, 'registry', lambda *a, **kw: ({'fallback': True}, {}))
    assert updater.layer_manifest(digest(raw), '') == json.loads(raw)
    assert updater.layer_manifest(digest(b'changed'), '') == {'fallback': True}


def test_warm_skips_present_and_tiny_layers(monkeypatch, tmp_path):
    key = tmp_path/'test.pem'
    key.touch()
    monkeypatch.setattr(cache, 'load_key', lambda _: object())
    monkeypatch.setattr(cache.shutil, 'which', lambda _: 'ctr')
    monkeypatch.setattr(cache.subprocess, 'check_output', lambda *a, **kw: digest(b'present')+'\n')
    calls, events = [], []
    monkeypatch.setattr(cache, 'ingest', lambda k, d, n, *_: calls.append((d, n)))
    layers = {digest(b'present'): 90000, digest(b'tiny'): 1, digest(b'new'): 100000}
    assert cache.warm(layers, events.append, key, time.monotonic()+30) == 100000
    assert calls == [(digest(b'new'), 100000)]
    assert events[-1]['reused_bytes'] == 90000 and events[-1]['percent'] < 100


@pytest.mark.parametrize('fail', [False, True])
def test_prefetch_does_not_replace_docker_verification(monkeypatch, fail):
    calls, events = [], []
    monkeypatch.setenv('DYFIRE_DEPLOY_DIR', '/test')
    monkeypatch.setattr(image_pull, '_present', lambda _: False)
    def prefetch(*args):
        calls.append('mirror')
        if fail:
            raise TimeoutError('private error')
    monkeypatch.setattr(cache, 'prefetch', prefetch)
    monkeypatch.setattr(image_pull, '_pull_once', lambda image, *a, **kw: calls.append(image))
    image = image_pull.IMAGE+'@'+digest(b'manifest')
    image_pull.pull(image, {digest(b'layer'): 90000}, events.append)
    assert calls == ['mirror', image]
    assert 'private error' not in str(events)
    if fail:
        assert events[0]['source'] == 'ghcr'


def test_publisher_only_reuses_common_verified_layers(monkeypatch):
    layer = {'digest': digest(b'data'), 'size': 100000}
    raw = json.dumps({'layers': [layer, {'digest': digest(b'other'), 'size': 10}]}).encode()
    item = {'image': image_pull.IMAGE+'@'+digest(raw)}
    monkeypatch.setattr(mirror, 'read_registry', lambda *a: raw)
    layers, manifests = mirror.cache_plan({'components': {'web':item, 'browser':item}}, 'test')
    assert layers == {digest(raw): len(raw), layer['digest']:layer['size']}
    assert manifests == {digest(raw): raw}


def test_mirror_roundtrip_idempotent_and_preserves_unrelated_assets(monkeypatch):
    key = cache.X25519PrivateKey.generate()
    raw = b'roundtrip'
    stored = {}
    monkeypatch.setattr(cache, 'CHUNK', 4)
    monkeypatch.setattr(mirror, 'registry_auth', lambda: 'fake')
    monkeypatch.setattr(mirror, 'cache_plan', lambda *args: ({digest(raw):len(raw)}, {digest(raw):raw}))
    monkeypatch.setattr(mirror, 'cache_release', lambda _: 3)
    monkeypatch.setattr(mirror, 'attachments', lambda _: {
        **{name:{'size':len(data)} for name, data in stored.items()}, 'keep.txt':{'size':2}})
    uploads = []
    def add(_, name, value):
        uploads.append(name)
        stored[name] = value
    monkeypatch.setattr(mirror, 'upload', add)
    for _ in range(2):
        mirror.sync_cache({'commit':'test'}, key.public_key())
    assert len(uploads) == 3
    assert b''.join(cache.unseal(key, n, stored[n]) for n in uploads) == raw


def test_publisher_rejects_unrelated_release(monkeypatch):
    monkeypatch.setattr(mirror, 'api', lambda *a, **kw: {'tag_name':cache.TAG, 'body':'other'})
    with pytest.raises(ValueError, match='unrelated'):
        mirror.cache_release('a'*40)


def test_snapshot_empty_wal_is_equivalent_but_nonempty_log_is_checked(tmp_path):
    folder = tmp_path/'data'
    folder.mkdir()
    with sqlite3.connect(folder/'spark.db') as db:
        db.execute('CREATE TABLE sample (id INTEGER)')
    db.close()
    snapshot_inventory.seal_snapshot(tmp_path)
    wal = folder/'spark.db-wal'
    wal.touch()
    assert snapshot_inventory.verify_snapshot(tmp_path)['verified']
    wal.write_bytes(b'not an empty WAL')
    assert not snapshot_inventory.verify_snapshot(tmp_path)['verified']
