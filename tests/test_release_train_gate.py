import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('train', ROOT / 'scripts/release_train_gate.py')
train = importlib.util.module_from_spec(spec)
spec.loader.exec_module(train)
SHA = 'a' * 40


@pytest.mark.parametrize('runs,tag,force,expected', [
    ([{'conclusion': 'success', 'head_sha': SHA}], '', 'false', 'true\nreason=new_green_sha'),
    ([{'conclusion': 'success', 'head_sha': SHA}], SHA[:12], 'false', 'false\nreason=already_deployed'),
    ([], '', 'false', 'false\nreason=no_green_run'),
    ([], '', 'true', 'true\nreason=forced_dispatch'),
])
def test_selection(tmp_path, monkeypatch, capsys, runs, tag, force, expected):
    output = tmp_path / 'output'
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': force, 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(output)}
    monkeypatch.setattr(train.os, 'environ', env)
    def response(request, **kwargs):
        payload = {'status': 'identical'} if '/compare/' in request.full_url else {'workflow_runs': runs}
        return io.BytesIO(json.dumps(payload).encode())
    with patch.object(train.urllib.request, 'urlopen', side_effect=response), patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = tag
        assert train.main() == 0
    lines = output.read_text().splitlines()
    assert lines[0] == 'should_deploy=' + expected.split('\n')[0]
    assert lines[2] == expected.split('\n')[1]
    assert lines[1] == 'target_sha=' + (SHA if lines[0].endswith('true') else '')
    assert ssh.called == (bool(runs) and force == 'false')
    assert 'release_train_unverified_head' not in capsys.readouterr().out


@pytest.mark.parametrize('tag,status,expected,ahead_warning', [
    ('', None, 'unverified_head', False),
    (SHA[:12], None, 'already_deployed', False),
    (SHA, None, 'already_deployed', False),
    ('b' * 12, 'behind', 'already_deployed', True),
    ('b' * 12, 'identical', 'already_deployed', False),
    ('b' * 12, 'ahead', 'unverified_head', False),
])
def test_empty_verify_workflow(tmp_path, monkeypatch, capsys, tag, status, expected, ahead_warning):
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': '', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    monkeypatch.setattr(train.os, 'environ', env)
    def response(request, **kwargs):
        assert f'/compare/{tag}...{SHA}' in request.full_url
        return io.BytesIO(json.dumps({'status': status}).encode())
    with patch.object(train.urllib.request, 'urlopen', side_effect=response) as api, patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = tag
        assert train.main() == 0
        assert ssh.call_count == 1
        assert api.call_count == (1 if status else 0)
    deploy = expected == 'unverified_head'
    assert (tmp_path / 'out').read_text() == f"should_deploy={'true' if deploy else 'false'}\ntarget_sha={SHA if deploy else ''}\nreason={expected}\n"
    captured = capsys.readouterr().out
    assert ('release_train_deployed_ahead_of_green' in captured) == ahead_warning
    assert ('release_train_unverified_head' in captured) == deploy


def test_failures_and_old_green(tmp_path, monkeypatch, capsys):
    env = {'GITHUB_SHA': 'b' * 40, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    monkeypatch.setattr(train.os, 'environ', env)
    with patch.object(train.urllib.request, 'urlopen', side_effect=OSError('offline')):
        assert train.main() == 1
        assert 'release_train_api_failed' in capsys.readouterr().err
    def response(request, **kwargs):
        payload = {'status': 'ahead'} if '/compare/' in request.full_url else {'workflow_runs': [{'conclusion': 'success', 'head_sha': SHA}]}
        return io.BytesIO(json.dumps(payload).encode())
    with patch.object(train.urllib.request, 'urlopen', side_effect=response), patch.object(train.subprocess, 'run', side_effect=OSError('offline')):
        assert train.main() == 1
        captured = capsys.readouterr()
        assert 'release_train_head_not_green' in captured.out
        assert 'release_train_host_check_failed' in captured.err
    with patch.object(train.urllib.request, 'urlopen', side_effect=response), patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = ''
        assert train.main() == 0
        assert 'target_sha=' + SHA in (tmp_path / 'out').read_text()
        assert ssh.call_args.kwargs['timeout'] == 30
        assert 'ConnectTimeout=20' in ssh.call_args.args[0]
    with patch.object(train.urllib.request, 'urlopen', side_effect=response), patch.object(train.subprocess, 'run', side_effect=train.subprocess.CalledProcessError(255, 'ssh')):
        assert train.main() == 1
        assert 'release_train_host_check_failed' in capsys.readouterr().err


@pytest.mark.parametrize('tag,status,expected,warning', [
    ('b' * 12, 'behind', 'already_deployed', True),
    ('b' * 12, 'identical', 'already_deployed', False),
    ('b' * 12, 'ahead', 'new_green_sha', False),
    ('b' * 12, 'diverged', None, False),
    ('invalid', 'ahead', None, False),
    ('b' * 12, 'error', None, False),
])
def test_deployed_relationship(tmp_path, monkeypatch, capsys, tag, status, expected, warning):
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    monkeypatch.setattr(train.os, 'environ', env)
    def response(request, **kwargs):
        url = request.full_url
        if '/actions/' in url:
            data = {'workflow_runs': [{'conclusion': 'success', 'head_sha': SHA}]}
        elif f'{SHA}...{SHA}' in url:
            data = {'status': 'identical'}
        else:
            assert f'{tag}...{SHA}' in url
            if status == 'error':
                raise OSError('offline')
            data = {'status': status}
        return io.BytesIO(json.dumps(data).encode())
    with patch.object(train.urllib.request, 'urlopen', side_effect=response), patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = tag
        assert train.main() == (0 if expected else 1)
    captured = capsys.readouterr()
    assert ('release_train_deployed_ahead_of_green' in captured.out) == warning
    assert 'release_train_unverified_head' not in captured.out
    if expected:
        assert (tmp_path / 'out').read_text() == f"should_deploy={'true' if expected == 'new_green_sha' else 'false'}\ntarget_sha={SHA if expected == 'new_green_sha' else ''}\nreason={expected}\n"
    else:
        assert 'release_train_compare_failed' in captured.err
        assert not (tmp_path / 'out').exists()


def test_orphan_green_skipped(tmp_path, monkeypatch):
    orphan = 'c' * 40
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    monkeypatch.setattr(train.os, 'environ', env)
    def response(request, **kwargs):
        if '/actions/' in request.full_url:
            data = {'workflow_runs': [{'conclusion': 'success', 'head_sha': x} for x in (orphan, SHA)]}
        else:
            data = {'status': 'diverged' if orphan in request.full_url else 'identical'}
        return io.BytesIO(json.dumps(data).encode())
    with patch.object(train.urllib.request, 'urlopen', side_effect=response) as api, patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = ''
        assert train.main() == 0
        assert api.call_count == 3
    assert f'target_sha={SHA}' in (tmp_path / 'out').read_text()


@pytest.mark.parametrize('key,value', [('DEPLOY_DIR', '..'), ('DEPLOY_DIR', '/srv/../etc'), ('DEPLOY_DIR', "/srv/'bad"), ('HOST', 'bad host'), ('BRANCH', "main'"), ('VERIFY_WORKFLOW', 'ci\\\\bad'), ('SSH_USER', '-bad')])
def test_invalid_inputs(monkeypatch, key, value):
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main'}
    env[key] = value
    monkeypatch.setattr(train.os, 'environ', env)
    with pytest.raises(ValueError):
        train.main()


def test_invalid_forced_sha(monkeypatch):
    monkeypatch.setattr(train.os, 'environ', {'GITHUB_SHA': 'bad', 'FORCE_DEPLOY': 'true'})
    with pytest.raises(ValueError):
        train.main()


def test_actual_workflow_environment(tmp_path):
    workflow = yaml.safe_load((ROOT / '.github/workflows/release-train-gate.yml').read_text())
    step = workflow['jobs']['gate']['steps'][-1]
    inputs = {'verify_workflow': 'ci.yml', 'branch': 'main', 'host': 'host',
              'ssh_user': 'deploy', 'deploy_dir': '/srv/app', 'force_deploy': 'true'}
    env = os.environ.copy()
    for key, expression in step['env'].items():
        if expression == '${{ github.token }}':
            env[key] = 'test-token'
        else:
            assert expression.startswith('${{ inputs.') and expression.endswith(' }}')
            env[key] = inputs[expression[len('${{ inputs.'):-len(' }}')]]
    env.update(GITHUB_SHA=SHA, GITHUB_OUTPUT=str(tmp_path / 'output'))
    result = subprocess.run(step['run'], shell=True, cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'output').read_text() == f'should_deploy=true\ntarget_sha={SHA}\nreason=forced_dispatch\n'


def test_workflow_contract():
    workflow = yaml.safe_load((ROOT / '.github/workflows/release-train-gate.yml').read_text())
    call = workflow.get('on', workflow.get(True))['workflow_call']
    assert call['inputs']['verify_workflow'] == {'type': 'string', 'required': False, 'default': ''}
    assert call['inputs']['environment'] == {'type': 'string', 'required': False, 'default': ''}
    assert workflow['jobs']['gate']['environment'] == '${{ inputs.environment }}'
    assert set(call['outputs']) == {'should_deploy', 'target_sha', 'reason'}
    step = workflow['jobs']['gate']['steps'][-1]
    assert step['run'] == 'python3 scripts/release_train_gate.py'
    for name, source in [('VERIFY_WORKFLOW', 'verify_workflow'), ('BRANCH', 'branch'), ('HOST', 'host'), ('SSH_USER', 'ssh_user'), ('DEPLOY_DIR', 'deploy_dir'), ('FORCE_DEPLOY', 'force_deploy')]:
        assert step['env'][name] == '${{ inputs.' + source + ' }}'
    assert step['env']['GITHUB_TOKEN'] == '${{ github.token }}'
