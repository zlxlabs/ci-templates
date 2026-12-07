"""In-lock staged-image restore tests for the release lane (ci-templates#132).

deploy_group() must re-verify both local refs (ACR full name and local short
name) of every declared image inside the lock, restore whatever a host GC
reclaimed during the busy-lock wait, and block compose up when the restore
fails. Self-contained on purpose: no private helpers are imported from
test_release_deploy.py; the docker mock below hardcodes the two-image
frontend/backend fixture instead of the parameterized reconcile fixture.
"""

import os
import stat
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "release_deploy.sh"


def write_exec(path: Path, body: str):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _reconcile_mock_bash():
    # Fixed frontend/backend fixture for reconcile_release_images:
    # config --services, the rendered model (config --format json), the
    # ps -a service/image mapping, running container ids and image ids.
    return '''if [ "$1" = compose ] && [[ " $* " == *" config --services "* ]]; then
  printf 'frontend\\nbackend\\n'; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" config --format json"* ]]; then
  printf '{"services":{"frontend":{"image":"frontend:%s"},"backend":{"image":"backend:%s"}}}' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then
  printf 'frontend\\tfrontend:%s\\nbackend\\tbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then
  emit=0
  for arg in "$@"; do
    [ "$emit" = 1 ] && printf 'cid-%s\\n' "$arg"
    [ "$arg" = "running" ] && emit=1
  done
  exit 0
fi
if [ "$1" = inspect ]; then
  cid="$2"; printf 'sha256:%s\\n' "${cid#cid-}"; exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ] && [[ " $* " == *" --format "* ]]; then
  ref="$3"; base="${ref##*/}"; printf 'sha256:%s\\n' "${base%%:*}"; exit 0
fi
'''


def mock_curl(path: Path, status: str):
    write_exec(path, f"#!/bin/bash\nprintf '%s' '{status}'\n")


def manifest(path: Path):
    path.write_text(
        "D3_RELEASE_MANIFEST=1\n"
        "image\tfrontend\tfrontend\n"
        "image\tbackend\tbackend\n"
        "probe\thttp://localhost/frontend\t200\n"
        "probe\thttp://localhost/api/health\t200\n"
    )


def base(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    write_exec(
        bindir / "docker",
        f"""#!/bin/bash
echo "$@" >> "{log}"
{_reconcile_mock_bash()}
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'frontend:%s\\nbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ]; then exit 0; fi
if [ "$1" = pull ]; then exit 0; fi
if [ "$1" = tag ]; then exit 0; fi
exit 0
""",
    )
    mock_curl(bindir / "curl", "200")
    deploy = tmp_path / "deploy"
    deploy.mkdir(exist_ok=True)
    (deploy / "compose.yml").write_text("services: {}\n")
    mf = tmp_path / "release.manifest"
    manifest(mf)
    env = dict(os.environ)
    env.update(
        RELEASE_MANIFEST=str(mf), RELEASE_FILES_LIB=str(SCRIPT.with_name("release_files.sh")),
        D3_RELEASE_TAG="abc123456789",
        ACR_REGISTRY="registry",
        ACR_NAMESPACE="ns",
        DEPLOY_DIR=str(deploy),
        STATE_DIR=str(tmp_path / "state"),
        HOST_LOCK=str(tmp_path / "host.lock"),
        DOCKER_BIN=str(bindir / "docker"),
        CURL_BIN=str(bindir / "curl"),
        DOCKER_LOG=str(log),
        HEALTHCHECK_WARMUP="0",
        HEALTHCHECK_INTERVAL="0",
        HEALTHCHECK_RETRIES="1",
        HEALTHCHECK_TIMEOUT="1",
        PULL_RETRIES="1",
        PULL_RETRY_DELAY="0",
    )
    return env, log


def run(env, timeout=None):
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True,
        timeout=timeout,
    )


def _lock_holder(path: Path, mode: str = "-x", seconds: str = "1"):
    return subprocess.Popen(
        ["bash", "-c", f'exec 8>"$1"; flock {mode} 8; sleep "$2"', "holder", str(path), seconds],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_staged_images_verified_inside_lock_without_extra_pulls(tmp_path):
    # Happy path (issue #132): after out-of-lock staging both refs of every
    # declared image still exist locally, so the in-lock verify must not pull
    # anything — but it MUST have actually inspected both the ACR full name
    # and the local short name of each staged image (ci-templates#132
    # invariant 2). Without the verify, a GC that reclaimed the staged tags
    # during the busy-lock wait would go unnoticed.
    env, log = base(tmp_path)
    busy = tmp_path / "busy.lock"
    holder = _lock_holder(busy, seconds="0.2")
    time.sleep(0.05)
    env.update(BUSY_LOCK_FILE=str(busy), BUSY_LOCK_TIMEOUT="2")
    result = run(env)
    holder.wait(timeout=3)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    lines = log.read_text().splitlines()
    sha = "abc123456789"
    # Out-of-lock staging pulls each declared image exactly once (prefer_local=0).
    assert lines.count(f"pull registry/ns/frontend:{sha}") == 1, lines
    assert lines.count(f"pull registry/ns/backend:{sha}") == 1, lines
    # Inside the lock, both refs of every staged image were re-verified.
    # Reconcile's `image inspect ... --format` calls are excluded on purpose;
    # the bare two-argument form only comes from the staged-image verify.
    bare_inspects = [l for l in lines if l.startswith("image inspect ") and " --format " not in l]
    assert f"image inspect registry/ns/frontend:{sha}" in bare_inspects
    assert f"image inspect registry/ns/backend:{sha}" in bare_inspects
    assert f"image inspect frontend:{sha}" in bare_inspects
    assert f"image inspect backend:{sha}" in bare_inspects
    assert "release-staged-image-restored" not in out


def test_staged_images_restored_after_gc_inside_lock(tmp_path):
    # Self-heal path A (issue #132): the host GC reclaimed BOTH tags of every
    # staged image during the busy-lock wait. The in-lock verify must re-pull
    # each ACR full name and re-tag the local short name before compose up.
    env, log = base(tmp_path)
    busy = tmp_path / "busy.lock"
    sha = "abc123456789"
    write_exec(
        Path(env["DOCKER_BIN"]),
        f'''#!/bin/bash
echo "$@" >> "{log}"
{_reconcile_mock_bash()}
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'frontend:%s\\nbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
if [ "$1" = pull ]; then exit 0; fi
if [ "$1" = tag ]; then exit 0; fi
if [ "$1" = image ] && [ "$2" = inspect ]; then
  # GC removed both tags of every declared image (bare inspect misses);
  # reconcile's --format inspect is handled by the fixture above.
  exit 1
fi
exit 0
''',
    )
    holder = _lock_holder(busy, seconds="0.2")
    time.sleep(0.05)
    env.update(BUSY_LOCK_FILE=str(busy), BUSY_LOCK_TIMEOUT="2")
    result = run(env)
    holder.wait(timeout=3)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    lines = log.read_text().splitlines()
    # One staging pull + one restore pull per image; one staging tag + one
    # restore tag per image.
    assert lines.count(f"pull registry/ns/frontend:{sha}") == 2, lines
    assert lines.count(f"pull registry/ns/backend:{sha}") == 2, lines
    assert lines.count(f"tag registry/ns/frontend:{sha} frontend:{sha}") == 2, lines
    assert lines.count(f"tag registry/ns/backend:{sha} backend:{sha}") == 2, lines
    assert "release-staged-image-restored" in out


def test_staged_restore_pulls_missing_acr_full_name_even_when_local_short_name_exists(tmp_path):
    # Self-heal path B (issue #132): the GC only reclaimed the ACR full name;
    # the local short name is still there. Restoring ONLY the short name (or
    # skipping the image entirely because "compose up can still run") is NOT
    # enough: reconcile_release_images inspects the ACR full name and would
    # fail with rc=5. The verify must re-pull the ACR full name.
    env, log = base(tmp_path)
    busy = tmp_path / "busy.lock"
    sha = "abc123456789"
    acr_pull_marker = tmp_path / "acr-frontend-pulled"
    write_exec(
        Path(env["DOCKER_BIN"]),
        f'''#!/bin/bash
echo "$@" >> "{log}"
{_reconcile_mock_bash()}
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'frontend:%s\\nbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
if [ "$1" = pull ]; then
  # Restore pulls are the 3rd+ pull (staging did 2): once the ACR full name
  # of frontend is re-pulled, it exists again for reconcile.
  n=$(cat "{tmp_path / 'pull.count'}" 2>/dev/null || echo 0)
  n=$((n + 1)); echo "$n" > "{tmp_path / 'pull.count'}"
  if [ "$n" -ge 3 ]; then touch "{acr_pull_marker}"; fi
  exit 0
fi
if [ "$1" = tag ]; then exit 0; fi
if [ "$1" = image ] && [ "$2" = inspect ]; then
  if [ "$3" = "registry/ns/frontend:{sha}" ] && [ ! -f "{acr_pull_marker}" ]; then exit 1; fi
  exit 0
fi
exit 0
''',
    )
    holder = _lock_holder(busy, seconds="0.2")
    time.sleep(0.05)
    env.update(BUSY_LOCK_FILE=str(busy), BUSY_LOCK_TIMEOUT="2")
    result = run(env)
    holder.wait(timeout=3)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    lines = log.read_text().splitlines()
    # The ACR full name was re-pulled in-lock (2 = staging + restore); the
    # untouched backend image was pulled exactly once (staging only).
    assert lines.count(f"pull registry/ns/frontend:{sha}") == 2, lines
    assert lines.count(f"pull registry/ns/backend:{sha}") == 1, lines
    assert "release-staged-image-restored" in out


def test_staged_restore_failure_blocks_compose_up(tmp_path):
    # Failure path (issue #132): staged images vanished and the restore pull
    # is exhausted. deploy_group must fail BEFORE compose up: no `up -d` may
    # run (compose must not resolve bare names via docker.io), and the
    # failure must surface as the grep-able release-staged-image-restore-
    # failed marker.
    env, log = base(tmp_path)
    busy = tmp_path / "busy.lock"
    pull_count = tmp_path / "pull.count"
    write_exec(
        Path(env["DOCKER_BIN"]),
        f'''#!/bin/bash
echo "$@" >> "{log}"
{_reconcile_mock_bash()}
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'frontend:%s\\nbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
if [ "$1" = pull ]; then
  # Staging pulls (first 2) succeed; every in-lock restore pull fails.
  n=$(cat "{pull_count}" 2>/dev/null || echo 0)
  n=$((n + 1)); echo "$n" > "{pull_count}"
  if [ "$n" -le 2 ]; then exit 0; fi
  exit 1
fi
if [ "$1" = image ] && [ "$2" = inspect ]; then exit 1; fi
exit 0
''',
    )
    holder = _lock_holder(busy, seconds="0.2")
    time.sleep(0.05)
    env.update(BUSY_LOCK_FILE=str(busy), BUSY_LOCK_TIMEOUT="2")
    result = run(env)
    holder.wait(timeout=3)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "release-staged-image-restore-failed" in out
    assert not any(line.endswith(" up -d") for line in log.read_text().splitlines()), log.read_text()


