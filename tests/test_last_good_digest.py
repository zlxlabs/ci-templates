"""Digest write failure must not advance the tag without its digest.

The failing write is a printf stand-in, so the same test fails for root and for a
normal user. A read-only mode bit would not, because root ignores it.
"""
import json
import subprocess
from pathlib import Path

from test_pull_and_deploy import (
    SCRIPT, _base_env, _mock_curl, _mock_docker_with_digest, _run, _write_exec,
)

def test_digest_write_failure_does_not_promote_tag_or_roll_back_to_stale_digest(tmp_path):
    """F3: a failed digest write must not leave last_good_tag ahead of the digest.

    A is deployed first. The digest file is then made unwritable. B's probe passes,
    but the digest cannot be recorded, so the deploy must fail and both anchors must
    stay on A. C then fails its probe; the rollback pull must use A's digest, and the
    log must not claim the rollback returned to B.
    """
    mock_dir = tmp_path / "bin"
    mock_dir.mkdir()
    env = _base_env(tmp_path, mock_dir=mock_dir, status="200")
    _write_exec(
        mock_dir / "docker",
        _mock_docker_with_digest(Path(env["DOCKER_LOG"]), "sha256:digest-a"),
    )

    first = _run(env)
    assert first.returncode == 0, first.stdout + first.stderr
    state = Path(env["STATE_DIR"])
    assert (state / "last_good_tag").read_text().strip() == "abc1234"
    assert (state / "last_good_digest").read_text().strip() == "sha256:digest-a"

    # Root ignores a read-only mode bit, so inject a failing printf for B's
    # digest write after truncating the digest file. The stand-in fails equally
    # for root and non-root; the production writer still uses normal redirection.
    script = tmp_path / "pull_and_deploy.sh"
    failing_printf = (
        'failing_printf() { if [ "$GIT_SHA" = "bbb2222" ] && [ "${FUNCNAME[2]}" = "promote_last_good" ] && [ "$2" = "sha256:digest-a" ]; then '
        ': > "$GOOD_DIGEST_FILE"; return 1; fi; command printf "$@"; }\n'
        'printf() { failing_printf "$@"; }\n'
    )
    script.write_text(failing_printf + SCRIPT.read_text())
    script.chmod(0o755)
    env["GIT_SHA"] = "bbb2222"
    Path(env["DOCKER_LOG"]).write_text("")
    second = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    second_out = second.stdout + second.stderr
    assert second.returncode != 0, second_out
    assert (state / "last_good_tag").read_text().strip() == "abc1234"
    assert (state / "last_good_digest").read_text().strip() == "sha256:digest-a"
    assert "deploy of bbb2222 healthy; recorded as last good" not in second_out

    env["GIT_SHA"] = "ccc3333"
    _write_exec(mock_dir / "curl", _mock_curl("500"))
    Path(env["DOCKER_LOG"]).write_text("")
    third = _run(env)
    third_out = third.stdout + third.stderr
    docker_calls = Path(env["DOCKER_LOG"]).read_text().splitlines()
    assert "pull registry.example.com/ns/demo@sha256:digest-a" in docker_calls
    assert not any("@sha256:digest-b" in call or "@sha256:digest-c" in call for call in docker_calls)
    assert "rollback to bbb2222 complete" not in third_out
    assert (state / "last_good_tag").read_text().strip() == "abc1234"


def test_first_deploy_digest_write_failure_leaves_no_orphan_last_good(tmp_path):
    """#152: 首次部署（没有旧锚点）时 digest 写入失败，不能留下单独的 last_good_tag。

    `_last_good_restore` 原本对备份里缺失的文件直接跳过，于是刚写进去的新 tag 留了下来，
    digest 却是空/缺失——下一次回滚会拿着一个没有 digest 的锚点走 tag-only 回滚。
    结果必须是两个文件都不存在，退出码非 0，且不触发任何回滚 pull。
    """
    mock_dir = tmp_path / "bin"
    mock_dir.mkdir()
    env = _base_env(tmp_path, mock_dir=mock_dir, status="200")
    env["GIT_SHA"] = "bbb2222"
    _write_exec(
        mock_dir / "docker",
        _mock_docker_with_digest(Path(env["DOCKER_LOG"]), "sha256:digest-a"),
    )

    script = tmp_path / "pull_and_deploy.sh"
    failing_printf = (
        'failing_printf() { if [ "$GIT_SHA" = "bbb2222" ] && [ "${FUNCNAME[2]}" = "promote_last_good" ] && [ "$2" = "sha256:digest-a" ]; then '
        ': > "$GOOD_DIGEST_FILE"; return 1; fi; command printf "$@"; }\n'
        'printf() { failing_printf "$@"; }\n'
    )
    script.write_text(failing_printf + SCRIPT.read_text())
    script.chmod(0o755)

    result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    out = result.stdout + result.stderr
    state = Path(env["STATE_DIR"])

    assert result.returncode != 0, out
    assert "deploy of bbb2222 healthy; recorded as last good" not in out
    assert not (state / "last_good_tag").exists(), (
        "首次部署写 digest 失败后不得留下孤立的 last_good_tag: "
        f"{sorted(p.name for p in state.iterdir()) if state.exists() else 'no state dir'}"
    )
    assert not (state / "last_good_digest").exists()
    docker_calls = Path(env["DOCKER_LOG"]).read_text().splitlines()
    assert not any("@" in call and call.startswith("pull ") for call in docker_calls), docker_calls
