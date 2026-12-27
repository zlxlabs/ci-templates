"""Offline contract: execute the composite's real Bash with a host-script fixture."""

import base64
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml


ACTION = Path(__file__).resolve().parents[1] / ".github/actions/mirror-checkout/action.yml"
DEFAULTS = {
    "ref": "",
    "fetch-depth": "1",
    "path": "",
    "token": "${{ github.token }}",
    "persist-credentials": "true",
    "submodules": "false",
    "bypass-mirror": "false",
}
TOKEN = "offline-test-token"
AUTH_KEY = "http.https://github.com/.extraheader"


@pytest.fixture
def action():
    return yaml.safe_load(ACTION.read_text())


@pytest.fixture
def host(tmp_path):
    hub = tmp_path / "gate hub"
    prewarm = hub / "scripts/ci/canary-checkout-prewarm.sh"
    prewarm.parent.mkdir(parents=True)
    prewarm.write_text("""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$GATE_CHECKOUT_REPOSITORY" "$GATE_CHECKOUT_PATH" "$GATE_CHECKOUT_REF" \\
  "$GITHUB_REF" "$GATE_GITHUB_TOKEN" "$GATE_CHECKOUT_PERSIST_CREDENTIALS" \\
  "$GIT_LFS_SKIP_SMUDGE" "$PATH" >> "$CALLS"
if [[ ${PREWARM_FAIL:-} ]]; then
  git init -q "$GITHUB_WORKSPACE"
  exit 7
fi
git clone -q --no-local "$SOURCE" "$GITHUB_WORKSPACE"
git -C "$GITHUB_WORKSPACE" checkout -q --detach "${PREWARM_HEAD:-$GATE_CHECKOUT_REF}"
if [[ "$GITHUB_REF" == refs/heads/* ]]; then
  git -C "$GITHUB_WORKSPACE" update-ref "refs/remotes/origin/${GITHUB_REF#refs/heads/}" "${PREWARM_REMOTE_TIP:-$GATE_CHECKOUT_REF}"
fi
""")
    prewarm.chmod(0o755)
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GATE_HUB_DIR": str(hub),
        "GATE_CHECKOUT_REPOSITORY": "wrong/repo",
        "GATE_CHECKOUT_PATH": "wrong-path",
        "GATE_CHECKOUT_REF": "wrong-ref",
        "GATE_CHECKOUT_PERSIST_CREDENTIALS": "true",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_WORKSPACE": str(tmp_path / "work space"),
        "GITHUB_REF": "refs/heads/feature/ci",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_PATH": str(tmp_path / "github-path"),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "RUNNER_TEMP": str(tmp_path / "runner temp"),
        "CALLS": str(tmp_path / "calls"),
        "SOURCE": str(tmp_path / "source"),
    }
    for key in ("HOME", "RUNNER_TEMP", "GITHUB_WORKSPACE"):
        Path(env[key]).mkdir()

    def git(*args, cwd=env["SOURCE"]):
        return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True).strip()

    git("init", "-q", env["SOURCE"], cwd=tmp_path)
    for message in ("parent", "triggering commit"):
        git("-c", "user.name=Offline", "-c", "user.email=offline@example.com",
            "commit", "-qm", message, "--allow-empty")
    env["GITHUB_SHA"] = git("rev-parse", "HEAD")
    return env, git, prewarm


def run_mirror(action, env, **overrides):
    step = action["runs"]["steps"][0]
    inputs = {key: meta["default"] for key, meta in action["inputs"].items()}
    inputs["token"] = TOKEN
    inputs.update(overrides)
    step_env = {}
    for key, expr in step["env"].items():
        match = re.fullmatch(r"\$\{\{ inputs\.([\w-]+) \}\}", expr)
        step_env[key] = inputs[match[1]]
    for key in ("GITHUB_PATH", "GITHUB_ENV"):
        Path(env[key]).touch()
    result = subprocess.run(
        [step["shell"], "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=env["GITHUB_WORKSPACE"], env=env | step_env, capture_output=True, text=True, check=True,
    )
    assert all(Path(env[key]).read_bytes() == b"" for key in ("GITHUB_PATH", "GITHUB_ENV"))
    return Path(env["GITHUB_OUTPUT"]).read_bytes(), result.stdout


def test_action_contract_and_native_fallback(action):
    assert {name: spec["default"] for name, spec in action["inputs"].items()} == DEFAULTS
    assert action["runs"]["using"] == "composite"
    mirror, checkout = action["runs"]["steps"]
    assert checkout["if"] == f"steps.{mirror['id']}.outputs.hit != 'true'"
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout["with"] == {
        name: f"${{{{ inputs.{name} }}}}" for name in DEFAULTS if name != "bypass-mirror"
    }


@pytest.mark.parametrize("ref_kind", ["event-branch", "event-pr", "explicit-sha"])
def test_mirror_hit_uses_exact_commit_and_scope(action, host, ref_kind):
    env, git, _ = host
    overrides = {"persist-credentials": "false"}
    sha, event_ref = env["GITHUB_SHA"], env["GITHUB_REF"]
    if ref_kind == "event-pr":
        event_ref = env["GITHUB_REF"] = "refs/pull/31/merge"
    if ref_kind == "explicit-sha":
        sha = overrides["ref"] = git("rev-parse", "HEAD^")
        event_ref = ""
    output, log = run_mirror(action, env, **overrides)
    assert output == b"hit=true\n"
    assert "MIRROR-CHECKOUT-FALLBACK" not in log
    assert Path(env["CALLS"]).read_text().splitlines() == [
        "owner/repo", "", sha, event_ref, TOKEN, "false", "1", os.defpath,
    ]
    workspace = env["GITHUB_WORKSPACE"]
    assert git("rev-parse", "HEAD", cwd=workspace) == sha
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=workspace) == (
        "feature/ci" if ref_kind == "event-branch" else "HEAD"
    )
    assert git("config", "--global", "--get-all", "safe.directory") == workspace
    assert "extraheader" not in Path(workspace, ".git/config").read_text()
    assert not list(Path(env["RUNNER_TEMP"]).iterdir())


def test_branch_checkout_stays_at_target_when_remote_branch_is_ahead(action, host):
    env, git, _ = host
    remote_tip = env["PREWARM_REMOTE_TIP"] = git("rev-parse", "HEAD")
    target = env["GITHUB_SHA"] = git("rev-parse", "HEAD^")
    output, log = run_mirror(action, env, **{"persist-credentials": "false"})

    assert output == b"hit=true\n"
    assert "MIRROR-CHECKOUT-FALLBACK" not in log
    workspace = env["GITHUB_WORKSPACE"]
    assert git("rev-parse", "refs/remotes/origin/feature/ci", cwd=workspace) == remote_tip
    assert git("symbolic-ref", "HEAD", cwd=workspace) == "refs/heads/feature/ci"
    assert git("rev-parse", "HEAD", cwd=workspace) == target


def test_inexact_detached_checkout_falls_back(action, host):
    env, git, _ = host
    env["GITHUB_REF"] = "refs/pull/31/merge"
    wrong_sha = env["PREWARM_HEAD"] = git("rev-parse", "HEAD^")
    output, log = run_mirror(action, env)

    assert git("rev-parse", "HEAD", cwd=env["GITHUB_WORKSPACE"]) == wrong_sha
    assert output == b"hit=false\n"
    assert log.splitlines() == ["MIRROR-CHECKOUT-FALLBACK reason=head-mismatch"]
    assert not list(Path(env["RUNNER_TEMP"]).iterdir())


def test_default_credentials_use_runner_temp_not_workspace(action, host):
    env, git, _ = host
    output, log = run_mirror(action, env)
    assert output == b"hit=true\n"
    [auth_file] = Path(env["RUNNER_TEMP"]).iterdir()
    workspace = env["GITHUB_WORKSPACE"]
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert git("config", "--get", AUTH_KEY, cwd=workspace) == f"AUTHORIZATION: basic {encoded}"
    assert git("config", "--local", "--get", "include.path", cwd=workspace) == str(auth_file)
    assert encoded not in Path(workspace, ".git/config").read_text()
    assert auth_file.stat().st_mode & 0o777 == 0o600
    assert log.splitlines() == [f"::add-mask::{encoded}"]
    auth_file.unlink()  # Simulate runner temp teardown; the repo no longer supplies the token.
    assert AUTH_KEY.lower() not in git("config", "--list", cwd=workspace).lower()


@pytest.mark.parametrize(("overrides", "setup", "reason"), [
    ({"bypass-mirror": "true"}, "ready", "bypass"),
    ({"fetch-depth": "0"}, "ready", "fetch-depth"),
    ({"submodules": "true"}, "ready", "submodules"),
    ({"submodules": "recursive"}, "ready", "submodules"),
    ({"path": "nested repo"}, "ready", "path"),
    ({"ref": "main"}, "ready", "ref"),
    ({"ref": "refs/tags/v2"}, "ready", "ref"),
    ({}, "tag-event", "ref"),
    ({}, "missing", "script-unavailable"),
    ({}, "non-executable", "script-unavailable"),
    ({}, "failed", "prewarm-failed"),
    ({}, "safe-directory-failed", "safe-directory"),
    ({}, "no-runner-temp", "credentials"),
])
def test_unsupported_or_failed_mirror_selects_native_checkout(action, host, overrides, setup, reason):
    env, _, prewarm = host
    if setup == "tag-event":
        env["GITHUB_REF"] = "refs/tags/v2"
    elif setup == "missing":
        prewarm.unlink()
    elif setup == "non-executable":
        prewarm.chmod(0o644)
    elif setup == "failed":
        env["PREWARM_FAIL"] = "1"
    elif setup == "safe-directory-failed":
        env["GIT_CONFIG_GLOBAL"] = str(Path(env["HOME"]) / "missing/config")
    elif setup == "no-runner-temp":
        del env["RUNNER_TEMP"]
    output, log = run_mirror(action, env, **overrides)
    assert output == b"hit=false\n"
    assert log.splitlines() == [f"MIRROR-CHECKOUT-FALLBACK reason={reason}"]
    assert Path(env["CALLS"]).exists() == (setup in {"failed", "safe-directory-failed", "no-runner-temp"})
