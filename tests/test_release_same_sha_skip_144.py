"""Same-SHA skip-forward must check the live image identity (#144).

The docker stand-ins replay `compose ps` and `config --format json` output
captured from Compose v5.8.1; a promoted SHA is only skipped when every
long-running replica is on the rendered image.
"""
import json
from pathlib import Path

from test_release_deploy import _compose_up_lines, _oneshot_base, base, run


def test_promoted_sha_reentry_redeploys_when_running_image_differs(tmp_path):
    """last_good matching this SHA is not enough when the container drifted (#144)."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    docker = Path(env["DOCKER_BIN"])
    body = docker.read_text()
    marker = str(log) + ".redeployed"
    stale = (
        'if [ "$1" = inspect ]; then\n'
        '  if [ ! -f "' + marker + '" ]; then printf "sha256:stale\\n"; exit 0; fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then\n'
        '  touch "' + marker + '"\n'
        'fi\n'
    )
    docker.write_text(body.replace("#!/bin/bash\n", "#!/bin/bash\n" + stale, 1))
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "skip forward deploy" not in out
    assert "running image mismatch" in out
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert ups, log.read_text()


def test_promoted_sha_reentry_redeploys_when_nothing_is_running(tmp_path):
    """A good record with no running container must be deployed again (#144)."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    docker = Path(env["DOCKER_BIN"])
    body = docker.read_text()
    marker = str(log) + ".redeployed"
    empty = (
        'if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then\n'
        '  if [ ! -f "' + marker + '" ]; then exit 0; fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then\n'
        '  touch "' + marker + '"\n'
        'fi\n'
    )
    docker.write_text(body.replace("#!/bin/bash\n", "#!/bin/bash\n" + empty, 1))
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "skip forward deploy" not in out
    assert "running=0 != desired=1" in out
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert ups, log.read_text()


def test_same_sha_exited_container_redeploys(tmp_path):
    """An exited container with the right tag string is not a running release."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    docker = Path(env["DOCKER_BIN"])
    body = docker.read_text()
    marker = str(log) + ".marker"
    extra = 'if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then\n  printf "frontend\tfrontend:%s\nbackend\tbackend:%s\n" "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"\n  exit 0\nfi\nif [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then\n  if [ ! -f "MARKER" ]; then exit 0; fi\nfi\nif [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then\n  touch "MARKER"\nfi\n'.replace("MARKER", marker)
    docker.write_text(body.replace("#!/bin/bash\n", "#!/bin/bash\n" + extra, 1))
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "running=0 != desired=1" in out
    assert any(" up -d" in line for line in log.read_text().splitlines())


def test_same_sha_mixed_replicas_redeploy(tmp_path):
    """One stale replica is enough to refuse skip-forward."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    docker = Path(env["DOCKER_BIN"])
    body = docker.read_text()
    marker = str(log) + ".marker"
    extra = 'if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then\n  if [ ! -f "MARKER" ]; then\n    last="${@: -1}"\n    if [ "$last" = frontend ]; then printf "cid-frontend\ncid-stale\n"; exit 0; fi\n    printf "cid-backend\n"; exit 0\n  fi\nfi\nif [ "$1" = inspect ] && [ "$2" = cid-stale ]; then printf "sha256:stale\n"; exit 0; fi\nif [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "MARKER"; fi\n'.replace("MARKER", marker)
    docker.write_text(body.replace("#!/bin/bash\n", "#!/bin/bash\n" + extra, 1))
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "running=2 != desired=1" in out
    assert any(" up -d" in line for line in log.read_text().splitlines())


def test_same_sha_same_reference_different_image_id_redeploys(tmp_path):
    """A matching tag string is not the image id the container is running."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    docker = Path(env["DOCKER_BIN"])
    body = docker.read_text()
    marker = str(log) + ".marker"
    extra = 'if [ "$1" = inspect ]; then\n  if [ ! -f "MARKER" ]; then printf "sha256:other\n"; exit 0; fi\nfi\nif [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "MARKER"; fi\n'.replace("MARKER", marker)
    docker.write_text(body.replace("#!/bin/bash\n", "#!/bin/bash\n" + extra, 1))
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "running image mismatch" in out
    assert "sha256:other" in out
    assert any(" up -d" in line for line in log.read_text().splitlines())
def _replica_model():
    return json.dumps({"services": {
        "frontend": {"image": "frontend:__TAG__", "deploy": {"replicas": 2}},
        "backend": {"image": "backend:__TAG__", "deploy": {"replicas": 2}},
    }}, separators=(",", ":"))


def _prepend_replica_docker(docker, log, *, marker, full):
    model = log.parent / "replica-model.json"
    model.write_text(_replica_model())
    if full:
        running = '  printf \'cid-%s\\ncid-%s\\n\' "$last" "$last"\n'
    else:
        running = (
            '  if [ -f "' + marker + '" ]; then printf \'cid-%s\\ncid-%s\\n\' "$last" "$last"; '
            'else printf \'cid-%s\\n\' "$last"; fi\n'
        )
    extra = (
        'if [ "$1" = compose ] && [[ " $* " == *" config --format json"* ]]; then\n'
        '  sed "s/__TAG__/$D3_RELEASE_TAG/g" "' + str(model) + '"\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then\n'
        '  last="${@: -1}"\n'
        '  case "$last" in frontend|backend)\n'
        + running +
        '    exit 0 ;;\n'
        '  esac\n'
        'fi\n'
    )
    if not full:
        extra += 'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "' + marker + '"; fi\n'
    docker.write_text(docker.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + extra, 1))


def test_same_sha_partial_replicas_redeploy(tmp_path):
    """Two desired replicas with one running container must be deployed again."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    marker = str(log) + ".up"
    _prepend_replica_docker(Path(env["DOCKER_BIN"]), log, marker=marker, full=False)
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "running=1 != desired=2" in out
    assert any(" up -d" in line for line in log.read_text().splitlines())


def test_same_sha_full_replica_count_skips_forward(tmp_path):
    """Two desired replicas with two matching running containers may skip."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    _prepend_replica_docker(Path(env["DOCKER_BIN"]), log, marker="", full=True)
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "skip forward deploy" in out
    assert not any(" up -d" in line for line in log.read_text().splitlines())


def _prepend(docker: Path, extra: str) -> None:
    docker.write_text(docker.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + extra, 1))


def test_same_sha_recovery_excludes_oneshot_services(tmp_path):
    """A same-SHA recovery redeploy must not replay the release migration."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    assert run(env).returncode == 0
    marker = str(log) + ".up"
    _prepend(
        Path(env["DOCKER_BIN"]),
        'if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then\n'
        '  if [ ! -f "' + marker + '" ]; then\n'
        '    printf "app\\tfrontend:999999999999\\n"; exit 0\n'
        '  fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "' + marker + '"; fi\n',
    )
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "live image reference frontend:999999999999" in out
    assert "same-SHA recovery redeploy excludes oneshot services: migrate" in out
    ups = _compose_up_lines(log.read_text())
    assert ups, log.read_text()
    assert "--no-deps" in ups[-1] and "migrate" not in ups[-1].split(), ups[-1]


def test_same_sha_running_check_timeout_refuses_redeploy(tmp_path):
    """A docker timeout in the same-SHA check must not fall into a bare compose up."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    assert run(env).returncode == 0
    _prepend(
        Path(env["DOCKER_BIN"]),
        'if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then\n'
        '  sleep 8\n'
        'fi\n',
    )
    env["RECONCILE_CMD_TIMEOUT"] = "1"
    log.write_text("")
    result = run(env, timeout=60)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "same-SHA running-image check timed out" in out
    assert not _compose_up_lines(log.read_text()), log.read_text()


def test_same_sha_redeploys_when_compose_renders_a_stale_declared_image(tmp_path):
    """A declared image rendered on an older tag is stale, not a sidecar."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    assert run(env).returncode == 0
    _prepend(
        Path(env["DOCKER_BIN"]),
        'if [ "$1" = compose ] && [[ " $* " == *" config --format json"* ]]; then\n'
        '  printf \'{"services":{"app":{"image":"frontend:999999999999"},'
        '"migrate":{"image":"frontend:999999999999"}}}\'\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then\n'
        '  printf "app\\tfrontend:999999999999\\n"; exit 0\n'
        'fi\n',
    )
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "renders stale release image frontend:999999999999" in out
    assert _compose_up_lines(log.read_text()), log.read_text()


def test_reconcile_fails_when_one_replica_runs_another_image(tmp_path):
    """One matching replica must not mask a stale sibling replica (#144)."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    marker = str(log) + ".up"
    _prepend(
        Path(env["DOCKER_BIN"]),
        'if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then\n'
        '  if [ -f "' + marker + '" ]; then printf "cid-frontend\\ncid-stale\\n"; exit 0; fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "' + marker + '"; fi\n',
    )
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 5, out
    assert "release image reconcile mismatch" in out
    assert "cid-stale" in out and "sha256:stale" in out


def test_reconcile_fails_when_a_service_reports_two_live_images(tmp_path):
    """Rows for one service on different images must not let a stale row win."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    marker = str(log) + ".up"
    _prepend(
        Path(env["DOCKER_BIN"]),
        'if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then\n'
        '  if [ -f "' + marker + '" ]; then\n'
        '    printf "app\\tfrontend:%s\\napp\\tfrontend:999999999999\\n" "$D3_RELEASE_TAG"; exit 0\n'
        '  fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d "* ]]; then touch "' + marker + '"; fi\n',
    )
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 5, out
    assert "reports replicas on different images" in out
    assert "frontend:999999999999" in out
