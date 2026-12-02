"""Round-trip the normalized build arguments through immutable SHA reuse."""
import subprocess

import pytest

from test_push_alias import SCRIPT as ALIAS_SCRIPT, write_exec
from test_push_to_acr import SCRIPT, _all_recorded_argv, _env, _recorded_argv, _write_fake_docker
from test_release_input import run_normalizer, valid_images


@pytest.mark.parametrize("artifact", ["matching", "different", "unlabelled", "cleared", "legacy-empty"])
def test_same_sha_reuse_requires_matching_build_args_label(tmp_path, artifact):
    images = valid_images()
    images[0]["build_args"] = {"FLAVOR": "original-value"}
    args_dir = tmp_path / "args"
    normalized, _, _ = run_normalizer(tmp_path, images, build_args_dir=args_dir)
    assert normalized.returncode == 0, normalized.stderr
    args_file = args_dir / "frontend.args"
    assert args_file.read_bytes() == b"FLAVOR=original-value\n"

    docker = _write_fake_docker(tmp_path, r'''case "$1" in
  build|push|pull|tag) exit 0 ;;
  image) printf '%s\n' "$STORED_BUILD_ARGS_SHA256" ;;
  *) exit 99 ;;
esac
''')
    env = _env(tmp_path, docker, IMAGE_NAME="frontend", BUILD_ARGS_FILE=str(args_file), LOCAL_REGISTRY="")
    cmd = ["bash", str(SCRIPT)]
    built = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert built.returncode == 0, built.stdout + built.stderr
    build, push = _recorded_argv(tmp_path)
    ref = "registry.example/namespace/frontend:abc123"
    assert push == ["push", ref]
    prefix = "io.zlxlabs.build_args_sha256="
    stored = next((arg.removeprefix(prefix) for arg in build if arg.startswith(prefix)), "")
    if artifact == "different":
        images[0]["build_args"]["FLAVOR"] = "changed-value"
        normalized, _, _ = run_normalizer(tmp_path, images, build_args_dir=args_dir)
        assert normalized.returncode == 0, normalized.stderr
        assert args_file.read_bytes() == b"FLAVOR=changed-value\n"

    (tmp_path / "manifest-present").touch()
    (tmp_path / "docker-argv.log").write_text("")
    if artifact in {"cleared", "legacy-empty"}:
        env.update(BUILD_ARGS_FILE="", VERIFY_BUILD_ARGS_LABEL="1")
    reused = subprocess.run(cmd, capture_output=True, text=True, env=env | {
        "STORED_BUILD_ARGS_SHA256": "" if artifact in {"unlabelled", "legacy-empty"} else stored,
        "LOCAL_REGISTRY": "local.example:5001",
    })
    expected = [
        ["pull", ref],
        ["image", "inspect", "--format", '{{index .Config.Labels "io.zlxlabs.build_args_sha256"}}', ref],
    ]
    if artifact in {"matching", "legacy-empty"}:
        assert reused.returncode == 0, reused.stdout + reused.stderr
        local_ref = "local.example:5001/namespace/frontend:abc123"
        expected += [["tag", ref, local_ref], ["push", local_ref]]
    else:
        assert reused.returncode == 1
        assert f"build-args-sha-mismatch: immutable tag {ref}" in reused.stderr
        output = reused.stdout + reused.stderr
        assert "original-value" not in output and "changed-value" not in output
    assert _recorded_argv(tmp_path) == expected


@pytest.mark.parametrize("sha_exists", [False, True])
def test_missing_build_args_file_fails_before_docker(tmp_path, sha_exists):
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    if sha_exists:
        (tmp_path / "manifest-present").touch()
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=_env(
        tmp_path, docker, BUILD_ARGS_FILE=str(tmp_path / "nonexistent"), LOCAL_REGISTRY="local.example:5001",
    ))
    assert result.returncode == 1
    assert "missing-build-args-file" in result.stderr
    assert not (tmp_path / "docker-argv.log").exists()


@pytest.mark.parametrize("manifest_error,target_id,diagnostic", [
    ("", "sha256:other", "alias-target-immutable-mismatch"),
    ("", "sha256:source", ""),
    ("no such manifest: registry.example/namespace/alias:abc123", "", ""),
    ("manifest unknown: manifest tagged by abc123 is not found", "", ""),
    ("name unknown", "", ""),
    ("not found", "", ""),
    ("unauthorized: credentials not found", "", "alias-target-probe-failed"),
    ("Get https://registry.example/v2/: i/o timeout", "", "alias-target-probe-failed"),
    ("dial tcp: lookup registry.example: no such host", "", "alias-target-probe-failed"),
    ("docker: unexpected registry response", "", "alias-target-probe-failed"),
])
def test_alias_only_tags_and_pushes_explicitly_absent_target(tmp_path, manifest_error, target_id, diagnostic):
    docker = tmp_path / "docker"
    log = tmp_path / "docker-argv.log"
    write_exec(docker, r'''#!/bin/bash
set -euo pipefail
{ printf 'CALL'; printf ' %q' "$@"; printf '\n'; } >> "$DOCKER_LOG"
case "$1" in
  image)
    if [[ "$5" == "$SOURCE_IMAGE" ]]; then echo sha256:source; else echo "$TARGET_ID"; fi ;;
  manifest)
    if [[ -n "$MANIFEST_ERROR" ]]; then echo "$MANIFEST_ERROR" >&2; exit 1; fi ;;
  pull|tag|push) exit 0 ;;
  *) exit 99 ;;
esac
''')
    source = "registry.example/namespace/source:abc123"
    target = "registry.example/namespace/alias:abc123"
    env = _env(tmp_path, docker, SOURCE_IMAGE=source, TARGET_IMAGE=target, VERIFY_IMMUTABLE_TARGET="1",
               DOCKER_LOG=str(log), MANIFEST_ERROR=manifest_error, TARGET_ID=target_id)
    result = subprocess.run(["bash", str(ALIAS_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == (1 if diagnostic else 0), result.stdout + result.stderr
    if diagnostic:
        assert diagnostic in result.stderr
    expected = [["image", "inspect", "--format", "{{.Id}}", source], ["manifest", "inspect", target]]
    if not manifest_error:
        expected += [["pull", target], ["image", "inspect", "--format", "{{.Id}}", target]]
    elif not diagnostic:
        expected += [["tag", "sha256:source", target], ["push", target]]
    assert _all_recorded_argv(tmp_path) == expected


def test_alias_fails_before_remote_probe_if_source_id_cannot_be_read(tmp_path):
    docker = _write_fake_docker(tmp_path, "exit 17\n")
    source = "registry.example/namespace/source:abc123"
    env = _env(tmp_path, docker, SOURCE_IMAGE=source, TARGET_IMAGE="registry.example/namespace/alias:abc123",
               VERIFY_IMMUTABLE_TARGET="1")
    result = subprocess.run(["bash", str(ALIAS_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert _all_recorded_argv(tmp_path) == [["image", "inspect", "--format", "{{.Id}}", source]]
