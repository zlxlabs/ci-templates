"""Exercise the real single-image deploy script across the Docker/state boundary."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
ACR = "registry.example.com/ns/demo"
DIGEST = "sha256:" + "d" * 64
SEED_LOG = "[deploy] seeded baseline from running container"
ONEOFF_LABEL = '{{index .Config.Labels "com.docker.compose.oneoff"}}'
DOCKER = '''#!/usr/bin/env python3
import fcntl, json, os, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ['MOCK_ROOT'])
state = Path(os.environ['DEPLOY_DIR']) / '.deploy-state'
current = root / 'running'
case = os.environ['MOCK_CASE']
acr = os.environ['ACR_IMAGE']
digest = os.environ['MOCK_DIGEST']
old_ref = acr + '@' + digest
new_ref = acr + ':' + os.environ['GIT_SHA']
with (root / 'docker.jsonl').open('a') as log:
    print(json.dumps(args), file=log)
if args[0] == 'compose':
    assert Path.cwd() == Path(os.environ['DEPLOY_DIR'])
    assert os.environ['COMPOSE_PROJECT_NAME'] == 'deployed-project'
    assert os.environ['COMPOSE_FILE'] == 'project.override.yml'
match args:
    case ['compose', 'config', '--format', 'json']:
        print(json.dumps({'services': {'app': {'image': 'demo:latest'}, 'cache': {'image': 'redis'}}}))
    case ['compose', 'ps', '-q', '--status', 'running', '--', 'app']:
        with open(os.environ['HOST_LOCK']) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                sys.exit('baseline query did not hold HOST_LOCK')
        print({'none': '', 'multi': 'cid-old\\ncid-other', 'oneoff-only': 'cid-oneoff',
               'mixed': 'cid-oneoff\\ncid-old', 'label-failed': 'cid-old\\ncid-oneoff'}.get(case, 'cid-old'))
    case ['inspect', '--format', '{{index .Config.Labels "com.docker.compose.oneoff"}}', cid]:
        if case == 'label-failed' and cid == 'cid-oneoff':
            sys.exit('container disappeared before inspect')
        print({'oneoff-only': 'True', 'mixed': 'true'}[case] if cid == 'cid-oneoff' else 'False')
    case ['inspect', '--format', '{{.Image}}', 'cid-old']:
        print(current.read_text())
    case ['inspect', '--format', '{{.Image}}', 'cid-oneoff']:
        print('sha256:old' if case == 'oneoff-only' else 'sha256:oneoff')
    case ['image', 'inspect', '--format', '{{range .RepoDigests}}{{println .}}{{end}}', 'sha256:old']:
        print({'local': '', 'other-repo': acr + '-unrelated@' + digest,
               'multi-digest': old_ref + '\\n' + acr + '@sha256:' + 'e' * 64}.get(case, old_ref))
    case ['pull', ref] if ref == old_ref:
        if case == 'pull-failed':
            sys.exit('untrusted registry output must not appear in deploy logs')
        (root / 'pulled-old').write_text('sha256:mismatch' if case == 'id-mismatch' else 'sha256:old')
    case ['pull', ref] if ref == new_ref:
        (root / 'at-forward-pull.json').write_text(json.dumps({p.name: p.read_text() for p in state.glob('last_good_*')}))
    case ['image', 'inspect', '--format', '{{.Id}}', ref] if ref == old_ref:
        print((root / 'pulled-old').read_text())
    case ['image', 'inspect', '--format', template, 'sha256:old'] if 'org.opencontainers.image.revision' in template:
        print(os.environ['MOCK_REV'])
    case ['tag', ref, 'demo:latest'] if ref in (old_ref, new_ref):
        (root / 'latest').write_text('sha256:new' if ref == new_ref else (root / 'pulled-old').read_text())
    case ['compose', 'up', '-d']:
        current.write_text((root / 'latest').read_text())
    case ['compose', 'ps'] | ['compose', 'logs', '--tail', '100', '--no-color']:
        pass
    case _:
        sys.exit(f'unexpected Docker command: {args}')
'''


def executable(path, script):
    path.write_text(script)
    path.chmod(0o755)


@pytest.fixture
def host(tmp_path):
    executable(tmp_path / 'docker', DOCKER)
    executable(tmp_path / 'curl', '''#!/bin/bash
if [[ $(<"$MOCK_ROOT/running") == sha256:old ]]; then echo 200; else echo 500; fi
''')
    (tmp_path / 'running').write_text('sha256:old')
    state = tmp_path / 'deploy' / '.deploy-state'
    state.mkdir(parents=True)
    env = os.environ | {
        'DOCKER_BIN': str(tmp_path / 'docker'), 'CURL_BIN': str(tmp_path / 'curl'),
        'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'MOCK_ROOT': str(tmp_path),
        'MOCK_CASE': '', 'MOCK_DIGEST': DIGEST, 'MOCK_REV': 'old123',
        'IMAGE_NAME': 'demo', 'ACR_IMAGE': ACR, 'LOCAL_IMAGE': '', 'GIT_SHA': 'next123',
        'DEPLOY_DIR': str(state.parent), 'STATE_DIR': str(state), 'HOST_LOCK': str(tmp_path / 'host.lock'),
        'COMPOSE_PROJECT_NAME': 'deployed-project', 'COMPOSE_FILE': 'project.override.yml',
        'BUSY_LOCK_FILE': '', 'INTENT_FILE_ENABLED': '', 'ONESHOT_SERVICES': '', 'PULL_RETRIES': '1',
        'HEALTHCHECK_URL': 'http://test/health', 'HEALTHCHECK_WARMUP': '0', 'HEALTHCHECK_RETRIES': '1',
        'HEALTHCHECK_INTERVAL': '0', 'HEALTHCHECK_EXPECT_STATUS': '200',
    }
    return env, state


def deploy(env, script=SCRIPTS / 'pull_and_deploy.sh'):
    return subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True, timeout=15)


def assert_rolled_back(root, state, result, seed_tag):
    assert result.returncode == 1, result.stdout + result.stderr
    assert f'{SEED_LOG} tag={seed_tag} digest={DIGEST}' in result.stdout
    baseline = {'last_good_tag': seed_tag + '\n', 'last_good_digest': DIGEST + '\n'}
    assert json.loads((root / 'at-forward-pull.json').read_text()) == baseline
    assert {p.name: p.read_text() for p in state.glob('last_good_*')} == baseline
    assert (root / 'running').read_text() == 'sha256:old'
    receipt = json.loads((state / 'last_deploy_result.json').read_text())
    assert (receipt['outcome'], receipt['image_id'], receipt['image_digest']) == ('rolled_back', 'sha256:old', DIGEST)


@pytest.mark.parametrize(('new', 'revision', 'seed_tag'), [
    ('next123', 'old123', 'pre-d3-old123'),
    ('next123', 'old\nunsafe=revision', 'pre-d3-unknown'),
    ('pre-d3-old123', 'old123', 'pre-d3-unknown'),
])
def test_first_d3_probe_failure_restores_running_image(tmp_path, host, new, revision, seed_tag):
    env, state = host
    result = deploy(env | {'GIT_SHA': new, 'MOCK_REV': revision})
    assert_rolled_back(tmp_path, state, result, seed_tag)
    calls = [json.loads(line) for line in (tmp_path / 'docker.jsonl').read_text().splitlines()]
    assert [argv for argv in calls if argv[0] in ('pull', 'tag') or argv[:2] == ['compose', 'up']] == [
        ['pull', f'{ACR}@{DIGEST}'], ['pull', f'{ACR}:{new}'],
        ['tag', f'{ACR}:{new}', 'demo:latest'], ['compose', 'up', '-d'],
        ['pull', f'{ACR}@{DIGEST}'], ['tag', f'{ACR}@{DIGEST}', 'demo:latest'], ['compose', 'up', '-d'],
    ]
    assert not list(state.glob('*.tmp.*'))


@pytest.mark.parametrize(('case', 'reason'), [
    ('none', 'exactly one running container'), ('multi', 'exactly one running container'),
    ('local', 'exactly one valid RepoDigest'), ('other-repo', 'exactly one valid RepoDigest'),
    ('multi-digest', 'exactly one valid RepoDigest'), ('pull-failed', 'ACR digest pull failed'),
    ('id-mismatch', 'image ID differs'), ('tag-only', 'last-good state already exists'),
    ('digest-only', 'last-good state already exists'), ('rename-failed', 'could not publish the baseline file pair'),
])
def test_unproven_or_unpublishable_baseline_is_not_seeded(tmp_path, host, case, reason):
    env, state = host
    existing = {'tag-only': {'last_good_tag': ''}, 'digest-only': {'last_good_digest': 'keep\n'}}.get(case, {})
    for name, value in existing.items():
        (state / name).write_text(value)
    if case == 'rename-failed':
        executable(tmp_path / 'mv', f'''#!/bin/bash
[[ ${{!#}} == */last_good_tag ]] && exit 9
exec {shutil.which('mv')} "$@"
''')
    result = deploy(env | {'MOCK_CASE': case})
    assert result.returncode == 4, result.stdout + result.stderr
    assert '::warning::running-container baseline not seeded:' in result.stderr and reason in result.stderr
    assert 'untrusted registry output' not in result.stdout + result.stderr
    assert SEED_LOG not in result.stdout and 'no previous good tag to roll back to' in result.stdout
    assert {p.name: p.read_text() for p in state.glob('last_good_*')} == existing
    assert not list(state.glob('*.tmp.*'))
    assert (tmp_path / 'running').read_text() == 'sha256:new'
    if existing:
        assert '"config", "--format"' not in (tmp_path / 'docker.jsonl').read_text()


@pytest.mark.parametrize(('case', 'ids', 'reason'), [
    ('oneoff-only', ['cid-oneoff'], 'seeded-baseline-skipped-oneoff'),
    ('label-failed', ['cid-old', 'cid-oneoff'], 'could not inspect the Compose oneoff label'),
])
def test_oneoff_or_uninspectable_candidates_do_not_seed(tmp_path, host, case, ids, reason):
    env, state = host
    if case == 'oneoff-only':
        (tmp_path / 'running').unlink()  # The official service is stopped.
    result = deploy(env | {'MOCK_CASE': case})
    assert result.returncode == 4, result.stdout + result.stderr
    assert f'::warning::running-container baseline not seeded: {reason}' in result.stderr
    assert 'no previous good tag to roll back to' in result.stdout
    assert json.loads((tmp_path / 'at-forward-pull.json').read_text()) == {}
    assert not list(state.glob('last_good_*'))
    calls = [json.loads(line) for line in (tmp_path / 'docker.jsonl').read_text().splitlines()]
    assert [argv for argv in calls if argv[0] in ('inspect', 'image', 'pull')] == [
        *[['inspect', '--format', ONEOFF_LABEL, cid] for cid in ids],
        ['pull', f'{ACR}:next123'],
    ]


def test_running_service_with_oneoff_seeds_only_the_official_image(tmp_path, host):
    env, state = host
    result = deploy(env | {'MOCK_CASE': 'mixed'})
    assert_rolled_back(tmp_path, state, result, 'pre-d3-old123')
    calls = [json.loads(line) for line in (tmp_path / 'docker.jsonl').read_text().splitlines()]
    assert [argv for argv in calls if argv[0] == 'inspect'] == [
        ['inspect', '--format', ONEOFF_LABEL, 'cid-oneoff'],
        ['inspect', '--format', ONEOFF_LABEL, 'cid-old'],
        ['inspect', '--format', '{{.Image}}', 'cid-old'],
    ]


def test_module_removed_at_host_lock_warns_without_seeding(tmp_path, host):
    env, state = host
    script = tmp_path / 'pull_and_deploy.sh'
    module = tmp_path / 'seed_baseline.sh'
    shutil.copyfile(SCRIPTS / script.name, script)
    shutil.copyfile(SCRIPTS / module.name, module)
    executable(tmp_path / 'flock', f'''#!/bin/bash
set -e
if [[ $* == 9 ]]; then rm -- "{module}"; fi
exec "{shutil.which('flock')}" "$@"
''')
    result = deploy(env, script)
    assert not module.exists()
    assert result.returncode == 4, result.stdout + result.stderr
    assert '::warning::running-container baseline not seeded: seed_baseline.sh module unavailable' in result.stderr
    assert 'no previous good tag to roll back to' in result.stdout
    assert json.loads((tmp_path / 'at-forward-pull.json').read_text()) == {}
    assert not list(state.glob('last_good_*'))


@pytest.mark.parametrize('deferred', [False, True])
def test_workflow_delivers_seed_to_remote_deploy_and_deferred_replay(tmp_path, host, deferred):
    env, state = host
    shutil.copytree(SCRIPTS, tmp_path / 'ci-templates' / 'scripts')
    transport = '''#!/usr/bin/env python3
import os, shutil, sys
from pathlib import Path
root = os.environ['RUNNER_TEMP']
def remap(value):
    return value.replace('/tmp/d3-deploy.', root + '/d3-deploy.').replace(
        '/tmp/pull_and_deploy.', root + '/pull_and_deploy.').replace('/var/lock/fleet-deploy.lock', os.environ['HOST_LOCK'])
if Path(sys.argv[0]).name == 'ssh':
    os.execvp('bash', ['bash', '-c', remap(sys.argv[-1])])
dest = os.path.join(os.environ['HOME'], remap(sys.argv[-1].split(':', 1)[1]))
for source in sys.argv[1:-1]:
    if Path(source).is_file():
        shutil.copyfile(source, Path(dest) / Path(source).name if dest.endswith('/') else dest)
'''
    for name in ('ssh', 'scp'):
        executable(tmp_path / name, transport)
    executable(tmp_path / 'systemctl', '#!/bin/bash\nexit 1\n')
    workflow = yaml.safe_load((SCRIPTS.parent / '.github/workflows/build-deploy.yml').read_text())
    run = next(step['run'] for step in workflow['jobs']['build-deploy']['steps'] if step.get('id') == 'deploy')
    home = tmp_path / 'home'
    home.mkdir()
    busy_lock = tmp_path / 'busy.lock'
    env |= {
        'HOME': str(home), 'RUNNER_TEMP': str(tmp_path), 'GITHUB_OUTPUT': str(tmp_path / 'output'),
        'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary'), 'GITHUB_REPOSITORY': 'org/demo',
        'GITHUB_RUN_ID': '100', 'GITHUB_RUN_NUMBER': '20', 'GITHUB_RUN_ATTEMPT': '1',
        'ACR_REGISTRY': 'registry.example.com', 'ACR_NAMESPACE': 'ns', 'LOCAL_REGISTRY': '',
        'SSH_USER': 'deploy', 'DEPLOY_HOST': 'test.example', 'DEFERRED_DEPLOY': str(deferred).lower(),
        'BUSY_LOCK_FILE': str(busy_lock) if deferred else '', 'BUSY_LOCK_TIMEOUT': '1',
    }
    with busy_lock.open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        result = subprocess.run(['bash', '-c', run], env=env, capture_output=True, text=True, timeout=15)
    assert not list(tmp_path.glob('d3-deploy.*'))
    if deferred:
        assert result.returncode == 3, result.stdout + result.stderr
        assert (tmp_path / 'running').read_text() == 'sha256:old'
        converge = home / '.d3-converge'
        intent_path, = (converge / 'intents').glob('*.json')
        intent = json.loads(intent_path.read_text())
        assert intent['status'] == 'pending'
        saved = converge / 'scripts' / intent['script_ref']
        companion = saved.with_name(saved.name.replace('pull_and_deploy.', 'deferred_intent.', 1))
        assert saved.read_bytes() == (SCRIPTS / 'pull_and_deploy.sh').read_bytes()
        assert companion.read_bytes() == (SCRIPTS / 'deferred_intent.sh').read_bytes() + (SCRIPTS / 'seed_baseline.sh').read_bytes()
        assert not saved.with_name('seed_baseline.sh').exists()
        intent_path.write_text(json.dumps(intent | {'status': 'running'}, separators=(',', ':')))
        result = deploy(env | {
            'INTENT_FILE_ENABLED': 'true', 'D3_DEFERRED_REPLAY': 'true',
            'D3_DEPLOY_SCRIPT': str(saved), 'D3_DEFERRED_INTENT_SCRIPT': str(companion),
            'D3_RUN_NUMBER': str(intent['run_number']), 'D3_RUN_ATTEMPT': str(intent['run_attempt']),
        }, saved)
    assert_rolled_back(tmp_path, state, result, 'pre-d3-old123')
