from copy import deepcopy
import json

import pytest

from scripts import publish, runtime_review
from scripts.runtime_images import LOCK


def test_default_publish_is_a_local_preview(monkeypatch, capsys):
    monkeypatch.setattr(publish.sys, "argv", ["publish", "patch"])
    monkeypatch.setattr(publish, "git", lambda *args: pytest.fail("git must not run"))
    monkeypatch.setattr(publish, "gh_json", lambda *args: pytest.fail("github must not run"))
    publish.main()
    assert "Dry run only" in capsys.readouterr().out
    assert publish.next_version('1.8.99','minor')=='1.9.0'
    assert publish.next_version('1.8.99','patch')=='1.8.100'
    with pytest.raises(ValueError):
        publish.next_version('1.8.9-beta','patch')


def test_runtime_requires_correct_repository_workflow_and_source():
    lock=json.loads(LOCK.read_text())
    commit=lock["source_sha"]
    run=dict(head_sha=commit,head_branch="main",path=".github/workflows/runtime.yml",
             event="schedule",head_repository={"full_name":publish.REPO},conclusion="success")
    assert runtime_review.verify(run,lock,commit)==lock
    for override in ({"head_sha":"wrong"},{"head_branch":"other"},{"conclusion":"cancelled"},
                     {"head_repository":{"full_name":"another/project"}},{"event":"pull_request"}):
        with pytest.raises(ValueError):
            runtime_review.verify(dict(run,**override),lock,commit)
    with pytest.raises(ValueError):
        runtime_review.verify(run,dict(deepcopy(lock),source_sha="wrong"),commit)


def test_publish_refuses_dirty_checkout(monkeypatch):
    monkeypatch.setattr(publish, 'git', lambda command,*args: 'main' if command=='branch' else ' M app.py')
    monkeypatch.setattr(publish, 'run', lambda *args: pytest.fail('no writes on a dirty checkout'))
    with pytest.raises(RuntimeError, match='clean'):
        publish.prepare('1.2.0','1.2.1')


@pytest.mark.parametrize('changed', [False,True])
def test_publish_requires_exact_commit_before_tag_and_sync(monkeypatch,changed):
    from scripts import cnb_sync
    version=publish.Path('VERSION').read_text().strip()
    target=publish.next_version(version,'patch')
    commit='d'*40
    events=[]
    def git(*args):
        if args[0]=='rev-parse': return ''
        if args[-1]=='refs/heads/main': return 'a'*40 if changed else commit
        return ''
    def candidate(sha,directory,timeout):
        assert sha==commit
        (directory/'candidate.json').write_text('{}')
        return 42
    def verify(value,**kwargs):
        assert kwargs==dict(commit=commit,version=target,run_id=42)
        events.append('verify')
    monkeypatch.setattr(publish.sys,'argv',['publish','patch','--execute'])
    monkeypatch.setattr(publish,'git',git)
    monkeypatch.setattr(publish,'prepare',lambda *args:commit)
    monkeypatch.setattr(publish,'run',lambda *args:events.append(args[-1]))
    monkeypatch.setattr(publish,'wait_for_candidate',candidate)
    monkeypatch.setattr(publish,'validate_candidate',verify)
    monkeypatch.setattr(publish,'wait_for_release',lambda tag,sha:events.append(('release',tag,sha)))
    monkeypatch.setattr(publish,'gh_json',lambda *args:{'tag_name':'v'+target})
    monkeypatch.setattr(cnb_sync,'main',lambda expected_tag:events.append(('sync',expected_tag)))
    if changed:
        with pytest.raises(RuntimeError, match='main changed'):
            publish.main()
        assert events==[commit+':refs/heads/main','verify']
    else:
        publish.main()
        assert events==[commit+':refs/heads/main','verify',commit+':refs/tags/v'+target,
                        ('release','v'+target,commit),('sync','v'+target)]


@pytest.mark.parametrize('valid',[True,False])
def test_manifest_attestation_is_required_before_promotion(tmp_path,monkeypatch,valid):
    from scripts import release_candidate as candidate
    import subprocess

    sha='1'*40
    run=dict(id=33,head_sha=sha,head_branch='main',event='push',conclusion='success',
             path='.github/workflows/build.yml',head_repository={'full_name':candidate.REPO})
    monkeypatch.setattr(candidate,'gh_json',lambda *args:dict(workflow_runs=[run]))
    calls=[]
    def check(args, *, check):
        assert check
        calls.append(args)
        if args[1]=='attestation' and not valid:
            raise subprocess.CalledProcessError(1,args)
    monkeypatch.setattr(candidate.subprocess,'run',check)
    if valid:
        assert candidate.wait_for_candidate(sha,tmp_path,30)==33
    else:
        with pytest.raises(subprocess.CalledProcessError):
            candidate.wait_for_candidate(sha,tmp_path,30)
    assert calls[0][0:3]==['gh','run','download']
    assert calls[1]==['gh','attestation','verify',str(tmp_path / 'candidate.json'),
        '--repo',candidate.REPO,'--signer-workflow',candidate.REPO+'/.github/workflows/build.yml',
        '--source-ref','refs/heads/main','--source-digest',sha]
