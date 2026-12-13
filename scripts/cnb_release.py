"""Only the public GitHub main branch and a proven stable release may be mirrored."""
import json
from pathlib import Path
import re
import subprocess
import tempfile

from scripts.release_candidate import (
    REPO, gh_json, manifest_from_candidate, output, trusted_run, validate_candidate,
)


def published(tag):
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise ValueError('Expected a stable vX.Y.Z tag')
    release = gh_json('api', f'repos/{REPO}/releases/latest')
    if release['tag_name'] != tag or release['draft'] or release['prerelease']:
        raise ValueError('Only the latest published stable release may be synchronized')
    match = re.findall(r'<!--\s*dyfire-manifest\s+(\{.*?\})\s*-->', release['body'], re.S)
    if len(match) != 1:
        raise ValueError('Expected exactly one release manifest')
    manifest = json.loads(match[0])
    commit = output(['git', 'rev-parse', f'refs/tags/{tag}^{{commit}}']).strip()
    tag_object = gh_json('api', f'repos/{REPO}/git/ref/tags/{tag}')['object']
    if tag_object['sha'] != output(['git', 'rev-parse', 'refs/tags/' + tag]).strip():
        raise ValueError('Local tag differs from GitHub')
    run_id = int(manifest['build_run_id'])
    run = gh_json('api', f'repos/{REPO}/actions/runs/{run_id}')
    if not trusted_run(run, commit) or run['conclusion'] != 'success':
        raise ValueError('No matching successful main build')
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(['gh', 'run', 'download', str(run_id), '-R', REPO,
                        '-n', 'release-candidate', '-D', folder], check=True, timeout=90)
        candidate = json.loads((Path(folder) / 'candidate.json').read_text(encoding='utf-8'))
    validate_candidate(candidate, commit=commit, version=tag[1:], run_id=run_id)
    if manifest_from_candidate(candidate) != manifest:
        raise ValueError('Published images differ from the verified build')
    return manifest, release
