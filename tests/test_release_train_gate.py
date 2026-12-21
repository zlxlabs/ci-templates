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
def test_selection(tmp_path, monkeypatch, runs, tag, force, expected):
    output = tmp_path / 'output'
    env = {'GITHUB_SHA': SHA, 'FORCE_DEPLOY': force, 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(output)}
    monkeypatch.setattr(train.os, 'environ', env)
    response = io.BytesIO(json.dumps({'workflow_runs': runs}).encode())
    with patch.object(train.urllib.request, 'urlopen', return_value=response), patch.object(train.subprocess, 'run') as ssh:
        ssh.return_value.stdout = tag
        assert train.main() == 0
    lines = output.read_text().splitlines()
    assert lines[0] == 'should_deploy=' + expected.split('\n')[0]
    assert lines[2] == expected.split('\n')[1]
    assert lines[1] == 'target_sha=' + (SHA if lines[0].endswith('true') else '')
    assert ssh.called == (bool(runs) and force == 'false')


def test_failures_and_old_green(tmp_path, monkeypatch, capsys):
    env = {'GITHUB_SHA': 'b' * 40, 'FORCE_DEPLOY': 'false', 'HOST': 'host', 'SSH_USER': 'deploy',
           'DEPLOY_DIR': '/srv/app', 'VERIFY_WORKFLOW': 'ci.yml', 'BRANCH': 'main',
           'GITHUB_REPOSITORY': 'org/repo', 'GITHUB_TOKEN': 'token', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    monkeypatch.setattr(train.os, 'environ', env)
    with patch.object(train.urllib.request, 'urlopen', side_effect=OSError('offline')):
        assert train.main() == 1
        assert 'release_train_api_failed' in capsys.readouterr().err
    def response(*args, **kwargs):
        return io.BytesIO(json.dumps({'workflow_runs': [{'conclusion': 'success', 'head_sha': SHA}]}).encode())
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
    assert set(call['outputs']) == {'should_deploy', 'target_sha', 'reason'}
    step = workflow['jobs']['gate']['steps'][-1]
    assert step['run'] == 'python3 scripts/release_train_gate.py'
    for name, source in [('VERIFY_WORKFLOW', 'verify_workflow'), ('BRANCH', 'branch'), ('HOST', 'host'), ('SSH_USER', 'ssh_user'), ('DEPLOY_DIR', 'deploy_dir'), ('FORCE_DEPLOY', 'force_deploy')]:
        assert step['env'][name] == '${{ inputs.' + source + ' }}'
    assert step['env']['GITHUB_TOKEN'] == '${{ github.token }}'
