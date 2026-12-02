"""Round-trip the normalized build arguments through immutable SHA reuse."""
import subprocess

import pytest

from test_push_to_acr import SCRIPT, _env, _recorded_argv, _write_fake_docker
from test_release_input import run_normalizer, valid_images


@pytest.mark.parametrize("artifact", ["matching", "different", "unlabelled"])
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
    reused = subprocess.run(cmd, capture_output=True, text=True, env=env | {
        "STORED_BUILD_ARGS_SHA256": "" if artifact == "unlabelled" else stored,
        "LOCAL_REGISTRY": "local.example:5001",
    })
    expected = [
        ["pull", ref],
        ["image", "inspect", "--format", '{{index .Config.Labels "io.zlxlabs.build_args_sha256"}}', ref],
    ]
    if artifact == "matching":
        assert reused.returncode == 0, reused.stdout + reused.stderr
        local_ref = "local.example:5001/namespace/frontend:abc123"
        expected += [["tag", ref, local_ref], ["push", local_ref]]
    else:
        assert reused.returncode == 1
        assert f"build-args-sha-mismatch: immutable tag {ref}" in reused.stderr
        output = reused.stdout + reused.stderr
        assert "original-value" not in output and "changed-value" not in output
    assert _recorded_argv(tmp_path) == expected
