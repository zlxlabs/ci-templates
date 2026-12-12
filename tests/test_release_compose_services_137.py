"""Compose `config --services` stderr handling for #137.

Captured docker stand-ins keep stderr on the log: a rc=0 warning must never
become a service name that the oneshot rollback hands to `compose up`.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from test_release_deploy import (
    SCRIPT,
    _assert_compose_up_services,
    _compose_up_lines,
    _oneshot_base,
    base,
    mock_curl,
    run,
)


def _warn_on_config_services(docker, warning):
    body = docker.read_text()
    addition = (
        'if [ "$1" = compose ] && [[ " $* " == *" config --services "* ]]; then\n'
        '  echo ' + repr(warning) + ' >&2\n'
        'fi\n'
    )
    docker.write_text(body.replace('#!/bin/bash\n', '#!/bin/bash\n' + addition, 1))


def test_compose_services_stderr_warning_is_not_a_service_name(tmp_path):
    """A rc=0 deprecation warning must not become a service name (#137)."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    warning = 'time="2026-01-01T00:00:00Z" level=warning msg="the attribute version is obsolete"'
    _warn_on_config_services(Path(env["DOCKER_BIN"]), warning)
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "release image reconcile mismatch" not in out
    assert "could not list compose services" not in out
    ups = _compose_up_lines(log.read_text())
    assert len(ups) == 1
    assert "obsolete" not in ups[0]


def test_oneshot_rollback_ignores_compose_services_stderr_warning(tmp_path):
    """Rollback compose up must not receive the warning line (#137)."""
    env, log = _oneshot_base(tmp_path, oneshot_services="migrate")
    assert run(env).returncode == 0
    warning = 'time="2026-01-01T00:00:00Z" level=warning msg="the attribute version is obsolete"'
    env["D3_RELEASE_TAG"] = "def567890123"
    log.write_text("")
    (log.parent / "compose-up.count").unlink(missing_ok=True)
    _warn_on_config_services(Path(env["DOCKER_BIN"]), warning)
    mock_curl(Path(env["CURL_BIN"]), "500")
    result = run(env)
    out = result.stdout + result.stderr
    ups = _compose_up_lines(log.read_text())
    assert result.returncode != 0, out
    assert len(ups) >= 2, ups
    _assert_compose_up_services(ups[-1], include=("app",), exclude=("migrate",))
    assert "obsolete" not in ups[-1]
    assert "no such service" not in out
def test_real_compose_warning_is_not_a_service_name(tmp_path):
    """A real Compose rc=0 warning must not become a service name (#137)."""
    import os
    import shutil

    docker = shutil.which("docker")
    available = bool(docker) and subprocess.run(
        [docker, "compose", "version"], capture_output=True
    ).returncode == 0
    if not available:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail("GitHub Actions must provide a working Docker Compose")
        pytest.skip("requires a working local Docker Compose")

    deploy = tmp_path / "deploy"
    deploy.mkdir()
    compose = "\n".join([
        "services:",
        "  app:",
        "    image: alpine:3.20",
        "    environment:",
        "      DEMO: ${UNSET_WARN_VAR}",
        "  migrate:",
        "    image: alpine:3.20",
        "",
    ])
    (deploy / "compose.yml").write_text(compose)
    text = SCRIPT.read_text()
    start = text.index("compose_list_services() {")
    depth = 0
    end = start
    for index, char in enumerate(text[start:], start):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    function = text[start:end]
    runner = tmp_path / "list-services.sh"
    runner.write_text(
        "\n".join([
            "#!/bin/bash",
            "set -u -o pipefail",
            'source "$RELEASE_FILES_LIB"',
            "release_files_init",
            "log() { printf '[release] %s\\n' \"$*\"; }",
            'reconcile_docker() { "$DOCKER_BIN" "$@"; }',
            'eval "$FUNCTION"',
            'services="$(compose_list_services abc123456789)"',
            "printf '%s\\n' \"$services\"",
            "",
        ])
    )
    runner.chmod(0o755)
    result = subprocess.run(
        ["bash", str(runner)],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "RELEASE_FILES_LIB": str(SCRIPT.with_name("release_files.sh")),
            "FUNCTION": function,
            "DEPLOY_DIR": str(deploy),
            "DOCKER_BIN": docker,
            "ENV_FILE": str(tmp_path / "missing.env"),
            "RECONCILE_CMD_TIMEOUT": "30",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    services = [line for line in result.stdout.splitlines() if line and not line.startswith("[release]")]
    assert sorted(services) == ["app", "migrate"], result.stdout
    assert "UNSET_WARN_VAR" in result.stderr
    assert "warning" in result.stderr.lower()
    assert "UNSET_WARN_VAR" not in "\n".join(services)
