"""Locally initiated distribution of an already verified Dyfire release."""
import functools
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from urllib.parse import unquote, urlsplit
from urllib.error import HTTPError
from zipfile import ZipFile

from deploy import cnb
from scripts.cnb_release import published
from scripts.release_candidate import REPO, gh_json, output

CLI = '@cnbcool/cnb-cli@1.25.39'
ENV = dict(os.environ, CNB_API_ENDPOINT='https://api.cnb.cool', GIT_TERMINAL_PROMPT='0')


@functools.lru_cache(maxsize=1)
def executable():
    # Invoke node directly so that Windows cmd.exe cannot reinterpret arguments.
    locator = ['where.exe', 'cnb'] if os.name == 'nt' else ['which', 'cnb']
    bins = output([shutil.which('npm'), 'exec', '--yes', '--registry=https://registry.npmjs.org',
                   '--package=' + CLI, '--', *locator]).splitlines()
    for entry in bins:
        package = Path(entry).parent.parent / '@cnbcool' / 'cnb-cli'
        if (package / 'bin/cnb.js').is_file():
            info = json.loads((package / 'package.json').read_text(encoding='utf-8'))
            if info['name'] + '@' + info['version'] == CLI:
                return ['node', str(package / 'bin/cnb.js')]
    raise RuntimeError('CNB CLI 1.25.39 is required')


def cli(module, command, *args, missing=False):
    result = subprocess.run([*executable(), module, command, '--repo', cnb.REPO, *args, '-v'],
                            capture_output=True, env=ENV, timeout=90)
    try:
        response = json.loads(result.stdout or result.stderr)
    except ValueError:
        raise RuntimeError(f'CNB {command} failed. Check cnb status and permissions.') from None
    if response['status'] == 404 and missing:
        return None
    if result.returncode or response['status'] not in (200, 201, 202, 204):
        raise RuntimeError(f"CNB {command} failed (HTTP {response['status']})")
    return response.get('data')


def upload(release_id, file, name, ttl):
    size = file.stat().st_size
    result = cli('releases', 'post-release-asset-upload-url', '--release-id', release_id,
                 '--asset-name', name, '--size', str(size), '--ttl', str(ttl))
    put = urlsplit(result['upload_url'])
    verify = urlsplit(result['verify_url'])
    prefix = f'/{cnb.REPO}/-/releases/{release_id}/asset-upload-confirmation/'
    if (put.scheme != 'https' or put.netloc != 'asset.cnb.cool' or
            verify.scheme != 'https' or verify.netloc != 'api.cnb.cool' or not verify.path.startswith(prefix)):
        raise ValueError('Invalid CNB upload endpoint')
    code, path = verify.path[len(prefix):].split('/', 1)
    connection = http.client.HTTPSConnection(put.netloc, timeout=300, blocksize=256 * 1024)
    try:
        with file.open('rb') as data:
            connection.request('PUT', put.path + '?' + put.query, data, {'Content-Length': str(size)})
        response = connection.getresponse()
        if response.status not in (200, 201, 204):
            raise RuntimeError(f'CNB upload failed (HTTP {response.status})')
    finally:
        connection.close()
    cli('releases', 'post-release-asset-upload-confirmation', '--release-id', release_id,
        '--upload-token', unquote(code), '--asset-path', unquote(path), '--ttl', str(ttl))


def validate_bundle(file, record):
    """Reject unrelated entries, incomplete blobs or a different release."""
    with ZipFile(file) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.infolist()) or any(x.compress_type != 0 for x in archive.infolist()):
            raise ValueError('Invalid export layout')
        allowed = {}
        for name, component in record['components'].items():
            entry = name + '.json'
            names.remove(entry)
            if archive.getinfo(entry).file_size > 2_000_000:
                raise ValueError('Oversized manifest')
            raw = archive.read(entry)
            if 'sha256:' + hashlib.sha256(raw).hexdigest() != cnb.digest_of(component['image']):
                raise ValueError('Exported manifest does not match the release')
            manifest = json.loads(raw)
            if manifest['config']['digest'][7:] not in names:
                raise ValueError('Missing runtime configuration')
            for part in [manifest['config'], *manifest['layers']]:
                if not cnb.DIGEST.fullmatch(part['digest']):
                    raise ValueError('Invalid descriptor')
                allowed[part['digest'][7:]] = part['size']
        if names - allowed.keys():
            raise ValueError('Unexpected files in export')
        for name in names:
            if archive.getinfo(name).file_size != allowed[name]:
                raise ValueError('Incorrect blob size')
            checksum = hashlib.sha256()
            with archive.open(name) as stream:
                while block := stream.read(1024 * 1024):
                    checksum.update(block)
            if checksum.hexdigest() != name:
                raise ValueError('Invalid blob content')
    with file.open('rb') as stream:
        checksum = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            checksum.update(block)
    return checksum.hexdigest()


def mirrored(record):
    """A missing tag can be created. A conflicting tag must never be overwritten."""
    token = cnb.anonymous_token()
    complete = True
    for name, component in record['components'].items():
        expected = cnb.digest_of(component['image'])
        reference = name + '-' + record['version']
        try:
            actual, _ = cnb.manifest(reference, token)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            complete = False
            continue
        if actual != expected:
            raise ValueError(f'CNB {reference} already exists with another digest')
        cnb.manifest(expected, token)
    return complete


def import_config(record, checksum):
    version = record['version']
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise ValueError('Invalid import request')
    url = f'{cnb.SITE}/-/releases/download/v{version}/dyfire-import-{checksum[:16]}.zip'
    commands = [
        'set -eu',
        'mkdir -p /tmp/dyfire-oci/blobs',
        'cd /tmp/dyfire-oci',
        f'curl --proto "=https" -fsSL --retry 3 --max-time 300 -o export.zip {url}',
        f'echo "{checksum}  export.zip" | sha256sum -c -',
        'unzip -q export.zip -d blobs',
        'printenv CNB_TOKEN | skopeo login --username cnb --password-stdin docker.cnb.cool',
    ]
    for name in ('web', 'browser'):
        digest = cnb.digest_of(record['components'][name]['image'])
        ref = f'docker://{cnb.IMAGE}:{name}-{version}'
        commands.extend([
            f'echo "{digest[7:]}  blobs/{name}.json" | sha256sum -c -',
            f'cp blobs/{name}.json blobs/manifest.json',
            f'skopeo copy --retry-times 2 --preserve-digests dir:blobs {ref}',
            f'skopeo inspect --raw {ref} > result.json',
            f'echo "{digest[7:]}  result.json" | sha256sum -c -',
        ])
    pipeline = {'docker': {'image': 'debian:bookworm-slim'}, 'stages': [
        {'name': 'Tools', 'script': ['apt-get update -qq', 'apt-get install -y -qq --no-install-recommends ca-certificates curl unzip skopeo']},
        {'name': 'Import verified OCI layers', 'script': commands},
    ]}
    return json.dumps({'main': {'api_trigger_dyfire': [pipeline]}})


def start_import(record, checksum):
    run = cli('build', 'start-build', '--branch', 'main', '--event', 'api_trigger_dyfire',
              '--config', import_config(record, checksum), '--sync', 'false')
    print(run['buildLogUrl'], flush=True)
    return run['sn']


def sync_code(tag, record):
    # Never copy the working tree, other refs, or commits kept only on this PC.
    source = f'https://github.com/{REPO}.git'
    subprocess.run(['git', 'fetch', '--no-tags', source, 'refs/heads/main'], check=True, timeout=180)
    tip = output(['git', 'rev-parse', 'FETCH_HEAD']).strip()
    subprocess.run(['git', 'merge-base', '--is-ancestor', record['commit'], tip], check=True)
    helper = f'!npx --yes --registry=https://registry.npmjs.org {CLI} git-credential'
    target = cnb.SITE + '.git'
    git = ['git', '-c', 'credential.helper=', '-c', 'credential.helper=' + helper,
           '-c', 'http.followRedirects=false']
    subprocess.run(git + ['push', target, f'{tip}:refs/heads/main', f'refs/tags/{tag}:refs/tags/{tag}'],
                   env=ENV, check=True, timeout=300)
    refs = output(git + ['ls-remote', target, 'refs/heads/main', 'refs/tags/' + tag], env=ENV).splitlines()
    if (f'{tip}\trefs/heads/main' not in refs or
            output(['git', 'rev-parse', 'refs/tags/' + tag]).strip() + '\trefs/tags/' + tag not in refs):
        raise ValueError('CNB Git references do not match GitHub')


def export_bundle(tag, directory):
    request_id = uuid.uuid4().hex
    subprocess.run(['gh', 'workflow', 'run', 'cnb-export.yml', '-R', REPO, '--ref', 'main',
                    '-f', 'tag=' + tag, '-f', 'request=' + request_id], check=True, timeout=60)
    deadline = time.monotonic() + 1020
    while time.monotonic() < deadline:
        history = gh_json('api', f'repos/{REPO}/actions/workflows/cnb-export.yml/runs?event=workflow_dispatch&branch=main&per_page=30')
        run = next((item for item in history['workflow_runs']
                    if item['display_title'] == f'CNB export {tag} / {request_id}'), None)
        if run and run['status'] == 'completed':
            if run['conclusion'] != 'success':
                raise RuntimeError('GitHub export failed: ' + run['html_url'])
            subprocess.run(['gh', 'run', 'download', str(run['id']), '-R', REPO, '-n', 'cnb-export',
                            '-D', str(directory)], check=True, timeout=3600)
            return directory / 'cnb-export.zip'
        time.sleep(8)
    raise TimeoutError('Timed out waiting for the verified export')


def publish_images(record, release, directory):
    if mirrored(record):
        print('Both image digests are already available on CNB. No transfer needed.')
        return
    file = export_bundle(release['tag_name'], directory)
    checksum = validate_bundle(file, record)
    name = 'dyfire-import-' + checksum[:16] + '.zip'
    asset = next((item for item in release['assets'] if item['name'] == name), None)
    if asset is None:
        upload(release['id'], file, name, 1)
    elif asset['hash_value'] != checksum:
        raise ValueError('Conflicting CNB transfer artifact')
    sn = start_import(record, checksum)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        state = cli('build', 'get-build-status', '--sn', sn)['status']
        if state == 'success' and mirrored(record):
            return
        if state in ('error', 'cancel', 'failed', 'canceled'):
            raise RuntimeError('CNB import failed: ' + sn)
        time.sleep(8)
    raise TimeoutError('CNB did not confirm both runtime digests')


def ensure_release(release, directory):
    tag = release['tag_name']
    notes = release['body'].split('<!-- dyfire-manifest', 1)[0].strip()
    current = cli('releases', 'get-release-by-tag', '--tag', tag, missing=True)
    if current is None:
        body = directory / 'release.md'
        body.write_text(notes, encoding='utf-8')
        cli('releases', 'post-release', '--tag-name', tag, '--name', 'Dyfire ' + tag[1:],
            '--body-file', str(body), '--make-latest', 'false')
        current = cli('releases', 'get-release-by-tag', '--tag', tag)
    if (current['tag_name'] != tag or current['draft'] or current['prerelease']
            or current['body'].replace('\r\n', '\n').strip() != notes.replace('\r\n', '\n')):
        raise ValueError('Conflicting CNB release, refusing to overwrite it')
    return current


def build_feed(release):
    # Preserve recent pre-migration rollback targets even when GitHub is unavailable.
    rows = []
    current = release['tag_name']
    history = gh_json('api', f'repos/{REPO}/releases?per_page=15')
    history = [x for x in history if re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', x['tag_name'])]
    history.sort(key=lambda x: tuple(map(int, x['tag_name'][1:].split('.'))), reverse=True)
    for entry in [release, *history]:
        tag = entry['tag_name']
        if (entry['draft'] or entry['prerelease'] or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag)
                or any(item['tag_name'] == tag for item in rows)):
            continue
        if tuple(map(int, tag[1:].split('.'))) > tuple(map(int, current[1:].split('.'))):
            raise RuntimeError('GitHub latest release changed during sync')
        found = re.search(r'<!--\s*dyfire-manifest\s+(\{.*?\})\s*-->', entry['body'] or '', re.S)
        if not found:
            continue
        manifest = json.loads(found[1])
        if manifest.get('version') != tag[1:] or manifest.get('manifest_version') != 2:
            continue
        row = {key: entry[key] for key in ('tag_name', 'name', 'body', 'draft', 'prerelease', 'published_at', 'id')}
        row['mirrored'] = tag == current or mirrored(manifest)
        row['html_url'] = (cnb.SITE + '/-/releases/tag/' if row['mirrored'] else
                           f'https://github.com/{REPO}/releases/tag/') + tag
        rows.append(row)
        if len(rows) >= 4:
            break
    if not rows or rows[0]['tag_name'] != current:
        raise ValueError('Missing current release')
    return rows


def publish_feed(release, directory):
    tag = release['tag_name']
    current = cli('releases', 'get-release-by-tag', '--tag', tag)
    if not any(asset['name'] == cnb.FEED for asset in current['assets']):
        file = directory / cnb.FEED
        file.write_text(json.dumps({'format': 1, 'releases': build_feed(release)}, ensure_ascii=False),
                        encoding='utf-8')
        upload(current['id'], file, cnb.FEED, 0)
    reader = cnb.feed(tag)[0]
    if reader['body'] != release['body']:
        raise RuntimeError('CNB feed differs from the published release')
    if gh_json('api', f'repos/{REPO}/releases/latest')['id'] != release['id']:
        raise RuntimeError('A newer GitHub release appeared during sync')
    if not current['is_latest']:
        cli('releases', 'patch-release', '--release-id', current['id'], '--make-latest', 'true')
    if cnb.feed()[0] != reader:
        raise RuntimeError('CNB latest is not yet visible. Retry synchronization.')


def main(expected_tag=None):
    tag = gh_json('api', f'repos/{REPO}/releases/latest')['tag_name']
    if expected_tag and tag != expected_tag:
        raise ValueError('GitHub release changed before synchronization')
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise ValueError('A stable GitHub release is required')
    subprocess.run(['git', 'fetch', '--no-tags', f'https://github.com/{REPO}.git',
                    f'refs/tags/{tag}:refs/tags/{tag}'], timeout=180, check=True)
    record, release = published(tag)
    sync_code(tag, record)
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        remote = ensure_release(release, directory)
        publish_images(record, remote, directory)
        publish_feed(release, directory)
    print(f'Verified {tag} at {cnb.SITE}/-/releases/tag/{tag}')


if __name__ == '__main__':
    main()
