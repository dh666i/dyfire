"""Publish a reviewed main checkout. Never stage application files or deploy."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from scripts.release_candidate import (
    REPO, gh_json, load_release_notes, output, validate_candidate, wait_for_candidate,
)
from scripts.runtime_images import LOCK, validate

SOURCE = f'https://github.com/{REPO}.git'
VERSIONS = ['VERSION', 'frontend/package.json', 'frontend/package-lock.json']


def next_version(version, increment):
    if not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', version):
        raise ValueError('Invalid version')
    major, minor, patch = map(int, version.split('.'))
    return {'current': version, 'patch': f'{major}.{minor}.{patch+1}',
            'minor': f'{major}.{minor+1}.0'}[increment]


def wait_for_release(tag, commit, timeout=2100):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runs = gh_json('api', f'repos/{REPO}/actions/workflows/release.yml/runs?head_sha={commit}&per_page=30')
        matches = [r for r in runs['workflow_runs'] if r.get('head_sha') == commit
                   and r.get('head_branch') == tag and r.get('event') in ('push','workflow_dispatch')]
        if matches:
            latest = max(matches, key=lambda r:r['id'])
            if latest.get('conclusion') == 'success':
                return
            if latest.get('status') == 'completed':
                raise RuntimeError('Release workflow failed. Inspect the existing tag before resuming.')
        time.sleep(15)
    raise TimeoutError('Release not ready. Retry current after checking GitHub.')


def git(*args):
    return output(['git', *args]).strip()


def run(*args):
    subprocess.run(list(args), check=True)


def prepare(version, target):
    if git('branch','--show-current') != 'main' or git('status','--porcelain','--untracked-files=no'):
        raise RuntimeError('Use a clean, reviewed main checkout. No application files are staged automatically.')
    notes = Path('docs') / f'release-{target}.md'
    load_release_notes(target)
    if not git('ls-files', '--', notes.as_posix()):
        raise RuntimeError('Commit the reviewed release notes first')
    if version != target:
        old = f'"version": "{version}"'
        new = f'"version": "{target}"'
        replacements = {}
        for name, count in zip(VERSIONS[1:], (1,2)):
            raw = Path(name).read_bytes()
            if raw.count(old.encode()) < count:
                raise ValueError('Unexpected package version metadata')
            replacements[name] = raw.replace(old.encode(),new.encode(),count)
        for name, raw in replacements.items():
            Path(name).write_bytes(raw)
        Path('VERSION').write_text(target+'\n', encoding='utf-8')
    run(sys.executable,'scripts/check_version.py')
    run(sys.executable,'scripts/check_release_notes.py')
    if version != target:
        run('git','commit','--only','-m','Release v'+target,'--',*VERSIONS)
    return git('rev-parse','HEAD')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('increment',choices=['patch','minor','current'],nargs='?',default='current')
    parser.add_argument('--execute',action='store_true')
    args=parser.parse_args()
    version=Path('VERSION').read_text().strip()
    target=next_version(version,args.increment)
    tag='v'+target
    validate(json.loads(LOCK.read_text()))
    print(f'{tag}  GitHub main -> verified candidate -> GitHub Release -> CNB',flush=True)
    if not args.execute:
        print('Dry run only. No changes. Review docs/release-'+target+'.md before publication.')
        return
    if git('rev-parse','--show-prefix'):
        raise RuntimeError('Run from the repository root')
    remote_tag=git('ls-remote','--refs',SOURCE,'refs/tags/'+tag)
    if remote_tag and version!=target:
        raise RuntimeError('Release tag already exists')
    commit=prepare(version,target)
    if remote_tag and remote_tag.split()[0]!=commit:
        raise RuntimeError('Existing tag belongs to another commit')
    if not remote_tag:
        run('git','push',SOURCE,commit+':refs/heads/main')
    with tempfile.TemporaryDirectory() as folder:
        directory=Path(folder)
        run_id=wait_for_candidate(commit,directory,3600)
        candidate=json.loads((directory/'candidate.json').read_text(encoding='utf-8'))
        validate_candidate(candidate,commit=commit,version=target,run_id=run_id)
    if git('ls-remote','--refs',SOURCE,'refs/heads/main').split()[0]!=commit:
        raise RuntimeError('Remote main changed. Review before publication.')
    if not remote_tag:
        run('git','push',SOURCE,commit+':refs/tags/'+tag)
    wait_for_release(tag,commit)
    if gh_json('api',f'repos/{REPO}/releases/latest')['tag_name']!=tag:
        raise RuntimeError('Latest release changed. CNB synchronization stopped.')
    from scripts.cnb_sync import main as sync
    sync(expected_tag=tag)


if __name__=='__main__':
    main()
