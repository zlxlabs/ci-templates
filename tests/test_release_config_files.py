"""Release file transport, installation, read-back and rollback contracts."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_release_deploy import (
    _reconcile_mock_bash,
    base,
    mock_curl,
    run,
    write_exec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def normalize_file_package(tmp_path, sha, compose_bytes, conf_bytes):
    root = tmp_path / f"caller-{sha}"
    for rel, data in (("docker-compose.yml", compose_bytes), ("nginx/nginx.conf", conf_bytes)):
        # install(1) sets the mode explicitly, independent of the host umask (#142).
        subprocess.run(["install", "-Dm", "0644", "/dev/stdin", str(root / rel)], input=data, check=True)
    manifest_path = tmp_path / f"{sha}.manifest"
    tar_path = tmp_path / f"{sha}.files.tar"
    builds_path = tmp_path / f"{sha}.builds"
    result = subprocess.run(
        [
            "python3", str(REPO_ROOT / "scripts" / "normalize_release.py"),
            "--images-json", json.dumps([
                {"image_name": "frontend", "build_context": ".", "dockerfile": "Dockerfile"},
                {"image_name": "backend", "build_context": ".", "dockerfile": "Dockerfile"},
            ]),
            "--probes-json", json.dumps([
                {"url": "http://localhost/frontend", "expect_status": 200},
            ]),
            "--files-json", json.dumps(["docker-compose.yml", "nginx/nginx.conf"]),
            "--repo-root", str(root),
            "--files-tar-out", str(tar_path),
            "--manifest-out", str(manifest_path),
            "--builds-out", str(builds_path),
        ],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return manifest_path, tar_path


def mock_file_install_docker(path, log, mount_source, *, compose_file, inspect_fail=False,
                             recreate_fail=False):
    inspect_branch = (
        'if [ "$1" = inspect ] && [[ "$*" == *"Config.Labels"* ]]; then exit 9; fi'
        if inspect_fail else
        '''if [ "$1" = inspect ] && [[ "$*" == *"Config.Labels"* ]]; then
  if [ "$2" = cid-mounted ]; then
    printf 'frontend\\nMOUNT_SOURCE\\n'
  else
    printf 'backend\\n'
  fi
  exit 0
fi'''.replace("MOUNT_SOURCE", mount_source)
    )
    write_exec(
        path,
        f'''#!/bin/bash
printf '%s\\n' "$*" >> "{log}"
if [ "$1" = compose ] && [[ " $* " == *" --force-recreate "* ]] && {'true' if recreate_fail else 'false'}; then exit 7; fi
if [ "$1" = compose ] && [[ " $* " == *" ps -q "* ]] && [[ " $* " != *" --status "* ]]; then
  printf 'cid-mounted\\ncid-unbound\\n'; exit 0
fi
if [ "$1" = compose ]; then printf '%s\\n' "${{COMPOSE_FILE-unset}}" >> "{compose_file}"; fi
if [ "$1" = ps ] && [ "$2" = "-q" ]; then
  printf 'cid-mounted\\ncid-unbound\\n'; exit 0
fi
{inspect_branch}
{_reconcile_mock_bash()}
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'frontend:%s\\nbackend:%s\\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
exit 0
''',
    )


def test_bash_rejects_nested_compose_paths_and_accepts_root_compose(tmp_path):
    script = """
source "$1"
release_file_path_safe "$2"
"""
    release_files = REPO_ROOT / "scripts" / "release_files.sh"
    for relpath in ("deploy/docker-compose.yml", "nested/compose.yaml"):
        result = subprocess.run(
            ["bash", "-c", script, "bash", str(release_files), relpath],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0, relpath

    result = subprocess.run(
        ["bash", "-c", script, "bash", str(release_files), "docker-compose.yml"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    result = subprocess.run(
        ["bash", "-c", script, "bash", str(release_files), "nginx/nginx.conf"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    compose_script = """
source "$1"
is_compose_file_path "$2"
"""
    for relpath in ("deploy/docker-compose.yml", "nested/compose.yaml"):
        result = subprocess.run(
            ["bash", "-c", compose_script, "bash", str(release_files), relpath],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0, relpath
    result = subprocess.run(
        ["bash", "-c", compose_script, "bash", str(release_files), "docker-compose.yml"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_normalizer_tar_installs_and_verifies_files_and_recreates_only_bound_service(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_compose = deploy / "docker-compose.yml"
    live_conf = deploy / "nginx" / "nginx.conf"
    live_compose.write_bytes(b"old compose\n")
    live_conf.write_bytes(b"old conf\n")
    override = deploy / "docker-compose.override.yml"
    override.write_bytes(b"services: {} # host-owned\n")
    override_before = override.read_bytes()
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"new nginx config\n",
    )
    env.update(
        RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path),
        COMPOSE_FILE=str(tmp_path / "must-not-be-used.yml"),
    )
    compose_env_log = tmp_path / "compose-env.log"
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()), compose_file=compose_env_log,
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert live_compose.read_bytes() == b"services:\n  frontend: {}\n  backend: {}\n"
    assert live_conf.read_bytes() == b"new nginx config\n"
    for relpath in ("docker-compose.yml", "nginx/nginx.conf"):
        ok_lines = [
            line for line in out.splitlines()
            if line.startswith(f"[release][config-verify] path={relpath} sha256=")
            and line.endswith("result=ok")
        ]
        assert len(ok_lines) == 3, (relpath, ok_lines, out)
    assert "[release][config-install] path=nginx/nginx.conf result=replaced" in out
    assert "[release][config-override] path=docker-compose.override.yml result=detected-untouched" in out
    assert override.read_bytes() == override_before
    assert set(compose_env_log.read_text().splitlines()) == {"unset"}
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert len(ups) == 2
    forced = [line for line in ups if "--force-recreate" in line]
    assert len(forced) == 1
    assert "--force-recreate frontend" in forced[0]
    assert "backend" not in forced[0].split("--force-recreate", 1)[1]


def test_postprobe_live_mismatch_emits_error_and_restores_previous_file_tar(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_compose = deploy / "docker-compose.yml"
    live_conf = deploy / "nginx" / "nginx.conf"
    live_compose.write_bytes(b"old host compose\n")
    live_conf.write_bytes(b"old host conf\n")
    first_manifest, first_tar = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"known good conf\n",
    )
    env.update(RELEASE_MANIFEST=str(first_manifest), RELEASE_FILES_TAR=str(first_tar))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )
    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr

    next_manifest, next_tar = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"new release conf\n",
    )
    env.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(next_manifest), RELEASE_FILES_TAR=str(next_tar))
    corrupt_once = tmp_path / "corrupt-once"
    write_exec(
        Path(env["CURL_BIN"]),
        f'''#!/bin/bash
if [ ! -e "{corrupt_once}" ]; then printf 'corrupted live\\n' > "{live_conf}"; touch "{corrupt_once}"; fi
printf '200'
''',
    )
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "[release][config-verify] path=nginx/nginx.conf expected=" in out
    assert " result=mismatch" in out
    assert "::error::release config verify mismatch" in out
    assert "[release][config-rollback] sha=abc123456789 result=restored" in out
    assert live_compose.read_bytes() == b"services:\n  frontend: {}\n  backend: {}\n"
    assert live_conf.read_bytes() == b"known good conf\n"
    deploy_commands = log.read_text().splitlines()
    assert len([line for line in deploy_commands if "up -d" in line]) == 4
    forced = [line for line in deploy_commands if "--force-recreate" in line]
    assert len(forced) == 2
    assert all("--force-recreate frontend" in line for line in forced)


def test_same_sha_live_mismatch_forbids_skip_forward(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    live_conf.write_bytes(b"old conf\n")
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"expected conf\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()), compose_file=tmp_path / "compose-env.log",
    )
    assert run(env).returncode == 0
    live_conf.write_bytes(b"drifted conf\n")
    log.write_text("")

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "skip forward deploy" not in out
    assert "result=mismatch" in out
    assert live_conf.read_bytes() == b"expected conf\n"
    assert any(
        "--force-recreate frontend" in line
        for line in log.read_text().splitlines() if " up -d" in line
    )


def test_legacy_manifest_without_file_records_leaves_compose_and_dotenv_bytes_unchanged(tmp_path):
    env, _ = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    compose = deploy / "compose.yml"
    dotenv = deploy / ".env"
    compose.write_bytes(b"legacy compose bytes\n")
    dotenv.write_bytes(b"SECRET=keep\n")
    compose_before, dotenv_before = compose.read_bytes(), dotenv.read_bytes()

    result = run(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert compose.read_bytes() == compose_before
    assert dotenv.read_bytes() == dotenv_before
    assert "[release][config-verify]" not in result.stdout + result.stderr


def test_legacy_last_good_without_file_records_skips_config_rollback_and_preserves_dotenv(tmp_path):
    env, _ = base(tmp_path)
    assert run(env).returncode == 0
    dotenv = Path(env["DEPLOY_DIR"]) / ".env"
    dotenv.write_bytes(b"SECRET=host-owned\n")
    env["D3_RELEASE_TAG"] = "def567890123"
    mock_curl(Path(env["CURL_BIN"]), "500")

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "[release][config-rollback] sha=abc123456789 result=skipped-no-file-records" in out
    assert dotenv.read_bytes() == b"SECRET=host-owned\n"

def test_installed_files_without_previous_file_records_refuse_pseudo_rollback(tmp_path):
    """First release that ships a compose file cannot roll back onto it.

    The previous manifest has no file records, so restoring it would replay
    the old images against the compose this release just overwrote and then
    report the rollback healthy. Refuse with rc=4 before any rollback up.
    """
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    deploy = Path(env["DEPLOY_DIR"])
    live_compose = deploy / "docker-compose.yml"
    live_compose.write_bytes(b"services:\n  frontend: {}\n  backend: {}\n# previous host compose\n")
    before = live_compose.read_bytes()

    manifest_path, tar_path = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n# new packaged compose\n",
        b"new conf\n",
    )
    (deploy / "nginx").mkdir(exist_ok=True)
    env.update(
        D3_RELEASE_TAG="def567890123",
        RELEASE_MANIFEST=str(manifest_path),
        RELEASE_FILES_TAR=str(tar_path),
    )
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str((deploy / "nginx" / "nginx.conf").resolve()),
        compose_file=tmp_path / "compose-env.log",
    )
    mock_curl(Path(env["CURL_BIN"]), "500")
    log.write_text("")

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 4, out
    assert "rollback refused: current release installed managed files" in out
    assert "rollback to" not in out
    assert "result=skipped-no-file-records" not in out
    assert "result=restored" not in out
    assert live_compose.read_bytes() != before
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert len(ups) == 2, ups
    assert all("abc123456789" not in line for line in ups)


def test_partial_previous_file_record_refuses_pseudo_rollback(tmp_path):
    """One old file record does not cover a newly installed compose file."""
    env, log = base(tmp_path)
    assert run(env).returncode == 0
    good = Path(env["STATE_DIR"]) / "last_good_release"
    suffix = "file" + chr(9) + "nginx/nginx.conf" + chr(9) + ("ab" * 32) + chr(10)
    good.write_text(good.read_text() + suffix)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir(exist_ok=True)
    compose = b"services:" + bytes([10]) + b"  frontend: {}" + bytes([10]) + b"  backend: {}" + bytes([10]) + b"# new packaged compose" + bytes([10])
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "def567890123", compose, b"new conf" + bytes([10]),
    )
    env.update(
        D3_RELEASE_TAG="def567890123",
        RELEASE_MANIFEST=str(manifest_path),
        RELEASE_FILES_TAR=str(tar_path),
    )
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str((deploy / "nginx" / "nginx.conf").resolve()),
        compose_file=tmp_path / "compose-env.log",
    )
    mock_curl(Path(env["CURL_BIN"]), "500")
    log.write_text("")
    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 4, out
    refusal = next(line for line in out.splitlines() if "rollback refused:" in line)
    assert "docker-compose.yml" in refusal
    assert "nginx/nginx.conf" not in refusal
    assert "rollback to" not in out
    assert "result=restored" not in out
    ups = [line for line in log.read_text().splitlines() if " up -d" in line]
    assert len(ups) == 2, ups


def test_previous_file_records_still_restore_and_report_healthy(tmp_path):
    """Control for the refusal above: a previous file record still restores."""
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    live_compose = deploy / "docker-compose.yml"
    first_manifest, first_tar = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"known good conf\n",
    )
    env.update(RELEASE_MANIFEST=str(first_manifest), RELEASE_FILES_TAR=str(first_tar))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )
    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr

    next_manifest, next_tar = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n# replacement\n",
        b"replacement conf\n",
    )
    env.update(
        D3_RELEASE_TAG="def567890123",
        RELEASE_MANIFEST=str(next_manifest),
        RELEASE_FILES_TAR=str(next_tar),
    )
    from test_release_deploy import mock_curl_sequence
    env["HEALTHCHECK_RETRIES"] = "1"
    mock_curl_sequence(Path(env["CURL_BIN"]), ["500", "200"])
    log.write_text("")

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "[release][config-rollback] sha=abc123456789 result=restored" in out
    assert "rollback to abc123456789 healthy" in out
    assert live_compose.read_bytes() == b"services:\n  frontend: {}\n  backend: {}\n"
    assert live_conf.read_bytes() == b"known good conf\n"



def test_install_refuses_symlink_and_does_not_follow_target(tmp_path):
    env, _ = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    outside = tmp_path / "outside.conf"
    outside.write_bytes(b"must remain untouched\n")
    link = deploy / "nginx" / "nginx.conf"
    link.symlink_to(outside)
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789", b"services: {}\n", b"release config\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "[release][config-install] path=nginx/nginx.conf result=symlink-refused" in out
    assert link.is_symlink()
    assert outside.read_bytes() == b"must remain untouched\n"


def test_install_fails_loud_on_read_only_target_directory_without_chmod(tmp_path):
    env, _ = base(tmp_path)
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789", b"services: {}\n", b"release config\n",
    )
    env.update(
        RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path),
        DEPLOY_DIR="/sys",
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "[release][config-install] path=docker-compose.yml result=not-writable" in out
    assert "compose up" not in out


@pytest.mark.parametrize(
    "denied_path",
    [
        ".env", "ops.env", ".d3-release.env", "secrets/runtime.env",
        "docker-compose.override.yml", "docker-compose.override.yaml",
        "compose.override.yml", "compose.override.yaml",
        ".deploy-state/cache/docker-compose.yml", ".git/docker-compose.yml",
        "../docker-compose.yml", "nginx//nginx.conf", "nginx/", "-compose.yml",
    ],
)
def test_host_manifest_rejects_unsafe_or_denylisted_paths(tmp_path, denied_path):
    env, log = base(tmp_path)
    manifest_path = tmp_path / "bad-file.manifest"
    manifest_path.write_text("\n".join([
        "D3_RELEASE_MANIFEST=1",
        "image\tfrontend\tfrontend",
        "image\tbackend\tbackend",
        "probe\thttp://localhost/health\t200",
        "file\t" + denied_path + "\t" + "a" * 64,
    ]) + "\n")
    env["RELEASE_MANIFEST"] = str(manifest_path)

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "unsafe or forbidden file path in manifest" in out
    assert not log.exists() or "pull " not in log.read_text()


def test_rollback_requires_previous_cached_tar_and_returns_rc4(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    live_conf.write_bytes(b"initial host conf\n")
    first_manifest, first_tar = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"known good conf\n",
    )
    env.update(RELEASE_MANIFEST=str(first_manifest), RELEASE_FILES_TAR=str(first_tar))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()), compose_file=tmp_path / "compose-env.log",
    )
    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr
    (Path(env["STATE_DIR"]) / "files" / "abc123456789.tar").unlink()

    next_manifest, next_tar = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"new release conf\n",
    )
    env.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(next_manifest), RELEASE_FILES_TAR=str(next_tar))
    mock_curl(Path(env["CURL_BIN"]), "500")
    log.write_text("")

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 4, out
    assert "[release][config-rollback] sha=abc123456789 result=missing-tar" in out
    assert len([line for line in log.read_text().splitlines() if "up -d" in line]) == 2


def test_missing_previous_tar_returns_rc4_even_when_current_staging_fails_before_live_mutation(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    first_manifest, first_tar = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"known good conf\n",
    )
    env.update(RELEASE_MANIFEST=str(first_manifest), RELEASE_FILES_TAR=str(first_tar))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )
    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr
    good_bytes = live_conf.read_bytes()
    (Path(env["STATE_DIR"]) / "files" / "abc123456789.tar").unlink()

    next_manifest, next_tar = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"unreachable staging payload\n",
    )
    next_tar.write_bytes(b"not a tar archive")
    env.update(D3_RELEASE_TAG="def567890123", RELEASE_MANIFEST=str(next_manifest), RELEASE_FILES_TAR=str(next_tar))
    log.write_text("")

    result = run(env)
    out = result.stdout + result.stderr

    assert result.returncode == 1, out
    assert "release file staging failed before live mutation" in out
    assert "[release][config-rollback] sha=abc123456789 result=missing-tar" in out
    assert live_conf.read_bytes() == good_bytes
    assert not any("up -d" in line for line in log.read_text().splitlines())


def test_bind_mount_inspect_failure_is_not_treated_as_no_match(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789", b"services: {}\n", b"release config\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log", inspect_fail=True,
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "docker inspect failed during bind-mount detection" in out
    assert not (Path(env["STATE_DIR"]) / "last_good_release").exists()


def test_compose_project_list_failure_is_not_treated_as_no_bind(tmp_path):
    docker = tmp_path / "docker"
    log = tmp_path / "docker.log"
    write_exec(
        docker,
        f'''#!/bin/bash
printf '%s\\n' "$*" >> "{log}"
if [ "$1" = compose ] && [[ " $* " == *" ps -q "* ]]; then exit 7; fi
if [ "$1" = ps ] && [ "$2" = "-q" ]; then exit 0; fi
exit 0
''',
    )
    script = '''source "$1"
log() { printf '[release] %s\\n' "$*" >&2; }
release_files_init
DEPLOY_DIR="$2"
DOCKER_BIN="$3"
REPLACED_FILE_PATHS=(managed.conf)
find_bound_services
'''
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"),
         str(tmp_path), str(docker)],
        capture_output=True, text=True,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert "could not list running containers for bind-mount detection" in result.stderr
    assert any(line.startswith("compose ") and " ps -q" in line for line in log.read_text().splitlines())


def test_unresolvable_bind_source_fails_with_path_before_compose_up(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    missing_source = str(tmp_path / "missing-bind-source.conf")
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789", b"services: {}\n", b"release config\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, missing_source,
        compose_file=tmp_path / "compose-env.log",
    )

    result = run(env)
    out = result.stdout + result.stderr

    assert result.returncode != 0, out
    assert f"could not resolve inspected bind source: {missing_source}" in out
    assert any(line.startswith("compose ") and " ps -q" in line for line in log.read_text().splitlines())
    assert not any(" up -d" in line for line in log.read_text().splitlines())
    assert not (Path(env["STATE_DIR"]) / "last_good_release").exists()


def test_force_recreate_failure_has_release_config_recreate_marker(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"release config\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log", recreate_fail=True,
    )

    result = run(env)
    out = result.stdout + result.stderr

    assert result.returncode != 0, out
    assert "release-config-recreate" in out
    assert "services frontend" in out
    assert not (Path(env["STATE_DIR"]) / "last_good_release").exists()


def test_helper_source_has_no_load_time_actions(tmp_path):
    helper = REPO_ROOT / "scripts" / "release_files.sh"
    before = set(tmp_path.iterdir())
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && declare -F release_files_init >/dev/null && printf loaded', "bash", str(helper)],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "loaded"
    assert set(tmp_path.iterdir()) == before


def test_release_files_library_is_required_even_for_empty_file_manifest(tmp_path):
    env, log = base(tmp_path)
    env.pop("RELEASE_FILES_LIB")

    result = run(env)
    out = result.stdout + result.stderr

    assert result.returncode != 0, out
    assert "RELEASE_FILES_LIB required" in out
    assert not log.exists() or "compose" not in log.read_text()


def test_exit_cleanup_removes_only_exact_remote_release_files(tmp_path):
    env, _ = base(tmp_path)
    nonce = f"{os.getpid()}-41-7"
    remote_script = Path("/tmp") / f"d3-release-{nonce}.sh"
    remote_lib = Path("/tmp") / f"d3-release-{nonce}.files.sh"
    remote_manifest = Path("/tmp") / f"d3-release-{nonce}.manifest"
    remote_tar = Path("/tmp") / f"d3-release-{nonce}.files.tar"
    neighboring_lib = Path("/tmp") / f"d3-release-{os.getpid()}-41.files.sh"
    remote_script.write_text("temporary")
    remote_lib.write_text("temporary library")
    remote_manifest.write_text(Path(env["RELEASE_MANIFEST"]).read_text())
    remote_tar.write_bytes(b"temporary archive")
    neighboring_lib.write_text("keep")
    env.update(
        RELEASE_MANIFEST=str(remote_manifest), RELEASE_TEMP_SCRIPT=str(remote_script),
        RELEASE_FILES_LIB=str(remote_lib), RELEASE_FILES_TAR=str(remote_tar), DEPLOY_DIR="",
    )

    result = run(env)

    assert result.returncode != 0
    assert not remote_script.exists()
    assert not remote_lib.exists()
    assert not remote_manifest.exists()
    assert not remote_tar.exists()
    assert neighboring_lib.read_text() == "keep"
    neighboring_lib.unlink()


def test_compose_project_bind_detection_uses_real_docker_format_output(tmp_path):
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Docker CLI unavailable; real --format rendering is exercised on ubuntu-latest")

    deploy = tmp_path / "deploy"
    config = deploy / "nginx" / "nginx.conf"
    config.parent.mkdir(parents=True)
    config.write_text("managed config\n")
    other_bind = tmp_path / "other.conf"
    other_bind.write_text("unrelated bind\n")
    prefix_bind = deploy / "ng"
    prefix_bind.mkdir()
    rendered_log = tmp_path / "rendered.bin"
    docker_log = tmp_path / "docker-argv.log"
    containers = {
        "project-frontend": {
            "service": "frontend",
            "mounts": [{"Type": "bind", "Source": str(config)}],
        },
        "project-backend": {
            "service": "backend",
            "mounts": [
                {"Type": "volume", "Source": "/unreachable/named-volume"},
                {"Type": "bind", "Source": str(other_bind)},
            ],
        },
        "project-migrate": {
            "service": "migrate",
            "mounts": [{"Type": "bind", "Source": str(config)}],
        },
        "project-directory-bind": {
            "service": "frontend-directory",
            "mounts": [{"Type": "bind", "Source": str(config.parent)}],
        },
        "project-prefix-bind": {
            "service": "prefix",
            "mounts": [{"Type": "bind", "Source": str(prefix_bind)}],
        },
        "outside-container": {
            "service": "outside",
            "mounts": [{"Type": "bind", "Source": str(config)}],
        },
    }

    class DockerAPI(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/_ping":
                body = b"OK"
            else:
                container_id = self.path.split("/containers/", 1)[1].removesuffix("/json")
                container = containers[container_id]
                body = json.dumps({
                    "Id": container_id,
                    "Config": {"Labels": {
                        "com.docker.compose.service": container["service"],
                    }},
                    "Mounts": container["mounts"],
                }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), DockerAPI)
    server_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    server_thread.start()
    wrapper = tmp_path / "docker-wrapper"
    write_exec(
        wrapper,
        f'''#!/bin/bash
printf '%s\\n' "$*" >> "{docker_log}"
if [[ "$1" == "compose" && " $* " == *" ps -q "* ]]; then
  printf 'project-frontend\\nproject-backend\\nproject-migrate\\nproject-directory-bind\\nproject-prefix-bind\\n'
  exit 0
fi
if [[ "$1 $2" == "ps -q" ]]; then
  printf 'project-frontend\\nproject-backend\\nproject-migrate\\noutside-container\\n'
  exit 0
fi
output="$("{docker}" "$@")" || exit $?
printf '%s\\n\\0' "$output" >> "{rendered_log}"
printf '%s\\n' "$output"
''',
    )
    env = dict(os.environ)
    env.update(
        DOCKER_BIN=str(wrapper),
        DOCKER_HOST=f"tcp://127.0.0.1:{server.server_port}",
    )
    script = '''source "$1"
log() { printf '[release] %s\\n' "$*" >&2; }
release_files_init
DEPLOY_DIR="$2"
DOCKER_BIN="$3"
ONESHOT_SERVICES=migrate
REPLACED_FILE_PATHS=(nginx/nginx.conf)
find_bound_services || exit $?
printf 'SERVICES=%s\\n' "${FORCE_RECREATE_SERVICES[*]}"
'''
    try:
        result = subprocess.run(
            ["bash", "-c", script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"),
             str(deploy), str(wrapper), str(config)],
            env=env, capture_output=True, text=True,
        )
    finally:
        server.shutdown()
        server_thread.join(timeout=1)
        server.server_close()

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "SERVICES=frontend frontend-directory\n"
    assert "compose ps -q" in docker_log.read_text()
    assert "SERVICES=outside" not in result.stdout
    expected_rendered = (
        f"frontend\n{config}\n\0"
        f"backend\n{other_bind}\n\0"
        f"migrate\n{config}\n\0"
        f"frontend-directory\n{config.parent}\n\0"
        f"prefix\n{prefix_bind}\n\0"
    ).encode()
    assert rendered_log.read_bytes() == expected_rendered
    assert b"\\n" not in rendered_log.read_bytes()


def _normalize_nested_compose(tmp_path, sha, nested_bytes):
    """Real normalizer package whose compose file lives at repository root."""
    root = tmp_path / f"caller-{sha}"
    # install(1) sets the mode explicitly, independent of the host umask (#142).
    subprocess.run(["install", "-Dm", "0644", "/dev/stdin", str(root / "compose.yaml")], input=nested_bytes, check=True)
    manifest_path = tmp_path / f"{sha}.nested.manifest"
    tar_path = tmp_path / f"{sha}.nested.files.tar"
    result = subprocess.run(
        [
            "python3", str(REPO_ROOT / "scripts" / "normalize_release.py"),
            "--images-json", json.dumps([
                {"image_name": "frontend", "build_context": ".", "dockerfile": "Dockerfile"},
                {"image_name": "backend", "build_context": ".", "dockerfile": "Dockerfile"},
            ]),
            "--probes-json", json.dumps([{"url": "http://localhost/frontend", "expect_status": 200}]),
            "--files-json", json.dumps(["compose.yaml"]),
            "--repo-root", str(root),
            "--files-tar-out", str(tar_path),
            "--manifest-out", str(manifest_path),
            "--builds-out", str(tmp_path / f"{sha}.nested.builds"),
        ],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return manifest_path, tar_path


def _compose_model_docker(path, log, model_log):
    """Stand-in whose `config` prints the MODE of the compose file actually selected.

    Selection follows Compose v5: `-f` files win; otherwise the project directory is
    searched in the documented order, so a pre-existing root compose.yaml is what an
    unscoped `compose config` reads.
    """
    write_exec(
        path,
        f'''#!/bin/bash
exec 3>>"{model_log}"
printf '%s\n' "$*" >> "{log}"
if [ "$1" = compose ]; then
  files=()
  args=("$@")
  i=1
  while [ "$i" -lt "$#" ]; do
    if [ "${{args[$i]}}" = "-f" ] || [ "${{args[$i]}}" = "--file" ]; then
      i=$((i + 1)); files+=("${{args[$i]}}")
    fi
    i=$((i + 1))
  done
  if [ "${{#files[@]}}" -eq 0 ]; then
    for candidate in compose.yaml compose.yml docker-compose.yaml docker-compose.yml; do
      if [ -f "$candidate" ]; then files=("$candidate"); break; fi
    done
  fi
  mode=missing
  extra=absent
  for file in "${{files[@]}}"; do
    found=$(sed -n 's/^[[:space:]]*MODE:[[:space:]]*//p' "$file" | head -n 1)
    if [ -n "$found" ]; then mode="$found"; fi
    found_extra=$(sed -n 's/^[[:space:]]*EXTRA:[[:space:]]*//p' "$file" | head -n 1)
    if [ -n "$found_extra" ]; then extra="$found_extra"; fi
  done
  if [[ " $* " == *" config "* ]]; then
    printf 'MODE=%s EXTRA=%s\n' "$mode" "$extra" >&3
  fi
  if [[ " $* " == *" config --format json"* ]]; then
    printf '{{"services":{{"frontend":{{"image":"frontend:%s"}},"backend":{{"image":"backend:%s"}}}}}}' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
    exit 0
  fi
  if [[ " $* " == *" config --services "* ]]; then
    printf 'frontend\nbackend\n'; exit 0
  fi
  if [[ " $* " == *" config --images "* ]]; then
    printf 'frontend:%s\nbackend:%s\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"; exit 0
  fi
  if [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then
    printf 'frontend\tfrontend:%s\nbackend\tbackend:%s\n' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"; exit 0
  fi
  if [[ " $* " == *" ps -q --status running"* ]]; then
    for arg in "$@"; do
      case "$arg" in
        frontend|backend) printf 'cid-%s\n' "$arg" ;;
      esac
    done
    exit 0
  fi
  if [[ " $* " == *" up -d"* ]]; then exit 0; fi
fi
if [ "$1" = inspect ]; then printf 'sha256:%s\n' "${{2#cid-}}"; exit 0; fi
if [ "$1" = image ] && [ "$2" = inspect ]; then
  ref="$3"; base="${{ref##*/}}"; printf 'sha256:%s\n' "${{base%%:*}}"; exit 0
fi
exit 0
''',
    )


def test_managed_nested_compose_file_is_the_file_compose_applies(tmp_path):
    """F2: the root compose file whose bytes were verified is the file Compose reads.

    The packaged file is compose.yaml (MODE=packaged). The deploy root already
    holds compose.yaml (MODE=host). Applying the release must resolve MODE=packaged,
    not an auto-discovered host file.
    """
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "compose.yaml").write_text("services:\n  backend:\n    environment:\n      MODE: host\n")
    manifest_path, tar_path = _normalize_nested_compose(
        tmp_path, "abc123456789",
        b"services:\n  backend:\n    environment:\n      MODE: packaged\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    model_log = tmp_path / "compose-model.log"
    _compose_model_docker(Path(env["DOCKER_BIN"]), log, model_log)

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert (deploy / "compose.yaml").read_bytes().endswith(b"MODE: packaged\n")
    resolved = model_log.read_text().splitlines()
    assert resolved and set(resolved) == {"MODE=packaged EXTRA=absent"}
    applied = [
        line for line in log.read_text().splitlines()
        if line.startswith("compose ") and (" up -d" in line or " config " in line)
    ]
    assert applied, out
    assert all(" -f compose.yaml" in line or " --file compose.yaml" in line for line in applied)


def test_managed_compose_file_keeps_host_override(tmp_path):
    """An explicit -f must not drop the host override Compose used to merge."""
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "compose.override.yaml").write_text(
        "services:\n  backend:\n    environment:\n      EXTRA: from-override\n"
    )
    manifest_path, tar_path = _normalize_nested_compose(
        tmp_path, "abc123456789",
        b"services:\n  backend:\n    environment:\n      MODE: packaged\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    model_log = tmp_path / "compose-model.log"
    _compose_model_docker(Path(env["DOCKER_BIN"]), log, model_log)

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    applied = [
        line for line in log.read_text().splitlines()
        if line.startswith("compose ") and (" up -d" in line or " config " in line)
    ]
    assert applied, out
    assert all(
        " -f compose.yaml -f compose.override.yaml" in line for line in applied
    ), applied
    assert set(model_log.read_text().splitlines()) == {"MODE=packaged EXTRA=from-override"}


def test_same_sha_with_managed_config_runs_full_apply_again(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    live_conf.write_bytes(b"initial conf\n")
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"expected conf\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )

    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr
    log.write_text("")
    second = run(env)
    out = second.stdout + second.stderr

    assert second.returncode == 0, out
    assert "skip forward deploy" not in out
    assert len([line for line in log.read_text().splitlines() if " up -d" in line]) == 2
    forced = [line for line in log.read_text().splitlines() if "--force-recreate" in line]
    assert len(forced) == 1
    assert "--force-recreate frontend" in forced[0]


def test_cleanup_removes_empty_release_staging_parent_dirs(tmp_path):
    """cleanup() removes empty .release-<sha>-<pid>/ parent dirs left after rm -rf .../files."""
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"release config\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )

    first = run(env)
    assert first.returncode == 0, first.stdout + first.stderr
    state_dir = Path(env["STATE_DIR"])
    assert list(state_dir.glob(".release-*")) == []
    assert (state_dir / "last_good_release").is_file()

    # Rollback also stages into .release-<old_sha>-<pid>/files and must leave no empty parent dir.
    next_manifest, next_tar = normalize_file_package(
        tmp_path, "def567890123",
        b"services:\n  frontend: {}\n  backend: {}\n# next\n",
        b"next config\n",
    )
    env.update(
        D3_RELEASE_TAG="def567890123",
        RELEASE_MANIFEST=str(next_manifest),
        RELEASE_FILES_TAR=str(next_tar),
    )
    from test_release_deploy import mock_curl_sequence
    mock_curl_sequence(Path(env["CURL_BIN"]), ["500", "200"])
    env["HEALTHCHECK_RETRIES"] = "1"
    second = run(env)
    assert second.returncode == 1, second.stdout + second.stderr
    assert "[release][config-rollback] sha=abc123456789 result=restored" in second.stdout + second.stderr
    assert list(state_dir.glob(".release-*")) == []


@pytest.mark.parametrize(
    "override_name",
    [
        "docker-compose.override.yml",
        "docker-compose.override.yaml",
        "compose.override.yml",
        "compose.override.yaml",
    ],
)
def test_report_compose_override_detects_all_override_filenames(tmp_path, override_name):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / override_name).write_text("services: {}\n")
    script = '''source "$1"
release_files_init
DEPLOY_DIR="$2"
FILE_PATHS=(docker-compose.yml)
report_compose_override
args=()
compose_with_managed_file args
printf 'ARGS=%s\\n' "${args[*]}"
'''
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"), str(deploy)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == f"[release][config-override] path={override_name} result=detected-untouched"
    assert lines[1] == f"ARGS=-f docker-compose.yml -f {override_name}"


def test_report_compose_override_absent_and_precedence(tmp_path):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = '''source "$1"
release_files_init
DEPLOY_DIR="$2"
FILE_PATHS=(docker-compose.yml)
report_compose_override
'''
    absent = subprocess.run(
        ["bash", "-c", script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"), str(deploy)],
        capture_output=True, text=True,
    )
    assert absent.returncode == 0, absent.stderr
    assert absent.stdout.strip() == "[release][config-override] path=docker-compose.override.yml result=absent"

    (deploy / "compose.override.yaml").write_text("services: {}\n")
    (deploy / "docker-compose.override.yaml").write_text("services: {}\n")
    precedence = subprocess.run(
        ["bash", "-c", script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"), str(deploy)],
        capture_output=True, text=True,
    )
    assert precedence.returncode == 0, precedence.stderr
    assert precedence.stdout.strip() == "[release][config-override] path=docker-compose.override.yaml result=detected-untouched"


def test_install_release_files_ignores_stale_tmp_and_refuses_current_pid_collision(tmp_path):
    env, log = base(tmp_path)
    deploy = Path(env["DEPLOY_DIR"])
    (deploy / "nginx").mkdir()
    live_conf = deploy / "nginx" / "nginx.conf"
    live_conf.write_bytes(b"old conf\n")
    # Simulate leftover temp files from a SIGKILLed previous attempt of the same SHA.
    (deploy / "nginx" / ".nginx.conf.abc123456789.tmp").write_bytes(b"legacy stale\n")
    (deploy / "nginx" / ".nginx.conf.abc123456789.999999999.tmp").write_bytes(b"other pid stale\n")
    manifest_path, tar_path = normalize_file_package(
        tmp_path, "abc123456789",
        b"services:\n  frontend: {}\n  backend: {}\n",
        b"retried conf\n",
    )
    env.update(RELEASE_MANIFEST=str(manifest_path), RELEASE_FILES_TAR=str(tar_path))
    mock_file_install_docker(
        Path(env["DOCKER_BIN"]), log, str(live_conf.resolve()),
        compose_file=tmp_path / "compose-env.log",
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "[release][config-install] path=nginx/nginx.conf result=replaced" in out
    assert live_conf.read_bytes() == b"retried conf\n"

    # Same-PID collision / symlink on the exact temp path must still be refused.
    staged = tmp_path / "staged"
    (staged / "nginx").mkdir(parents=True)
    (staged / "nginx" / "nginx.conf").write_bytes(b"must not overwrite\n")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep outside\n")
    guard_script = '''source "$1"
log() { printf '[release] %s\\n' "$*" >&2; }
release_files_init
DEPLOY_DIR="$2"
FILE_STAGE_DIR="$3"
FILE_PATHS=(nginx/nginx.conf)
FILE_MODES=(0644)
ln -s "$4" "$DEPLOY_DIR/nginx/.nginx.conf.abc123456789.$$.tmp"
install_release_files abc123456789
'''
    refused = subprocess.run(
        ["bash", "-c", guard_script, "bash", str(REPO_ROOT / "scripts" / "release_files.sh"),
         str(deploy), str(staged), str(outside)],
        capture_output=True, text=True,
    )
    assert refused.returncode != 0
    assert "[release][config-install] path=nginx/nginx.conf result=not-writable" in refused.stderr
    assert live_conf.read_bytes() == b"retried conf\n"
    assert outside.read_bytes() == b"keep outside\n"
