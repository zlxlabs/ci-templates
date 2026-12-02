"""Round-trip the normalized build arguments through immutable SHA reuse."""
import json
import os
import subprocess

import pytest
import yaml

from test_push_alias import SCRIPT as ALIAS_SCRIPT, write_exec
from test_push_to_acr import SCRIPT, _all_recorded_argv, _env, _recorded_argv, _write_fake_docker
from test_release_input import SCRIPT as NORMALIZER, run_normalizer, valid_images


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


@pytest.mark.parametrize("with_build_args", [False, True])
def test_release_build_step_with_legacy_alias_script(tmp_path, with_build_args):
    workflow = SCRIPT.parents[1] / ".github/workflows/build-deploy-release.yml"
    steps = {
        step["name"]: step["run"]
        for step in yaml.safe_load(workflow.read_text())["jobs"]["release"]["steps"]
        if "run" in step
    }
    scripts = tmp_path / "ci-templates" / "scripts"
    scripts.mkdir(parents=True)
    for script in (NORMALIZER, SCRIPT):
        (scripts / script.name).symlink_to(script)
    # The legacy script consumes a tag already created by the workflow.
    (scripts / ALIAS_SCRIPT.name).write_text(r'''set -euo pipefail
compgen -e > "$RUNNER_TEMP/alias-env-names"
printf 'CALL alias-script %q %q\n' "$SOURCE_IMAGE" "$TARGET_IMAGE" >> "$RUNNER_TEMP/docker-argv.log"
"$DOCKER_BIN" push "$TARGET_IMAGE"
''')
    docker = _write_fake_docker(tmp_path, '''case "$1" in
  build|push|tag) exit 0 ;;
  *) exit 99 ;;
esac
''')
    frontend, backend = valid_images()
    frontend["build_alias"] = "frontend"
    images = [frontend, frontend | {"image_name": "worker"}]
    if with_build_args:
        # The build arguments are on a different, later artifact, not the alias group.
        images.append(backend | {"build_args": {"FLAVOR": "public-value"}})
    env = {
        "PATH": f"{docker.parent}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path), "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"), "IMAGES_JSON": json.dumps(images),
        "PROBES_JSON": '[{"url":"http://localhost/health"}]', "FILES_JSON": "[]",
        "ACR_REGISTRY": "registry.example", "ACR_NAMESPACE": "namespace", "GIT_SHA": "abc123",
        "DOCKER_BIN": "docker", "PUSH_MAX_ATTEMPTS": "1",
    }
    subprocess.run(["bash", "-c", steps["Validate and normalize release declaration"]],
                   env=env, cwd=tmp_path, check=True)
    expected_builds = b"D3_RELEASE_BUILDS=1\nbuild\tfrontend\t.\tDockerfile\tfrontend\tfrontend,worker\n"
    args_dir = tmp_path / "d3-release.build-args"
    assert sorted(path.name for path in args_dir.glob("*.args")) == (["backend.args"] if with_build_args else [])
    if with_build_args:
        expected_builds += b"build\tbackend\tservices/api\tDockerfile\tbackend\tbackend\n"
        assert (args_dir / "backend.args").read_bytes() == b"FLAVOR=public-value\n"
    assert (tmp_path / "d3-release.builds").read_bytes() == expected_builds

    result = subprocess.run(["bash", "-c", steps["Build and push each unique image artifact"]],
                            env=env, cwd=tmp_path, capture_output=True, text=True)
    assert not args_dir.exists()
    if with_build_args:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "old-alias-script-with-build-args" in result.stderr
        assert not (tmp_path / "docker-argv.log").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "VERIFY_IMMUTABLE_TARGET" not in (tmp_path / "alias-env-names").read_text().splitlines()
        source = "registry.example/namespace/frontend:abc123"
        target = "registry.example/namespace/worker:abc123"
        assert _recorded_argv(tmp_path)[1:] == [
            ["push", source], ["tag", source, target], ["alias-script", source, target], ["push", target],
        ]


@pytest.mark.parametrize("supported_marker", ["BUILD_ARGS_FILE", "VERIFY_BUILD_ARGS_LABEL"])
def test_release_build_step_rejects_legacy_build_script_with_args(tmp_path, supported_marker):
    workflow = SCRIPT.parents[1] / ".github/workflows/build-deploy-release.yml"
    steps = {step["name"]: step.get("run") for step in yaml.safe_load(workflow.read_text())["jobs"]["release"]["steps"]}
    scripts = tmp_path / "ci-templates" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / NORMALIZER.name).symlink_to(NORMALIZER)
    (scripts / SCRIPT.name).write_text(
        f': "${{{supported_marker}:-}}"\n' '"$DOCKER_BIN" build -t "$IMAGE_NAME" "$BUILD_CONTEXT"\n'
    )
    docker = _write_fake_docker(tmp_path, "exit 0\n")
    images = valid_images()
    # Only the later artifact has arguments; even the first build must not start.
    images[1]["build_args"] = {"FLAVOR": "public-value"}
    env = {
        "PATH": f"{docker.parent}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
        "GITHUB_WORKSPACE": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
        "IMAGES_JSON": json.dumps(images), "PROBES_JSON": '[{"url":"http://localhost/health"}]',
        "FILES_JSON": "[]", "DOCKER_BIN": "docker",
    }
    normalize = ["bash", "-c", steps["Validate and normalize release declaration"]]
    build = ["bash", "-c", steps["Build and push each unique image artifact"]]
    subprocess.run(normalize, env=env, cwd=tmp_path, check=True)
    assert (tmp_path / "d3-release.builds").read_bytes() == (
        b"D3_RELEASE_BUILDS=1\nbuild\tfrontend\t.\tDockerfile\tfrontend\tfrontend\n"
        b"build\tbackend\tservices/api\tDockerfile\tbackend\tbackend\n"
    )
    args_dir = tmp_path / "d3-release.build-args"
    assert (args_dir / "backend.args").read_bytes() == b"FLAVOR=public-value\n"
    result = subprocess.run(build, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "legacy-build-script-ignores-build-args" in result.stderr
    assert not (tmp_path / "docker-argv.log").exists()
    assert not args_dir.exists()

    del images[1]["build_args"]
    subprocess.run(normalize, env=env | {"IMAGES_JSON": json.dumps(images)}, cwd=tmp_path, check=True)
    assert not list(args_dir.glob("*.args"))
    subprocess.run(build, env=env, cwd=tmp_path, check=True)
    assert _all_recorded_argv(tmp_path) == [["build", "-t", "frontend", "."], ["build", "-t", "backend", "services/api"]]
