"""Same-SHA recovery on the single-image lane (#144).

A promoted SHA whose live containers drifted is deployed again; that recovery
must not replay the one-shot migrations that already ran, and a docker timeout
inside the running-image check must never fall through to a bare `compose up`.
"""
import json
from pathlib import Path

from test_pull_and_deploy import (
    _base_env,
    _mock_curl,
    _reconcile_ok_bash,
    _run,
    _write_exec,
)


def _same_sha_env(tmp_path, *, compose_sleep: float = 0.0, running_sleep: float = 0.0):
    """Environment whose last_good_tag is already this SHA and whose app is down."""
    mock_dir = tmp_path / "bin"
    mock_dir.mkdir()
    env = _base_env(tmp_path, mock_dir=mock_dir, status="200")
    state = Path(env["STATE_DIR"])
    state.mkdir(parents=True)
    (state / "last_good_tag").write_text(env["GIT_SHA"] + "\n")
    marker = tmp_path / "compose-up.marker"
    compose_wait = f"  sleep {compose_sleep}\n" if compose_sleep else ""
    running_wait = f"  sleep {running_sleep}\n" if running_sleep else ""
    _write_exec(
        Path(env["DOCKER_BIN"]),
        f"""#!/bin/bash
echo "$@" >> "{env["DOCKER_LOG"]}"
if [ "$1" = compose ] && [[ " $* " == *" config --services "* ]]; then
  printf 'app\\nmigrate\\n'; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then
{running_wait}  if [ -f "{marker}" ]; then printf 'cid-app\\n'; fi
  exit 0
fi
{_reconcile_ok_bash()}
if [ "$1" = compose ] && [[ " $* " == *" up -d"* ]]; then
{compose_wait}  touch "{marker}"
  exit 0
fi
if [ "$1" = pull ] || [ "$1" = tag ]; then exit 0; fi
echo "unexpected-docker: $*" >&2
exit 97
""",
    )
    _write_exec(Path(env["CURL_BIN"]), _mock_curl("200"))
    env["ONESHOT_SERVICES"] = "migrate"
    return env, Path(env["DOCKER_LOG"])


def test_same_sha_recovery_excludes_oneshot_services(tmp_path):
    """The recovery redeploy of a promoted SHA must not rerun the migration."""
    env, log = _same_sha_env(tmp_path)

    result = _run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "same-SHA recovery redeploy excludes oneshot services: migrate" in out
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert ups, log.read_text()
    assert "--no-deps" in ups[-1] and "migrate" not in ups[-1].split(), ups[-1]
    assert "app" in ups[-1].split(), ups[-1]
    receipt = json.loads((Path(env["STATE_DIR"]) / "last_deploy_result.json").read_text())
    assert receipt["outcome"] == "deployed"


def test_same_sha_check_timeout_refuses_unbounded_redeploy(tmp_path):
    """A hung docker call in the running check is rc!=0, not a bare compose up."""
    env, log = _same_sha_env(tmp_path, running_sleep=8)
    env["RECONCILE_CMD_TIMEOUT"] = "1"

    result = _run(env, timeout=120)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "same-SHA running-image check timed out" in out
    assert not [line for line in log.read_text().splitlines() if " up -d" in line], log.read_text()
    receipt = json.loads((Path(env["STATE_DIR"]) / "last_deploy_result.json").read_text())
    assert receipt["outcome"] == "deploy_failed"
