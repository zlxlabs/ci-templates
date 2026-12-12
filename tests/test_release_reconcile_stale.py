"""Same-SHA reconcile fixtures for a live image that is not this release.

The docker stand-ins replay bytes captured from Compose v5.8.1.
"""
import json
import os
from pathlib import Path

from test_release_deploy import base, run, write_exec

# Bytes captured from `docker compose` v5.8.1 `ps -a --format '{{.Service}}\t{{.Image}}'`
# (service, TAB, image:tag, newline). Same shape the issue reproduced: a long-running
# service whose running Image field is an older tag while the release SHA is unchanged.
_COMPOSE_PS_OLD_TAG = b"backend\tbackend:abc123456789\n"
_COMPOSE_PS_TARGET_TAG = b"backend\tbackend:def567890123\n"


def _replay_compose_ps_bytes(path: Path, log: Path, ps_bytes: bytes):
    """Docker stand-in that returns the captured compose ps bytes unchanged."""
    fixture = path.parent / "compose-ps.bytes"
    fixture.write_bytes(ps_bytes)
    write_exec(
        path,
        f'''#!/bin/bash
echo "$@" >> "{log}"
if [ "$1" = compose ] && [[ " $* " == *" config --services "* ]]; then
  printf 'backend\nmigrate\n'; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" config --format json"* ]]; then
  printf '{{"services":{{"backend":{{"image":"backend:%s"}},"migrate":{{"image":"migrate:%s"}}}}}}' "$D3_RELEASE_TAG" "$D3_RELEASE_TAG"
  exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then
  if [ -f "{fixture}.redeployed" ]; then cat "{fixture}.redeployed"; else cat "{fixture}"; fi
  exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'backend:%s\n' "$D3_RELEASE_TAG"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then
  printf 'cid-backend\n'; exit 0
fi
if [ "$1" = inspect ]; then
  printf 'sha256:backend\n'; exit 0
fi
if [ "$1" = image ] && [ "$2" = inspect ]; then
  printf 'sha256:backend\n'; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" up -d"* ]]; then
  echo REDEPLOYED >> "{log}"
  printf 'backend\tbackend:%s\n' "$D3_RELEASE_TAG" > "{fixture}.redeployed"
fi
exit 0
''',
    )


def test_same_sha_rerun_redeploys_when_long_running_service_image_is_old_tag(tmp_path):
    """A promoted SHA whose live service still names an older tag is redeployed.

    The captured compose ps line is `backend<TAB>backend:abc123456789`. The target
    tag is def567890123. last_good_release matching the target used to skip the
    forward deploy and only reconcile (#144). The old tag must now force a real
    compose up, and the service must not be classified as "not referenced by any
    non-oneshot service".
    """
    env, log = base(tmp_path)
    manifest_path = Path(env["RELEASE_MANIFEST"])
    manifest_path.write_text(
        "D3_RELEASE_MANIFEST=1\n"
        "image\tbackend\tbackend\n"
        "probe\thttp://localhost/api/health\t200\n"
    )
    env["ONESHOT_SERVICES"] = "migrate"
    env["D3_RELEASE_TAG"] = "def567890123"
    good = Path(env["STATE_DIR"])
    good.mkdir(parents=True)
    (good / "last_good_release").write_text("def567890123\n" + manifest_path.read_text())
    _replay_compose_ps_bytes(Path(env["DOCKER_BIN"]), log, _COMPOSE_PS_OLD_TAG)
    docker = Path(env["DOCKER_BIN"])
    marker = str(log) + ".id-drift-cleared"
    drifted = (
        'if [ "$1" = inspect ]; then\n'
        '  if [ ! -f "' + marker + '" ]; then printf "sha256:not-the-release\\n"; exit 0; fi\n'
        'fi\n'
        'if [ "$1" = compose ] && [[ " $* " == *" up -d"* ]]; then\n'
        '  touch "' + marker + '"\n'
        'fi\n'
    )
    docker.write_text(docker.read_text().replace("#!/bin/bash\n", "#!/bin/bash\n" + drifted, 1))

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "running image mismatch" in out
    assert "sha256:not-the-release" in out
    assert "not referenced by any non-oneshot service" not in out
    assert "REDEPLOYED" in log.read_text()


# Captured from `docker compose config --format json` (v5.8.1) after rendering
# image: registry.example/old/backend:${D3_RELEASE_TAG} with the tag below, plus the
# `ps -a --format '{{.Service}}\t{{.Image}}'` bytes of a service still on the
# pre-rename repository. The two strings differ as a whole.
_RENDERED_CONFIG_RENAMED = (
    b'{"services":{"backend":{"image":"registry.example/old/backend:def567890123"},'
    b'"db":{"image":"postgres:16"}}}'
)
_COMPOSE_PS_RENAMED_REPO = b"backend\tregistry.example/ns/backend:def567890123\ndb\tpostgres:16\n"


def test_same_sha_rerun_fails_when_live_image_repository_was_renamed(tmp_path):
    """A service still running the pre-rename repository is stale.

    The rendered model says registry.example/old/backend and the live Image says
    registry.example/ns/backend. Neither matches an image-name prefix, so the old
    prefix check skipped the service and reported green.
    """
    env, log = base(tmp_path)
    manifest_path = Path(env["RELEASE_MANIFEST"])
    manifest_path.write_text(
        "D3_RELEASE_MANIFEST=1\n"
        "image\tbackend\tbackend\n"
        "probe\thttp://localhost/api/health\t200\n"
    )
    env["D3_RELEASE_TAG"] = "def567890123"
    good = Path(env["STATE_DIR"])
    good.mkdir(parents=True)
    (good / "last_good_release").write_text("def567890123\n" + manifest_path.read_text())
    config_fixture = tmp_path / "bin" / "compose-config.bytes"
    config_fixture.write_bytes(_RENDERED_CONFIG_RENAMED)
    ps_fixture = tmp_path / "bin" / "compose-ps.bytes"
    ps_fixture.write_bytes(_COMPOSE_PS_RENAMED_REPO)
    write_exec(
        Path(env["DOCKER_BIN"]),
        f'''#!/bin/bash
echo "$@" >> "{log}"
if [ "$1" = compose ] && [[ " $* " == *" config --services "* ]]; then
  printf 'backend\ndb\n'; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" config --format json"* ]]; then
  cat "{config_fixture}"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -a "* ]] && [[ " $* " == *" --format "* ]]; then
  cat "{ps_fixture}"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" config --images "* ]]; then
  printf 'backend:%s\n' "$D3_RELEASE_TAG"; exit 0
fi
if [ "$1" = compose ] && [[ " $* " == *" ps -q --status running"* ]]; then
  printf 'cid-backend\n'; exit 0
fi
if [ "$1" = inspect ]; then printf 'sha256:backend\n'; exit 0; fi
if [ "$1" = image ] && [ "$2" = inspect ]; then printf 'sha256:backend\n'; exit 0; fi
exit 0
''',
    )

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "backend" in out
    assert "registry.example/old/backend:def567890123" in out
    assert "registry.example/ns/backend:def567890123" in out
    assert "not referenced by any non-oneshot service" not in out


def test_same_sha_rerun_passes_when_compose_ps_image_is_target_tag(tmp_path):
    """Positive control for the same captured compose ps shape with the target tag."""
    env, log = base(tmp_path)
    manifest_path = Path(env["RELEASE_MANIFEST"])
    manifest_path.write_text(
        "D3_RELEASE_MANIFEST=1\n"
        "image\tbackend\tbackend\n"
        "probe\thttp://localhost/api/health\t200\n"
    )
    env["ONESHOT_SERVICES"] = "migrate"
    env["D3_RELEASE_TAG"] = "def567890123"
    good = Path(env["STATE_DIR"])
    good.mkdir(parents=True)
    (good / "last_good_release").write_text("def567890123\n" + manifest_path.read_text())
    _replay_compose_ps_bytes(Path(env["DOCKER_BIN"]), log, _COMPOSE_PS_TARGET_TAG)

    result = run(env)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "REDEPLOYED" not in log.read_text()





def _rendered_model_fixture(ordered, image_map):
    """Rendered service images the shared reconcile stand-in prints."""
    parts = []
    args = []
    for svc in ordered:
        img = svc if image_map is None else image_map.get(svc)
        if img is None:
            continue
        if ":" in img:
            parts.append('"' + svc + '":{"image":"' + img + '"}')
        else:
            parts.append('"' + svc + '":{"image":"' + img + ':%s"}')
            args.append('"$D3_RELEASE_TAG"')
    return "{" + ",".join(parts) + "}", (f" {' '.join(args)}" if args else "")


import test_release_deploy

def _install_multiline_config_fixture(tmp_path, env):
    fixture = tmp_path / "multiline-config.bytes"
    fixture.write_bytes(_multiline_config_fixture(env["D3_RELEASE_TAG"]))
    env["MULTILINE_CONFIG_FIXTURE"] = str(fixture)



def _multiline_config_fixture(tag):
    """Rendered model for the depends_on reconcile stand-in, as config --format json."""
    return json.dumps({"services": {
        "backend": {"image": f"transcribe-backend:{tag}"},
        "frontend": {"image": f"transcribe-frontend:{tag}"},
        "nginx": {"image": "nginx:alpine"},
        "migrate": {"image": f"transcribe-backend:{tag}"},
    }}, separators=(",", ":")).encode()



test_release_deploy._rendered_model_fixture = _rendered_model_fixture

test_release_deploy._install_multiline_config_fixture = _install_multiline_config_fixture
